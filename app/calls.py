"""Определение созвона на Windows.

Признак созвона: программа держит микрофон И одновременно сама воспроизводит звук
(голос собеседника). Голосовое сообщение в Telegram или диктовка в ИИ держат микрофон,
но звук в это время не играют — поэтому окошко для них не всплывает.

Источники:
- реестр Windows «кто сейчас использует микрофон» (тот же, что рисует значок микрофона в трее);
- аудиосессии Windows (pycaw): какая программа прямо сейчас что-то воспроизводит.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Callable

MIC_KEY = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
POLL_SEC = 2.0
MIN_HELD_SEC = 6.0       # микрофон занят хотя бы столько
PLAY_WINDOW_SEC = 20.0   # звук из той же программы был не раньше этого
END_AFTER_SEC = 10.0     # микрофон свободен столько — созвон закончился

FRIENDLY = {
    "telegram.exe": "Telegram", "zoom.exe": "Zoom", "whatsapp.exe": "WhatsApp", "chrome.exe": "Chrome",
    "msedge.exe": "Edge", "firefox.exe": "Firefox", "browser.exe": "Яндекс Браузер", "opera.exe": "Opera",
    "ms-teams.exe": "Teams", "teams.exe": "Teams", "discord.exe": "Discord", "skype.exe": "Skype",
    "telemost.exe": "Телемост", "yandex telemost.exe": "Телемост", "slack.exe": "Slack",
}


def friendly(exe: str) -> str:
    return FRIENDLY.get(exe.lower(), exe.rsplit(".", 1)[0])


def mic_users() -> dict[str, tuple[str, bool]]:
    """{ключ: (имя exe или пакета, упакованное ли приложение)} — кто держит микрофон прямо сейчас."""
    import winreg

    out: dict[str, tuple[str, bool]] = {}

    def check(key, sub: str, name: str, packaged: bool) -> None:
        try:
            with winreg.OpenKey(key, sub) as k:
                stop, _ = winreg.QueryValueEx(k, "LastUsedTimeStop")
                start, _ = winreg.QueryValueEx(k, "LastUsedTimeStart")
                if stop == 0 and start:
                    out[sub] = (name, packaged)
        except OSError:
            pass

    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, MIC_KEY)
    except OSError:
        return out
    with root:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            if sub == "NonPackaged":
                with winreg.OpenKey(root, sub) as np_key:
                    j = 0
                    while True:
                        try:
                            app = winreg.EnumKey(np_key, j)
                        except OSError:
                            break
                        j += 1
                        check(np_key, app, app.split("#")[-1].lower(), False)
            else:
                check(root, sub, sub.split("_")[0], True)
    return out


def playing_now() -> dict[str, float]:
    """{имя exe и полный путь exe: пиковая громкость} по всем активным устройствам вывода
    (в том числе Bluetooth «Головной телефон», на который звонки выводят звук)."""
    import comtypes
    import psutil
    from pycaw.pycaw import (AudioUtilities, IAudioMeterInformation, IAudioSessionControl2,
                             IAudioSessionManager2)

    out: dict[str, float] = {}
    enum = AudioUtilities.GetDeviceEnumerator()
    coll = enum.EnumAudioEndpoints(0, 1)  # eRender, DEVICE_STATE_ACTIVE
    names: dict[int, str] = {}
    for i in range(coll.GetCount()):
        try:
            dev = coll.Item(i)
            mgr = dev.Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(
                IAudioSessionManager2)
            se = mgr.GetSessionEnumerator()
        except Exception:  # noqa: BLE001
            continue
        for j in range(se.GetCount()):
            try:
                ctl = se.GetSession(j)
                pid = ctl.QueryInterface(IAudioSessionControl2).GetProcessId()
                if not pid:
                    continue
                if pid not in names:
                    pr = psutil.Process(pid)
                    try:
                        path = pr.exe().lower()
                    except Exception:  # noqa: BLE001
                        path = ""
                    names[pid] = (pr.name().lower(), path)
                peak = float(ctl.QueryInterface(IAudioMeterInformation).GetPeakValue())
                for k in names[pid]:
                    if k:
                        out[k] = max(out.get(k, 0.0), peak)
            except Exception:  # noqa: BLE001
                continue
    return out


class CallWatcher(threading.Thread):
    def __init__(self, on_start: Callable[[str, str], None], on_end: Callable[[str], None],
                 excluded: Callable[[], set[str]], log=print):
        super().__init__(daemon=True, name="calls")
        self.on_start, self.on_end, self.excluded, self.log = on_start, on_end, excluded, log
        self.enabled = True
        self.since: dict[str, float] = {}
        self.last_seen: dict[str, float] = {}
        self.last_play: dict[str, float] = {}
        self.any_play = 0.0
        self.announced: set[str] = set()
        self.own = os.path.basename(sys.executable).lower()

    def run(self) -> None:
        if sys.platform != "win32":
            return
        try:
            import comtypes
            comtypes.CoInitialize()
        except Exception as e:  # noqa: BLE001
            self.log(f"calls: COM init failed: {e}")
        while True:
            try:
                self._tick()
            except Exception as e:  # noqa: BLE001
                self.log(f"calls: {e}")
                time.sleep(10)
            time.sleep(POLL_SEC)

    def _tick(self) -> None:
        now = time.monotonic()
        users = mic_users() if self.enabled else {}
        try:
            for exe, peak in playing_now().items():
                if peak > 0.003 and exe != self.own:
                    self.last_play[exe] = now
                    self.any_play = now
        except Exception as e:  # noqa: BLE001
            self.log(f"calls: audio sessions: {e}")

        excluded = {x.lower() for x in self.excluded()}
        for key, (name, packaged) in users.items():
            if name in (self.own, "python.exe", "pythonw.exe") or name in excluded:
                continue
            self.since.setdefault(key, now)
            self.last_seen[key] = now
            held = now - self.since[key]
            if key in self.announced:
                continue
            if packaged:
                # приложение из Microsoft Store: его exe лежит в папке WindowsApps\<имя пакета>_…
                pkg = name.lower()
                lp = max((t for k, t in self.last_play.items() if "windowsapps" in k and pkg in k), default=float("-inf"))
            else:
                lp = self.last_play.get(name, float("-inf"))
            # звук должна играть та же программа, что держит микрофон, и уже во время записи с микрофона
            is_call = held >= MIN_HELD_SEC and lp >= self.since[key] and now - lp < PLAY_WINDOW_SEC
            if is_call:
                self.announced.add(key)
                self.on_start(key, friendly(name) if not packaged else name.split(".")[-1].replace("Desktop", ""))

        for key in list(self.since):
            if key not in users and now - self.last_seen.get(key, 0) > END_AFTER_SEC:
                self.since.pop(key, None)
                if key in self.announced:
                    self.announced.discard(key)
                    self.on_end(key)
