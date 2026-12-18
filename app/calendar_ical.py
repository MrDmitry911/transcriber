"""Название созвона из Google Календаря по секретной iCal-ссылке.

Ссылка вставляется один раз в настройках. Программа раз в 10 минут скачивает
календарь (это единственное, что ходит в интернет) и берёт название встречи,
которая идёт сейчас или начнётся в ближайшие 10 минут.
"""

from __future__ import annotations

import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone

REFRESH_SEC = 600
EARLY = timedelta(minutes=10)
DEFAULT_KEYWORDS = ["созвон", "звонок", "встреча", "собеседование", "интервью", "митинг", "планёрка",
                    "летучка", "call", "meeting", "interview", "sync", "1:1", "zoom", "meet"]
LINK_MARKERS = ("meet.google.com", "zoom.us", "telemost.yandex", "teams.microsoft", "t.me/", "whereby.com",
                "jitsi", "webinar", "skype.com", "discord.gg")


def is_call_event(ev, keywords: list[str]) -> bool:
    """Созвон ли это: есть другие участники, ссылка на видеозвонок или слово-признак в названии.
    «Доставка из Lotte Mart» без гостей и ссылок не подходит."""
    title = str(ev.get("SUMMARY", "")).lower()
    if any(k.strip().lower() in title for k in keywords if k.strip()):
        return True
    att = ev.get("ATTENDEE")
    if att is not None and (len(att) if isinstance(att, list) else 1) >= 2:
        return True
    blob = " ".join(str(ev.get(k, "")) for k in ("LOCATION", "DESCRIPTION", "X-GOOGLE-CONFERENCE", "URL")).lower()
    return any(m in blob for m in LINK_MARKERS)


class CalendarFeed:
    def __init__(self, url: str = "", log=print, keywords: list[str] | None = None):
        self.url = url.strip()
        self.keywords = keywords if keywords is not None else list(DEFAULT_KEYWORDS)
        self.log = log
        self._events: list[tuple[datetime, datetime, str]] = []
        self._fetched = 0.0
        self._lock = threading.Lock()
        self.error = ""

    def set_url(self, url: str) -> None:
        url = url.strip()
        if url != self.url:
            self.url = url
            self._fetched = 0.0
            with self._lock:
                self._events = []

    def refresh(self, force: bool = False) -> None:
        if not self.url or (not force and time.time() - self._fetched < REFRESH_SEC):
            return
        try:
            import icalendar
            import recurring_ical_events

            req = urllib.request.Request(self.url, headers={"User-Agent": "Transcriber/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = r.read()
            cal = icalendar.Calendar.from_ical(data)
            now = datetime.now(timezone.utc)
            evs = []
            for ev in recurring_ical_events.of(cal).between(now - timedelta(hours=12), now + timedelta(days=2)):
                start, end = ev.get("DTSTART"), ev.get("DTEND")
                if start is None:
                    continue
                s, e = _aware(start.dt), _aware(end.dt) if end is not None else None
                if e is None:
                    e = s + timedelta(hours=1)
                if isinstance(start.dt, datetime):  # события «на весь день» не берём
                    title = str(ev.get("SUMMARY", "")).strip()
                    if title and is_call_event(ev, self.keywords):
                        evs.append((s, e, title))
            evs.sort()
            with self._lock:
                self._events = evs
            self._fetched = time.time()
            self.error = ""
        except Exception as e:  # noqa: BLE001
            self.error = str(e)
            self._fetched = time.time() - REFRESH_SEC + 120  # повторить через 2 минуты
            self.log(f"calendar: {e}")

    def current_title(self) -> str | None:
        now = datetime.now(timezone.utc)
        with self._lock:
            cands = [(abs((s - now).total_seconds()), t) for s, e, t in self._events if s - EARLY <= now <= e]
        if not cands:
            return None
        return min(cands)[1]

    def upcoming(self, n: int = 3) -> list[str]:
        now = datetime.now(timezone.utc)
        with self._lock:
            items = [(s, t) for s, e, t in self._events if e >= now][:n]
        return [f"{s.astimezone():%d.%m %H:%M} — {t}" for s, t in items]


def _aware(d):
    if isinstance(d, datetime):
        return d if d.tzinfo else d.astimezone()
    return datetime(d.year, d.month, d.day).astimezone()


def start_background(feed: CalendarFeed) -> None:
    def loop():
        while True:
            try:
                feed.refresh()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(30)

    threading.Thread(target=loop, daemon=True, name="calendar").start()
