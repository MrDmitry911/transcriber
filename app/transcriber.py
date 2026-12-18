"""Транскрибатор созвонов — окно программы (Windows, tkinter)."""

from __future__ import annotations

import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODELS = ROOT / "models"
CONFIG = ROOT / "settings.json"
PROFILES = ROOT / "voices.json"
LOG = ROOT / "log.txt"
try:
    VERSION = (Path(__file__).resolve().parent / "version.txt").read_text(encoding="utf-8").strip()
except OSError:
    VERSION = "0"

# В интернет программа не ходит: модели берутся только из папки models.
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["HF_HOME"] = str(MODELS)

import tkinter as tk  # noqa: E402
from tkinter import filedialog, messagebox, simpledialog, ttk  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402

DEFAULT_DEVICE = "По умолчанию (как в Windows)"

THEMES = {
    "dark": {"bg": "#1e1f22", "panel": "#26272b", "field": "#2f3136", "text": "#e6e6e6", "muted": "#8b8d93",
             "line": "#3a3c42", "accent": "#4c8dff", "rec": "#e5484d", "sel": "#3d5a8a",
             "speakers": ["#46c97a", "#e0a33b", "#c27cff", "#43c2d6", "#ff7aa8", "#b5c24a"], "me": "#5aa2ff"},
    "light": {"bg": "#f4f4f2", "panel": "#ffffff", "field": "#ffffff", "text": "#1d1d1f", "muted": "#7c7c82",
              "line": "#dedee2", "accent": "#1f6feb", "rec": "#d1242f", "sel": "#cfe0ff",
              "speakers": ["#1a7f37", "#b35900", "#8250df", "#0a7f95", "#bf3989", "#6b7a00"], "me": "#1f6feb"},
}

DEFAULTS = {
    "theme": "dark", "alpha": 100, "topmost": False, "geometry": "560x480",
    "folder": "", "mic": DEFAULT_DEVICE, "spk": DEFAULT_DEVICE, "my_name": "Я",
    "diarize": True, "speaker_mode": "accurate", "post_relabel": True, "filter_phantoms": True, "replacements": [["Ишка", "ИИшка"]],
    "ical_url": "", "call_prompt": True, "excluded_apps": [], "title": "Созвон",
    "start_mode": "window", "auto_update": True, "call_keywords": None,
}


def log(msg: str) -> None:
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except OSError:
        pass


def default_folder() -> str:
    p = Path.home() / "Desktop" / "Транскрипции созвонов"
    return str(p if p.exists() else Path.home() / "Documents" / "Транскрипции созвонов")


def load_cfg() -> dict:
    cfg = dict(DEFAULTS)
    cfg["folder"] = default_folder()
    try:
        cfg.update(json.loads(CONFIG.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return cfg


def save_cfg(cfg: dict) -> None:
    try:
        tmp = CONFIG.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG)
    except OSError:
        pass


def safe_name(s: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", s).strip().rstrip(".")
    return re.sub(r"\s+", " ", s)[:80] or "Созвон"


def dark_titlebar(win: tk.Misc, on: bool) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        val = ctypes.c_int(1 if on else 0)
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:  # noqa: BLE001
        pass


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = load_cfg()
        self.events: queue.Queue = queue.Queue()
        self.model = None
        self.vad_path = None
        self.embedder = None
        self.profiles = None
        self.pa = None
        self.session: engine.Session | None = None
        self.transcript: engine.Transcript | None = None
        self.file_path: Path | None = None
        self.partials: dict[str, tuple[str, str]] = {}
        self.mics: list[dict] = []
        self.loops: list[dict] = []
        self.repl = engine.Replacements(self.cfg["replacements"])
        self.auto_call_key: str | None = None
        self.title_manual = False
        self.settings_win: tk.Toplevel | None = None
        self.popup: tk.Toplevel | None = None
        self._render_pending = False
        self.mic_var = tk.StringVar(value=self.cfg["mic"])
        self.spk_var = tk.StringVar(value=self.cfg["spk"])

        import calendar_ical
        if not self.cfg.get("call_keywords"):
            self.cfg["call_keywords"] = list(calendar_ical.DEFAULT_KEYWORDS)
        self.calendar = calendar_ical.CalendarFeed(self.cfg.get("ical_url", ""), log=log,
                                                   keywords=self.cfg["call_keywords"])
        calendar_ical.start_background(self.calendar)

        root.title("Транскрибатор")
        try:
            root.iconbitmap(default=str(Path(__file__).resolve().parent / "icon.ico"))
        except tk.TclError:
            pass
        root.geometry(self.cfg.get("geometry") or DEFAULTS["geometry"])
        root.minsize(380, 260)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._build()
        self._fix_shortcuts()
        self.apply_look()
        self.set_status("Загружаю модели…")
        threading.Thread(target=self._load, daemon=True).start()
        self.root.after(80, self._poll)
        self.root.after(3000, self._title_tick)
        self.update_pending: str | None = None
        mode = self.cfg.get("start_mode", "window")
        if mode == "mini" or (mode == "window" and self.cfg.get("was_mini")):
            self.root.after(30, self.toggle_mini)
        elif mode == "maximized":
            self.root.after(50, lambda: self.root.state("zoomed") if sys.platform == "win32" else None)
        elif mode == "minimized":
            self.root.after(50, self.root.iconify)

    # ------------------------------------------------------------ мини-режим
    def toggle_mini(self) -> None:
        """Полоска: название, ▁, ⚙, Старт, выбор модели голоса и две строки живого текста."""
        if not self.mini:
            if self.root.state() == "normal":
                self.cfg["geometry"] = self.root.geometry()
            self.root.state("normal")
            self.body.pack_forget()
            self.bottom.pack_forget()
            self.mini_row.pack(side="top", fill="x")
            self.mini_text.pack(side="top", fill="both", expand=True, padx=10, pady=(0, 8))
            self.mini_btn.configure(text="окно")
            self.mini = True
            self.root.minsize(300, 120)
            self.root.update_idletasks()
            geo = self.cfg.get("mini_geometry")
            if geo:
                self.root.geometry(geo)
            else:
                w_, h_ = 420, self.root.winfo_reqheight()
                x = self.root.winfo_screenwidth() - w_ - 20
                y = self.root.winfo_screenheight() - h_ - 80
                self.root.geometry(f"{w_}x{h_}+{x}+{y}")
        else:
            self.cfg["mini_geometry"] = self.root.geometry()
            self.mini_row.pack_forget()
            self.mini_text.pack_forget()
            self.bottom.pack(side="bottom", fill="x")
            self.body.pack(fill="both", expand=True, padx=10)
            self.mini_btn.configure(text="мини")
            self.mini = False
            self.root.minsize(380, 260)
            self.root.geometry(self.cfg.get("geometry") or DEFAULTS["geometry"])
        self.cfg["was_mini"] = self.mini
        save_cfg(self.cfg)
        self._render()

    def set_speaker_mode(self, mode: str) -> None:
        self._set("speaker_mode", mode)
        self.mode_var.set(self.mode_names.get(mode, "Точно"))
        if self.session is None:
            threading.Thread(target=self._load_speaker_model, daemon=True).start()
            self.set_status(f"Модель голоса: {self.mode_names.get(mode)}")
        else:
            self.set_status("Модель голоса сменится со следующей записи")

    def _render_mini(self) -> None:
        """Две строки: кто говорит и конец его последней фразы (черновик, пока человек говорит)."""
        import tkinter.font as tkfont
        t = self.mini_text
        t.delete("1.0", "end")
        item = None
        if self.partials:
            spk, (label, txt) = list(self.partials.items())[-1]
            item = (engine.ME if spk == engine.ME else label, label, txt, True)
        elif self.transcript is not None and self.transcript.entries:
            e, label, txt = self.transcript.rows()[-1]
            item = (e.speaker, label, txt, False)
        if item is None:
            t.insert("end", "Нажмите «Старт» — здесь появится текст.", "hint")
            return
        key, label, txt, partial = item
        f = tkfont.Font(font=t.cget("font"))
        width = max(100, t.winfo_width() - 20)
        budget = width * 2 - f.measure(label + ": ") - f.measure("…  ")
        if f.measure(txt) > budget:  # оставляем конец фразы, сколько влезает в две строки
            lo, hi = 0, len(txt)
            while lo < hi:
                mid = (lo + hi) // 2
                if f.measure(txt[mid:]) > budget:
                    lo = mid + 1
                else:
                    hi = mid
            cut = txt.find(" ", lo)
            txt = "…" + txt[cut + 1 if 0 <= cut < lo + 15 else lo:]
        t.insert("end", f"{label}: ", ("name", self._speaker_tag(key, label)))
        t.insert("end", txt, ("partial",) if partial else ())

    # ------------------------------------------------------------ внешний вид
    @property
    def C(self) -> dict:
        return THEMES.get(self.cfg.get("theme"), THEMES["dark"])

    def _build(self) -> None:
        self.style = ttk.Style()
        try:
            self.style.theme_use("clam")
        except tk.TclError:
            pass
        self.top = ttk.Frame(self.root, padding=(10, 10, 10, 6))
        self.top.pack(side="top", fill="x")
        self.title_var = tk.StringVar(value=self.cfg.get("title", "Созвон"))
        self.title_entry = ttk.Entry(self.top, textvariable=self.title_var, font=("Segoe UI", 11))
        self.title_entry.bind("<Key>", lambda e: setattr(self, "title_manual", True))
        self.start_btn = ttk.Button(self.top, text="● Старт", style="Big.TButton", command=self.toggle,
                                    state="disabled", width=9)
        self.start_btn.pack(side="right", padx=(6, 0))
        ttk.Button(self.top, text="⚙", width=3, command=self.open_settings).pack(side="right", padx=(6, 0))
        self.mini_btn = ttk.Button(self.top, text="мини", style="Small.TButton", width=5, command=self.toggle_mini)
        self.mini_btn.pack(side="right", padx=(6, 0))
        self.title_entry.pack(side="left", fill="x", expand=True)  # после кнопок: сжимается поле, не кнопки

        # мини-режим: выбор модели голоса и пара строк живого текста
        import speakers
        self.mini_row = ttk.Frame(self.root, padding=(10, 0, 10, 4))
        ttk.Label(self.mini_row, text="Модель голоса:", style="Muted.TLabel").pack(side="left")
        self.mode_names = {"fast": "Быстро", "balanced": "Баланс", "accurate": "Точно"}
        self.mode_var = tk.StringVar(value=self.mode_names.get(self.cfg.get("speaker_mode", "accurate"), "Точно"))
        mode_box = ttk.Combobox(self.mini_row, textvariable=self.mode_var, state="readonly", width=10,
                                values=[self.mode_names[m] for m in speakers.MODES])
        mode_box.pack(side="left", padx=(6, 0))
        mode_box.bind("<<ComboboxSelected>>", lambda e: self.set_speaker_mode(
            {v: k for k, v in self.mode_names.items()}[self.mode_var.get()]))
        self.mini_text = tk.Text(self.root, height=2, wrap="word", font=("Segoe UI", 10), relief="flat", padx=8,
                                 pady=4, cursor="arrow", undo=False)
        self.mini_text.bind("<Key>", self._readonly_key)
        self.mini = False

        self.bottom = ttk.Frame(self.root, padding=(10, 6, 10, 8))
        self.bottom.pack(side="bottom", fill="x")
        ttk.Button(self.bottom, text="Копировать", command=self.copy_all).pack(side="right")
        self.lvl = tk.Canvas(self.bottom, width=46, height=14, highlightthickness=0)
        self.lvl.pack(side="right", padx=(6, 8))
        self.status_var = tk.StringVar()
        ttk.Label(self.bottom, textvariable=self.status_var, style="Muted.TLabel").pack(side="left", fill="x",
                                                                                        expand=True)

        self.body = tk.Frame(self.root, highlightthickness=1)
        self.body.pack(fill="both", expand=True, padx=10)
        self.text = tk.Text(self.body, wrap="word", font=("Segoe UI", 11), relief="flat", padx=10, pady=8,
                            spacing1=1, spacing3=5, cursor="arrow", undo=False)
        sb = ttk.Scrollbar(self.body, command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.bind("<Key>", self._readonly_key)
        self.text.bind("<Button-3>", self._context_menu)
        self.text.tag_bind("name", "<Button-1>", self._name_click)
        self.text.tag_bind("name", "<Enter>", lambda e: self.text.configure(cursor="hand2"))
        self.text.tag_bind("name", "<Leave>", lambda e: self.text.configure(cursor="arrow"))
        self._hint()

    def _fix_shortcuts(self) -> None:
        """Ctrl+C/V/X/A при русской раскладке: tkinter их не понимает, поэтому ловим по коду клавиши."""
        codes = {86: "<<Paste>>", 67: "<<Copy>>", 88: "<<Cut>>", 65: "<<SelectAll>>"}

        def on_key(e):
            ev = codes.get(e.keycode)
            if ev and e.keysym.lower() not in ("v", "c", "x", "a"):
                if ev == "<<SelectAll>>" and isinstance(e.widget, (tk.Entry, ttk.Entry)):
                    e.widget.select_range(0, "end")
                    e.widget.icursor("end")
                else:
                    e.widget.event_generate(ev)
                return "break"
            return None

        self.root.bind_all("<Control-KeyPress>", on_key, add="+")

        def entry_menu(e):
            w = e.widget
            m = tk.Menu(self.root, tearoff=0)
            m.add_command(label="Вставить", command=lambda: w.event_generate("<<Paste>>"))
            m.add_command(label="Копировать", command=lambda: w.event_generate("<<Copy>>"))
            m.add_command(label="Вырезать", command=lambda: w.event_generate("<<Cut>>"))
            m.tk_popup(e.x_root, e.y_root)
            return "break"

        for cls in ("TEntry", "Entry"):
            self.root.bind_class(cls, "<Button-3>", entry_menu, add="+")

    def apply_look(self) -> None:
        C = self.C
        st = self.style
        st.configure(".", background=C["bg"], foreground=C["text"], fieldbackground=C["field"],
                     bordercolor=C["line"], lightcolor=C["bg"], darkcolor=C["bg"], troughcolor=C["panel"],
                     font=("Segoe UI", 10))
        st.configure("TFrame", background=C["bg"])
        st.configure("TLabel", background=C["bg"], foreground=C["text"])
        st.configure("Muted.TLabel", background=C["bg"], foreground=C["muted"])
        st.configure("TButton", background=C["panel"], foreground=C["text"], padding=(8, 4), relief="flat")
        st.map("TButton", background=[("active", C["line"]), ("disabled", C["bg"])],
               foreground=[("disabled", C["muted"])])
        st.configure("Small.TButton", padding=(6, 4))
        st.configure("Big.TButton", font=("Segoe UI", 10, "bold"), padding=(10, 5))
        st.configure("Rec.TButton", font=("Segoe UI", 10, "bold"), padding=(10, 5), background=C["rec"],
                     foreground="#ffffff")
        st.map("Rec.TButton", background=[("active", C["rec"])])
        st.configure("TEntry", fieldbackground=C["field"], foreground=C["text"], insertcolor=C["text"])
        st.map("TEntry", fieldbackground=[("disabled", C["panel"]), ("readonly", C["panel"])],
               foreground=[("disabled", C["muted"])])
        st.configure("Vertical.TScrollbar", background=C["line"], troughcolor=C["panel"], bordercolor=C["panel"],
                     arrowcolor=C["muted"], lightcolor=C["line"], darkcolor=C["line"])
        st.map("Vertical.TScrollbar", background=[("active", C["muted"])])
        st.configure("TCheckbutton", indicatorbackground=C["field"], indicatorforeground=C["text"])
        st.configure("TRadiobutton", indicatorbackground=C["field"], indicatorforeground=C["text"])
        st.configure("TCombobox", fieldbackground=C["field"], foreground=C["text"], background=C["panel"],
                     arrowcolor=C["text"])
        st.map("TCombobox", fieldbackground=[("readonly", C["field"])], foreground=[("readonly", C["text"])])
        st.configure("TCheckbutton", background=C["bg"], foreground=C["text"])
        st.map("TCheckbutton", background=[("active", C["bg"])])
        st.configure("TRadiobutton", background=C["bg"], foreground=C["text"])
        st.map("TRadiobutton", background=[("active", C["bg"])])
        st.configure("TNotebook", background=C["bg"], bordercolor=C["line"])
        st.configure("TNotebook.Tab", background=C["panel"], foreground=C["muted"], padding=(10, 4))
        st.map("TNotebook.Tab", background=[("selected", C["bg"])], foreground=[("selected", C["text"])])
        st.configure("Treeview", background=C["field"], fieldbackground=C["field"], foreground=C["text"],
                     bordercolor=C["line"])
        st.configure("Treeview.Heading", background=C["panel"], foreground=C["text"])
        st.configure("Horizontal.TScale", background=C["bg"], troughcolor=C["panel"])
        self.root.option_add("*TCombobox*Listbox.background", C["field"])
        self.root.option_add("*TCombobox*Listbox.foreground", C["text"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", C["sel"])
        self.root.configure(bg=C["bg"])
        self.body.configure(bg=C["panel"], highlightbackground=C["line"])
        self.lvl.configure(bg=C["bg"])
        self.text.configure(bg=C["panel"], fg=C["text"], insertbackground=C["text"], selectbackground=C["sel"],
                            selectforeground=C["text"], inactiveselectbackground=C["sel"])
        self.mini_text.configure(bg=C["panel"], fg=C["text"], insertbackground=C["text"],
                                 selectbackground=C["sel"], highlightthickness=0)
        for w in (self.text, self.mini_text):
            w.tag_configure("partial", foreground=C["muted"])
            w.tag_configure("hint", foreground=C["muted"], font=("Segoe UI", 10))
            w.tag_configure("name", font=("Segoe UI", 10 if w is self.mini_text else 11, "bold"))
            w.tag_configure("me", foreground=C["me"])
            for i, col in enumerate(C["speakers"]):
                w.tag_configure(f"spk{i}", foreground=col)
        self.text.tag_configure("time", foreground=C["muted"], font=("Segoe UI", 9))
        self.text.tag_configure("partial", foreground=C["muted"])
        self.text.tag_configure("hint", foreground=C["muted"], font=("Segoe UI", 10))
        self.text.tag_configure("name", font=("Segoe UI", 11, "bold"))
        self.text.tag_configure("me", foreground=C["me"])
        for i, col in enumerate(C["speakers"]):
            self.text.tag_configure(f"spk{i}", foreground=col)
        self.root.attributes("-alpha", max(10, min(100, int(self.cfg.get("alpha", 100)))) / 100)
        self.root.attributes("-topmost", bool(self.cfg.get("topmost")))
        dark_titlebar(self.root, self.cfg.get("theme") == "dark")
        if self.settings_win is not None:
            self.settings_win.configure(bg=C["bg"])
            dark_titlebar(self.settings_win, self.cfg.get("theme") == "dark")
        self._update_start_style()

    def _update_start_style(self) -> None:
        self.start_btn.configure(style="Rec.TButton" if self.session else "Big.TButton")

    def _hint(self) -> None:
        self.text.delete("1.0", "end")
        self.text.insert("end", "Нажмите «Старт» и звоните в любой программе: Телемост, Zoom, Telegram, "
                                "WhatsApp, Meet.\n\nЩелчок по имени — переименовать собеседника. Выделите слово "
                                "и нажмите правую кнопку мыши — исправить ошибку распознавания.\n\n⚙ — настройки: "
                                "тема, прозрачность, микрофон, словарь, календарь.", "hint")

    def set_status(self, s: str) -> None:
        self.status_var.set(s)

    @staticmethod
    def _readonly_key(e):
        if (e.state & 0x4) and e.keysym.lower() in ("c", "a", "insert"):
            return None
        if e.keysym in ("Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next"):
            return None
        return "break"

    # ------------------------------------------------------------ модели и устройства
    def _load(self) -> None:
        try:
            t0 = time.monotonic()
            self.model, self.vad_path, models_dir = engine.load_models(MODELS)
            import speakers
            if len(speakers.available_modes(MODELS)) < len(speakers.MODES):
                # модели голоса не скачались при установке — докачиваем сами (около 160 МБ)
                self.events.put(engine.Event("status", text="Докачиваю модели голоса (около 160 МБ)…"))
                try:
                    errs = engine.download_speaker_models(MODELS, log=log)
                except Exception as e:  # noqa: BLE001
                    errs = [str(e)]
                    log(f"speaker models download failed: {e}")
                self.speaker_download_error = "; ".join(errs)
            self._load_speaker_model()
            log(f"models loaded in {time.monotonic() - t0:.1f}s, speakers={self.embedder.mode if self.embedder else 'no'}")
            import pyaudiowpatch as pyaudio
            self.pa = pyaudio.PyAudio()
            self.events.put(engine.Event("ready"))
        except Exception as e:  # noqa: BLE001
            log(traceback.format_exc())
            self.events.put(engine.Event("fatal", text=str(e)))
        self._fix_shortcuts_once()
        self._check_update()
        self._start_call_watcher()

    def _fix_shortcuts_once(self) -> None:
        """Один раз на каждую версию пересоздать ярлыки (рабочий стол, «Пуск», закреплённый на панели задач)
        с иконкой микрофона и общим идентификатором окна — чтобы иконка была одна и одинаковая."""
        if sys.platform != "win32" or self.cfg.get("shortcuts_version") == VERSION:
            return
        try:
            import setup_app
            setup_app.make_shortcuts()
            self.cfg["shortcuts_version"] = VERSION
            save_cfg(self.cfg)
            log("shortcuts recreated")
        except Exception as e:  # noqa: BLE001
            log(f"shortcuts failed: {e}")

    def _load_speaker_model(self) -> None:
        import speakers
        modes = speakers.available_modes(MODELS)
        if not modes:
            self.embedder = None
            return
        mode = self.cfg.get("speaker_mode", "accurate")
        if mode not in modes:
            mode = modes[-1]
        self.embedder = speakers.Embedder(MODELS, mode)
        self.profiles = speakers.Profiles(PROFILES, self.embedder.key)

    # ------------------------------------------------------------ автообновление
    def _check_update(self) -> None:
        if not self.cfg.get("auto_update", True) or sys.platform != "win32":
            return
        try:
            import updater
            v = updater.check(ROOT)
            if v:
                log(f"update available: {v}")
                self.events.put(engine.Event("update_available", text=v))
        except Exception as e:  # noqa: BLE001
            log(f"update check failed: {e}")

    def _periodic_update_check(self) -> None:
        threading.Thread(target=self._check_update, daemon=True).start()
        self.root.after(6 * 3600 * 1000, self._periodic_update_check)

    def _do_update(self, v: str) -> None:
        if self.session is not None:
            self.update_pending = v  # обновимся после «Стоп»
            return
        self.update_pending = None
        self.start_btn.configure(state="disabled")
        self.set_status(f"Обновляюсь до версии {v}…")

        def work():
            try:
                import updater
                updater.apply(ROOT, log=log)
                self.events.put(engine.Event("updated", text=v))
            except Exception as e:  # noqa: BLE001
                log(traceback.format_exc())
                self.events.put(engine.Event("update_failed", text=str(e)))

        threading.Thread(target=work, daemon=True).start()

    def _start_call_watcher(self) -> None:
        if sys.platform != "win32":
            return
        try:
            import calls
            self.watcher = calls.CallWatcher(
                on_start=lambda key, name: self.events.put(engine.Event("call_start", text=name, extra={"key": key})),
                on_end=lambda key: self.events.put(engine.Event("call_end", extra={"key": key})),
                excluded=lambda: set(self.cfg.get("excluded_apps", [])), log=log)
            self.watcher.enabled = bool(self.cfg.get("call_prompt", True))
            self.watcher.start()
        except Exception:  # noqa: BLE001
            log(traceback.format_exc())

    def refresh_devices(self) -> None:
        if self.pa is None or self.session is not None:
            return
        try:
            import pyaudiowpatch as pyaudio
            self.pa.terminate()
            self.pa = pyaudio.PyAudio()
            self.mics, self.loops = engine.list_devices(self.pa)
        except Exception as e:  # noqa: BLE001
            log(traceback.format_exc())
            messagebox.showerror("Транскрибатор", f"Не удалось получить список устройств:\n{e}")

    def device_names(self) -> tuple[list[str], list[str]]:
        return ([DEFAULT_DEVICE] + [d["name"] for d in self.mics],
                [DEFAULT_DEVICE] + [d["name"].replace(" [Loopback]", "") for d in self.loops])

    def _pick_devices(self) -> tuple[dict, dict]:
        d_mic, d_loop = engine.default_devices(self.pa)
        mic = next((d for d in self.mics if d["name"] == self.cfg["mic"]), d_mic)
        loop = next((d for d in self.loops if d["name"].replace(" [Loopback]", "") == self.cfg["spk"]), d_loop)
        return mic, loop

    # ------------------------------------------------------------ запись
    def toggle(self) -> None:
        if self.session is None:
            self.start()
        else:
            self.stop()

    def start(self, auto_key: str | None = None) -> None:
        if self.session is not None or self.model is None:
            return
        self.refresh_devices()
        folder = Path(self.cfg.get("folder") or default_folder())
        title = safe_name(self.title_var.get())
        try:
            folder.mkdir(parents=True, exist_ok=True)
            mic, loop = self._pick_devices()
            stamp = datetime.now()
            self.file_path = folder / f"{stamp:%d.%m.%y %H.%M} {title}.txt"
            n = 2
            while self.file_path.exists():
                self.file_path = folder / f"{stamp:%d.%m.%y %H.%M} {title} ({n}).txt"
                n += 1
            self.transcript = engine.Transcript(self.file_path, self.cfg.get("my_name") or "Я", self.repl)
            sources = {engine.ME: engine.WasapiSource(self.pa, mic), engine.THEM: engine.WasapiSource(self.pa, loop)}
            self.session = engine.Session(
                self.model, self.vad_path, sources, self.transcript, self.events.put,
                embedder=self.embedder if self.cfg.get("diarize", True) else None,
                profiles=self.profiles, filter_phantoms=self.cfg.get("filter_phantoms", True),
                post_relabel=self.cfg.get("post_relabel", True))
            self.session.start()
        except Exception as e:  # noqa: BLE001
            log(traceback.format_exc())
            self.session = None
            messagebox.showerror("Транскрибатор", f"Не удалось начать запись:\n{e}")
            return
        self.auto_call_key = auto_key
        log(f"start: mic={mic['name']!r} spk={loop['name']!r} file={self.file_path} auto={auto_key}")
        self.cfg["title"] = self.title_var.get()
        save_cfg(self.cfg)
        self.partials.clear()
        self.text.delete("1.0", "end")
        self.start_btn.configure(text="■ Стоп")
        self.title_entry.configure(state="disabled")
        self._update_start_style()
        self._tick_clock()

    def stop(self) -> None:
        if self.session is None:
            return
        self.start_btn.configure(state="disabled", text="…")
        sess = self.session

        def work():
            try:
                sess.stop()
                if sess.dropped:
                    log("filtered: " + " | ".join(sess.dropped))
            except Exception:  # noqa: BLE001
                log(traceback.format_exc())
            self.events.put(engine.Event("stopped"))

        threading.Thread(target=work, daemon=True).start()

    def _tick_clock(self) -> None:
        if self.session is None:
            return
        self.set_status(f"● {engine.fmt_time(self.session.now())}  {self.file_path.name}")
        self.root.after(500, self._tick_clock)

    def _title_tick(self) -> None:
        """Название встречи из календаря, пока запись не идёт и название не вписано вручную."""
        if self.session is None and not self.title_manual:
            t = self.calendar.current_title()
            self.title_var.set(t or "Созвон")
        self.root.after(30000, self._title_tick)

    # ------------------------------------------------------------ события
    def _poll(self) -> None:
        try:
            while True:
                self._handle(self.events.get_nowait())
        except queue.Empty:
            pass
        if self.session is not None:
            lv = self.session.levels()
            self._draw_levels(lv.get(engine.ME, 0.0), lv.get(engine.THEM, 0.0))
        self.root.after(80, self._poll)

    def _draw_levels(self, me: float, them: float) -> None:
        C = self.C
        self.lvl.delete("all")
        for i, rms in enumerate((me, them)):
            db = 20 * math.log10(max(rms, 1e-5))
            frac = min(1.0, max(0.0, (db + 60) / 50))
            y = 2 + i * 7
            self.lvl.create_rectangle(0, y, 46, y + 4, fill=C["line"], width=0)
            self.lvl.create_rectangle(0, y, int(46 * frac), y + 4,
                                      fill=(C["me"] if i == 0 else C["speakers"][0]), width=0)

    def _handle(self, ev: engine.Event) -> None:
        k = ev.kind
        if k == "status":
            self.set_status(ev.text)
        elif k == "ready":
            self.refresh_devices()
            self.start_btn.configure(state="normal")
            upd = self.cfg.pop("just_updated", None)
            if upd:
                save_cfg(self.cfg)
            self.set_status(f"Обновлено до версии {upd}. Готово." if upd else "Готово. Нажмите «Старт».")
            if getattr(self, "speaker_download_error", ""):
                self.set_status("Модели голоса не скачались — подробности в log.txt")
            self.root.after(6 * 3600 * 1000, self._periodic_update_check)
        elif k == "fatal":
            self.set_status("Ошибка загрузки моделей")
            messagebox.showerror("Транскрибатор", f"Не удалось загрузить модели:\n{ev.text}\n\nПодробности в log.txt")
        elif k == "partial":
            if self.session is not None:
                label = self.session.partial_label(ev.speaker)
                self.partials[ev.speaker] = (label, self.repl.apply(ev.text))
                self._schedule_render()
        elif k == "changed":
            self.partials.pop(ev.speaker, None)
            self._schedule_render()
        elif k == "relabeled":
            log(f"relabeled after call: {ev.text} phrases changed")
        elif k == "error":
            log(f"error: {ev.text}")
        elif k == "stopped":
            if self.session is not None:
                self._last_session = self.session
            self.session = None
            self.auto_call_key = None
            self.partials.clear()
            self.start_btn.configure(state="normal", text="● Старт")
            self.title_entry.configure(state="normal")
            self.title_manual = False
            self._update_start_style()
            self._draw_levels(0, 0)
            self._render()
            self.set_status(f"Сохранено: {self.file_path.name}")
            if self.update_pending:
                self._do_update(self.update_pending)
        elif k == "update_available":
            self._do_update(ev.text)
        elif k == "updated":
            log(f"updated to {ev.text}, restarting")
            self.cfg["just_updated"] = ev.text
            if self.root.state() == "normal":
                self.cfg["geometry"] = self.root.geometry()
            save_cfg(self.cfg)
            import updater
            updater.restart(ROOT)
            self.root.destroy()
        elif k == "update_failed":
            self.start_btn.configure(state="normal")
            self.set_status("Обновление не удалось, работаю на старой версии")
        elif k == "call_start":
            if self.session is None and self.model is not None:
                self._show_call_popup(ev.extra["key"], ev.text)
        elif k == "call_end":
            if self.session is not None and self.auto_call_key == ev.extra["key"]:
                self.stop()
            if self.popup is not None and getattr(self.popup, "call_key", None) == ev.extra["key"]:
                self._close_popup()

    # ------------------------------------------------------------ отображение стенограммы
    def _schedule_render(self) -> None:
        if not self._render_pending:
            self._render_pending = True
            self.root.after(60, self._render)

    def _speaker_tag(self, key: str, label: str) -> str:
        if key == engine.ME:
            return "me"
        m = re.search(r"(\d+)$", label)
        if m:
            return f"spk{(int(m.group(1)) - 1) % len(self.C['speakers'])}"
        return f"spk{sum(map(ord, label)) % len(self.C['speakers'])}"

    def _render(self) -> None:
        self._render_pending = False
        if self.mini:
            self._render_mini()
            return
        if self.transcript is None:
            return
        at_bottom = self.text.yview()[1] > 0.98
        first = self.text.yview()[0]
        self.text.delete("1.0", "end")
        for e, label, txt in self.transcript.rows():
            tag = self._speaker_tag(e.speaker, label)
            self.text.insert("end", f"[{engine.fmt_time(e.t_start)}] ", ("time", f"e{e.id}"))
            self.text.insert("end", f"{label}:", ("name", tag, f"e{e.id}"))
            self.text.insert("end", f" {txt}\n", (f"e{e.id}",))
        for spk, (label, txt) in self.partials.items():
            key = engine.ME if spk == engine.ME else label
            self.text.insert("end", f"{label}: ", ("name", self._speaker_tag(key, label)))
            self.text.insert("end", f"{txt}\n", ("partial",))
        if at_bottom:
            self.text.see("end")
        else:
            self.text.yview_moveto(first)

    def _entry_at(self, index: str) -> int | None:
        for t in self.text.tag_names(index):
            if t.startswith("e") and t[1:].isdigit():
                return int(t[1:])
        return None

    # ------------------------------------------------------------ имена собеседников
    def _labels(self) -> list[str]:
        if self.transcript is None:
            return []
        seen = []
        for _, label, _ in self.transcript.rows():
            if label not in seen:
                seen.append(label)
        return seen

    def _name_click(self, e) -> str:
        idx = self.text.index(f"@{e.x},{e.y}")
        eid = self._entry_at(idx)
        if eid is None or self.transcript is None:
            return "break"
        entry = next((x for x in self.transcript.entries if x.id == eid), None)
        if entry is None:
            return "break"
        label = self.transcript.label(entry.speaker)
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label=f"Переименовать «{label}»…", command=lambda: self.rename_speaker(entry.speaker, label))
        sub = tk.Menu(m, tearoff=0)
        for lab in self._labels():
            if lab != label:
                sub.add_command(label=lab, command=lambda lab=lab: self.reassign(eid, lab))
        sub.add_separator()
        sub.add_command(label="Новый человек…", command=lambda: self.reassign(eid, None))
        m.add_cascade(label="Эту реплику сказал(а)…", menu=sub)
        m.tk_popup(e.x_root, e.y_root)
        return "break"

    def _sess(self):
        return self.session or getattr(self, "_last_session", None)

    def rename_speaker(self, key: str, label: str) -> None:
        new = simpledialog.askstring("Имя", f"Как подписывать «{label}»?", initialvalue="" if key != engine.ME
                                     else self.cfg.get("my_name", "Я"), parent=self.root)
        if not new or not new.strip():
            return
        new = new.strip()
        tr = self.transcript
        if key == engine.ME:
            self.cfg["my_name"] = new
            save_cfg(self.cfg)
            tr.me_name = new
            tr.save()
        elif self._sess() is not None:
            self._sess().rename(label, new)  # голос запоминается под этим именем для следующих созвонов
        self._render()

    def reassign(self, eid: int, label: str | None) -> None:
        if label is None:
            label = simpledialog.askstring("Кто сказал", "Имя:", parent=self.root)
            if not label or not label.strip():
                return
            label = label.strip()
        key = engine.ME if label == self.transcript.me_name else label
        if self._sess() is not None:
            self._sess().reassign(eid, key)
        self._render()

    # ------------------------------------------------------------ словарь замен
    def _context_menu(self, e) -> str:
        try:
            sel = self.text.get("sel.first", "sel.last").strip()
        except tk.TclError:
            sel = ""
        m = tk.Menu(self.root, tearoff=0)
        if sel and len(sel) <= 60:
            m.add_command(label=f"Исправить «{sel}»…", command=lambda: self.add_fix(sel))
            m.add_command(label="Копировать", command=lambda: self._copy(sel))
            m.add_separator()
        m.add_command(label="Копировать всё", command=self.copy_all)
        m.add_command(label="Открыть файл", command=self.open_file)
        m.tk_popup(e.x_root, e.y_root)
        return "break"

    def add_fix(self, wrong: str) -> None:
        right = simpledialog.askstring("Исправление",
                                       f"Как правильно пишется «{wrong}»?\n"
                                       "Программа запомнит и будет исправлять сама, в том числе в этом созвоне.",
                                       initialvalue=wrong, parent=self.root)
        if right is None or not right.strip() or right.strip() == wrong:
            return
        pairs = [p for p in self.cfg["replacements"] if p[0].lower() != wrong.lower()]
        pairs.append([wrong, right.strip()])
        self.set_replacements(pairs)

    def set_replacements(self, pairs: list[list[str]]) -> None:
        self.cfg["replacements"] = pairs
        save_cfg(self.cfg)
        self.repl.set(pairs)
        if self.transcript is not None:
            self.transcript.save()
            self._render()

    # ------------------------------------------------------------ всплывающее окно созвона
    def _show_call_popup(self, key: str, app_name: str) -> None:
        self._close_popup()
        C = self.C
        p = tk.Toplevel(self.root)
        p.call_key = key
        p.overrideredirect(True)
        p.attributes("-topmost", True)
        p.configure(bg=C["panel"], highlightthickness=1, highlightbackground=C["accent"])
        title = self.calendar.current_title()
        ttk.Label(p, text=f"Идёт созвон: {app_name}", font=("Segoe UI", 11, "bold"),
                  background=C["panel"]).pack(anchor="w", padx=12, pady=(10, 0))
        if title:
            ttk.Label(p, text=f"«{title}»", background=C["panel"], foreground=C["muted"]).pack(anchor="w", padx=12)
        ttk.Label(p, text="Записывать транскрипцию?", background=C["panel"]).pack(anchor="w", padx=12, pady=(4, 6))
        row = tk.Frame(p, bg=C["panel"])
        row.pack(fill="x", padx=10, pady=(0, 10))

        def rec():
            self._close_popup()
            if title and not self.title_manual:
                self.title_var.set(title)
            self.start(auto_key=key)

        ttk.Button(row, text="● Записать", style="Rec.TButton", command=rec).pack(side="left")
        ttk.Button(row, text="Нет", command=self._close_popup).pack(side="left", padx=6)

        def never():
            exe = key.split("#")[-1].lower() if "#" in key else key.split("_")[0]
            self.cfg.setdefault("excluded_apps", []).append(exe)
            save_cfg(self.cfg)
            self._close_popup()

        ttk.Button(row, text=f"Не предлагать для {app_name}", command=never).pack(side="left")
        p.update_idletasks()
        w, h = p.winfo_reqwidth(), p.winfo_reqheight()
        x = p.winfo_screenwidth() - w - 24
        y = p.winfo_screenheight() - h - 72
        p.geometry(f"+{x}+{y}")
        self.popup = p
        p.after(45000, lambda: self._close_popup() if self.popup is p else None)

    def _close_popup(self) -> None:
        if self.popup is not None:
            try:
                self.popup.destroy()
            except tk.TclError:
                pass
            self.popup = None

    # ------------------------------------------------------------ настройки
    def open_settings(self) -> None:
        if self.settings_win is not None and self.settings_win.winfo_exists():
            self.settings_win.lift()
            return
        if not self.mics:
            self.refresh_devices()
        C = self.C
        w = tk.Toplevel(self.root)
        self.settings_win = w
        w.title("Настройки")
        w.configure(bg=C["bg"])
        w.geometry("600x640")
        w.attributes("-topmost", bool(self.cfg.get("topmost")))
        dark_titlebar(w, self.cfg.get("theme") == "dark")
        nb = ttk.Notebook(w)
        nb.pack(fill="both", expand=True, padx=8, pady=8)

        # --- Вид
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="Вид")
        theme = tk.StringVar(value=self.cfg.get("theme", "dark"))
        ttk.Label(f, text="Тема").grid(row=0, column=0, sticky="w", pady=4)
        tf = ttk.Frame(f)
        tf.grid(row=0, column=1, sticky="w")
        for val, txt in (("dark", "Тёмная"), ("light", "Светлая")):
            ttk.Radiobutton(tf, text=txt, value=val, variable=theme,
                            command=lambda: self._set("theme", theme.get(), look=True)).pack(side="left", padx=(0, 12))
        ttk.Label(f, text="Непрозрачность окна").grid(row=1, column=0, sticky="w", pady=(12, 4))
        alpha = tk.IntVar(value=int(self.cfg.get("alpha", 100)))
        alpha_lbl = ttk.Label(f, text=f"{alpha.get()}%")
        alpha_lbl.grid(row=1, column=2, sticky="w", padx=6, pady=(12, 4))

        def on_alpha(v):
            val = int(float(v))
            alpha_lbl.configure(text=f"{val}%")
            self.cfg["alpha"] = val
            self.root.attributes("-alpha", val / 100)

        ttk.Scale(f, from_=10, to=100, orient="horizontal", variable=alpha, command=on_alpha, length=260).grid(
            row=1, column=1, sticky="w", pady=(12, 4))
        ttk.Label(f, text="10% — еле видно, 100% — обычное окно", style="Muted.TLabel").grid(
            row=2, column=1, sticky="w")
        top = tk.BooleanVar(value=bool(self.cfg.get("topmost")))
        ttk.Checkbutton(f, text="Поверх всех окон", variable=top,
                        command=lambda: self._set("topmost", top.get(), look=True)).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(14, 4))
        ttk.Label(f, text="При запуске открывать").grid(row=4, column=0, sticky="nw", pady=(14, 4))
        sm = tk.StringVar(value=self.cfg.get("start_mode", "window"))
        smf = ttk.Frame(f)
        smf.grid(row=4, column=1, columnspan=2, sticky="w", pady=(14, 4))
        for val, txt in (("window", "окном — размер и место как в прошлый раз"), ("maximized", "на весь экран"),
                         ("minimized", "свёрнутым в панель задач"),
                         ("mini", "мини-полоской: Старт, модель голоса и 2 строки текста")):
            ttk.Radiobutton(smf, text=txt, value=val, variable=sm,
                            command=lambda: self._set("start_mode", sm.get())).pack(anchor="w")

        def compact():
            self.root.state("normal")
            if self.mini:
                self.toggle_mini()
            w_, h_ = 380, 260  # самый маленький размер обычного окна
            x = self.root.winfo_screenwidth() - w_ - 20
            y = self.root.winfo_screenheight() - h_ - 80
            self.root.geometry(f"{w_}x{h_}+{x}+{y}")
            self._set("geometry", self.root.geometry())

        ttk.Button(f, text="Компактно в правый нижний угол", command=compact).grid(row=5, column=1, sticky="w",
                                                                                 pady=(8, 0))
        ttk.Label(f, text="Размер и место окна запоминаются при закрытии: растяните окно как удобно.",
                  style="Muted.TLabel", wraplength=360).grid(row=6, column=1, columnspan=2, sticky="w", pady=(4, 0))
        au = tk.BooleanVar(value=bool(self.cfg.get("auto_update", True)))
        ttk.Checkbutton(f, text="Обновляться автоматически (с GitHub)", variable=au,
                        command=lambda: self._set("auto_update", au.get())).grid(row=7, column=0, columnspan=2,
                                                                                sticky="w", pady=(16, 0))
        upd_info = tk.StringVar()

        def check_now():
            upd_info.set("Проверяю…")

            def work():
                try:
                    import updater
                    v = updater.check(ROOT)
                    msg = f"Есть версия {v} — обновляюсь" if v else f"У вас последняя версия ({VERSION})"
                    if v:
                        self.events.put(engine.Event("update_available", text=v))
                except Exception as e:  # noqa: BLE001
                    msg = f"Не удалось проверить: {e}"
                self.root.after(0, lambda: upd_info.set(msg))

            threading.Thread(target=work, daemon=True).start()

        ttk.Button(f, text="Проверить обновления сейчас", command=check_now).grid(row=8, column=0, sticky="w",
                                                                                pady=(6, 0))
        ttk.Label(f, textvariable=upd_info, style="Muted.TLabel").grid(row=8, column=1, sticky="w", padx=8)

        # --- Звук и файлы
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="Звук и файлы")
        mics, spks = self.device_names()
        ttk.Label(f, text="Мой микрофон").grid(row=0, column=0, sticky="w", pady=4)
        mic_box = ttk.Combobox(f, textvariable=self.mic_var, values=mics, state="readonly", width=42)
        mic_box.grid(row=0, column=1, sticky="ew", pady=4)
        mic_box.bind("<<ComboboxSelected>>", lambda e: self._set("mic", self.mic_var.get()))
        ttk.Label(f, text="Звук собеседника").grid(row=1, column=0, sticky="w", pady=4)
        spk_box = ttk.Combobox(f, textvariable=self.spk_var, values=spks, state="readonly", width=42)
        spk_box.grid(row=1, column=1, sticky="ew", pady=4)
        spk_box.bind("<<ComboboxSelected>>", lambda e: self._set("spk", self.spk_var.get()))

        def refresh():
            self.refresh_devices()
            m, s = self.device_names()
            mic_box["values"], spk_box["values"] = m, s

        ttk.Button(f, text="Обновить список (подключили новую гарнитуру)", command=refresh).grid(row=2, column=1, sticky="w", pady=(2, 10))
        ttk.Label(f, text="Если в звонке Bluetooth-наушники, выберите в «Звук собеседника» устройство "
                          "«Головной телефон / Hands-Free».", style="Muted.TLabel", wraplength=480).grid(
            row=3, column=0, columnspan=2, sticky="w")
        ttk.Label(f, text="Папка для файлов").grid(row=4, column=0, sticky="w", pady=(14, 4))
        folder = tk.StringVar(value=self.cfg.get("folder"))
        ttk.Label(f, textvariable=folder, style="Muted.TLabel", wraplength=360).grid(row=4, column=1, sticky="w",
                                                                                    pady=(14, 4))
        ff = ttk.Frame(f)
        ff.grid(row=5, column=1, sticky="w")

        def pick():
            d = filedialog.askdirectory(initialdir=folder.get(), title="Куда сохранять транскрипции", parent=w)
            if d:
                folder.set(str(Path(d)))
                self._set("folder", str(Path(d)))

        ttk.Button(ff, text="Выбрать…", command=pick).pack(side="left")
        ttk.Button(ff, text="Открыть папку", command=self.open_folder).pack(side="left", padx=6)
        ph = tk.BooleanVar(value=bool(self.cfg.get("filter_phantoms", True)))
        ttk.Checkbutton(f, text="Убирать призрачные «Okay», «Mm» во время чужой речи", variable=ph,
                        command=lambda: self._set("filter_phantoms", ph.get())).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(16, 0))
        f.columnconfigure(1, weight=1)

        # --- Собеседники
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="Собеседники")
        ttk.Label(f, text="Моё имя в транскрипции").grid(row=0, column=0, sticky="w", pady=4)
        my = tk.StringVar(value=self.cfg.get("my_name", "Я"))
        e_my = ttk.Entry(f, textvariable=my, width=28)
        e_my.grid(row=0, column=1, sticky="w", pady=4)

        def save_my(*_):
            v = my.get().strip() or "Я"
            self._set("my_name", v)
            if self.transcript is not None:
                self.transcript.me_name = v
                self.transcript.save()
                self._render()

        e_my.bind("<FocusOut>", save_my)
        e_my.bind("<Return>", save_my)
        dz = tk.BooleanVar(value=bool(self.cfg.get("diarize", True)))
        ttk.Checkbutton(f, text="Различать собеседников по голосу (Собеседник 1, 2, 3…)", variable=dz,
                        command=lambda: self._set("diarize", dz.get())).grid(row=1, column=0, columnspan=2,
                                                                            sticky="w", pady=(10, 2))
        ttk.Label(f, text="Щёлкните по имени в тексте и впишите, например, «Кристина». Голос запомнится, "
                          "и в следующих созвонах программа подпишет его сама. Каждое исправление "
                          "«Эту реплику сказал(а)…» уточняет голос.", style="Muted.TLabel",
                  wraplength=480).grid(row=2, column=0, columnspan=2, sticky="w")
        import speakers
        mf = ttk.Frame(f)
        mf.grid(row=3, column=0, columnspan=2, sticky="w", pady=(12, 0))
        ttk.Label(mf, text="Модель голоса").pack(anchor="w")
        smode = tk.StringVar(value=self.cfg.get("speaker_mode", "accurate"))
        have = speakers.available_modes(MODELS)

        def set_mode():
            self.set_speaker_mode(smode.get())

        for val in speakers.MODES:
            rb = ttk.Radiobutton(mf, text=speakers.MODE_TITLES[val], value=val, variable=smode, command=set_mode)
            rb.pack(anchor="w")
            if val not in have:
                rb.configure(state="disabled")
        if len(have) < len(speakers.MODES):
            ttk.Label(mf, text="Серые режимы ещё не скачаны: программа докачает их при следующем запуске "
                               "(нужен интернет).", style="Muted.TLabel", wraplength=480).pack(anchor="w")
        pr = tk.BooleanVar(value=bool(self.cfg.get("post_relabel", True)))
        ttk.Checkbutton(mf, text="После «■ Стоп» (конец записи) перепроверить, кто что сказал", variable=pr,
                        command=lambda: self._set("post_relabel", pr.get())).pack(anchor="w", pady=(6, 0))
        ttk.Label(f, text="Запомненные голоса").grid(row=5, column=0, sticky="w", pady=(14, 0))
        ttk.Label(f, text="Сюда сами попадают люди, которых вы подписали по имени в тексте звонка "
                          "(щелчок по «Собеседник 2» → «Переименовать»). Вписать имя здесь нельзя: "
                          "программе нужен голос из звонка.", style="Muted.TLabel", wraplength=480).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(0, 4))
        lb = tk.Listbox(f, height=7, bg=C["field"], fg=C["text"], selectbackground=C["sel"], relief="flat",
                        highlightthickness=1, highlightbackground=C["line"])
        lb.grid(row=7, column=0, columnspan=2, sticky="nsew")
        for n in self.profiles.names() if self.profiles else []:
            lb.insert("end", n)

        def forget():
            sel = lb.curselection()
            if sel and self.profiles:
                self.profiles.delete(lb.get(sel[0]))
                lb.delete(sel[0])

        ttk.Button(f, text="Удалить выбранного человека из памяти", command=forget).grid(row=8, column=0, sticky="w", pady=6)
        f.columnconfigure(1, weight=1)
        f.rowconfigure(7, weight=1)

        # --- Словарь
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="Словарь")
        ttk.Label(f, text="Самый быстрый способ: выделите неверное слово в тексте → правая кнопка мыши → "
                          "«Исправить». Здесь можно поправить или удалить записи.", style="Muted.TLabel",
                  wraplength=500).pack(anchor="w")
        tv = ttk.Treeview(f, columns=("a", "b"), show="headings", height=9)
        tv.heading("a", text="Распознаётся как")
        tv.heading("b", text="Писать")
        tv.pack(fill="both", expand=True, pady=8)
        for a, b in self.cfg["replacements"]:
            tv.insert("", "end", values=(a, b))
        row = ttk.Frame(f)
        row.pack(fill="x")
        va, vb = tk.StringVar(), tk.StringVar()
        ttk.Entry(row, textvariable=va, width=20).pack(side="left")
        ttk.Label(row, text=" → ").pack(side="left")
        ttk.Entry(row, textvariable=vb, width=20).pack(side="left")

        def sync():
            self.set_replacements([list(tv.item(i, "values")) for i in tv.get_children()])

        def add():
            a, b = va.get().strip(), vb.get().strip()
            if a and b:
                for i in tv.get_children():
                    if tv.item(i, "values")[0].lower() == a.lower():
                        tv.delete(i)
                tv.insert("", "end", values=(a, b))
                va.set("")
                vb.set("")
                sync()

        def remove():
            for i in tv.selection():
                tv.delete(i)
            sync()

        def on_select(_):
            sel = tv.selection()
            if sel:
                a, b = tv.item(sel[0], "values")
                va.set(a)
                vb.set(b)

        tv.bind("<<TreeviewSelect>>", on_select)
        ttk.Button(row, text="Добавить", command=add).pack(side="left", padx=6)
        ttk.Button(row, text="Удалить", command=remove).pack(side="left")

        # --- Созвоны и календарь
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="Созвоны")
        cp = tk.BooleanVar(value=bool(self.cfg.get("call_prompt", True)))

        def set_cp():
            self._set("call_prompt", cp.get())
            if getattr(self, "watcher", None):
                self.watcher.enabled = cp.get()

        ttk.Checkbutton(f, text="Предлагать запись, когда начинается звонок", variable=cp, command=set_cp).grid(
            row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(f, text="В углу экрана всплывёт окошко «Идёт созвон — записывать?». Оно появляется, только "
                          "когда одна программа (Telegram, Zoom, браузер) одновременно слушает ваш микрофон и "
                          "играет голос собеседника. На голосовые сообщения и диктовку не реагирует. Если запись "
                          "начата из окошка, она сама остановится, когда звонок закончится.\n\nПоле ниже обычно пустое: "
                          "оно заполняется само кнопкой «Не предлагать для…» в окошке. Вручную — через запятую, "
                          "например: chrome.exe, discord.exe",
                  style="Muted.TLabel", wraplength=500).grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 8))
        ex = tk.StringVar(value=", ".join(self.cfg.get("excluded_apps", [])))
        ttk.Label(f, text="Программы, где окошко\nне показывать").grid(row=2, column=0, sticky="w")
        e_ex = ttk.Entry(f, textvariable=ex, width=40)
        e_ex.grid(row=2, column=1, sticky="ew")

        def save_ex(*_):
            self._set("excluded_apps", [x.strip().lower() for x in ex.get().split(",") if x.strip()])

        e_ex.bind("<FocusOut>", save_ex)
        e_ex.bind("<Return>", save_ex)
        ttk.Label(f, text="Google Календарь: секретный адрес iCal").grid(row=3, column=0, columnspan=2, sticky="w",
                                                                         pady=(18, 2))
        url = tk.StringVar(value=self.cfg.get("ical_url", ""))
        ttk.Entry(f, textvariable=url, width=60, show="•").grid(row=4, column=0, columnspan=2, sticky="ew")
        info = tk.StringVar()
        ttk.Label(f, textvariable=info, style="Muted.TLabel", wraplength=500, justify="left").grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))

        def check():
            self._set("ical_url", url.get().strip())
            self.calendar.set_url(url.get())
            info.set("Проверяю…")

            def work():
                self.calendar.refresh(force=True)
                if self.calendar.error:
                    msg = "Не получилось: " + self.calendar.error
                else:
                    up = self.calendar.upcoming(3)
                    msg = "Работает. Ближайшие встречи:\n" + "\n".join(up) if up else "Работает, ближайших встреч нет."
                self.root.after(0, lambda: info.set(msg))

            threading.Thread(target=work, daemon=True).start()

        ttk.Button(f, text="Сохранить и проверить", command=check).grid(row=5, column=0, sticky="w", pady=6)
        ttk.Label(f, text="Брать встречи, где есть другие участники, ссылка на звонок или эти слова в названии:",
                  wraplength=500).grid(row=8, column=0, columnspan=2, sticky="w", pady=(14, 2))
        kw = tk.StringVar(value=", ".join(self.cfg.get("call_keywords") or []))
        e_kw = ttk.Entry(f, textvariable=kw, width=60)
        e_kw.grid(row=9, column=0, columnspan=2, sticky="ew")

        def save_kw(*_):
            words = [x.strip() for x in kw.get().split(",") if x.strip()]
            self._set("call_keywords", words)
            self.calendar.keywords = words
            if self.calendar.url:
                threading.Thread(target=lambda: self.calendar.refresh(force=True), daemon=True).start()

        e_kw.bind("<FocusOut>", save_kw)
        e_kw.bind("<Return>", save_kw)
        ttk.Label(f, text="Вставляется один раз. Дальше название текущей встречи подставляется само. "
                          "В интернет уходит только этот запрос к календарю, звук и текст остаются на ноутбуке.",
                  style="Muted.TLabel", wraplength=500).grid(row=7, column=0, columnspan=2, sticky="w", pady=(10, 0))
        f.columnconfigure(1, weight=1)

        ttk.Label(w, text=f"Версия {VERSION}", style="Muted.TLabel").pack(side="bottom", anchor="e", padx=10,
                                                                         pady=(0, 6))
        w.protocol("WM_DELETE_WINDOW", lambda: (save_cfg(self.cfg), w.destroy()))

    def _set(self, key, value, look: bool = False) -> None:
        self.cfg[key] = value
        save_cfg(self.cfg)
        if look:
            self.apply_look()
            if self.settings_win is not None:
                self.settings_win.attributes("-topmost", bool(self.cfg.get("topmost")))
            self._render() if self.transcript else None

    # ------------------------------------------------------------ кнопки
    def _copy(self, txt: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(txt)

    def copy_all(self) -> None:
        if self.transcript is None:
            return
        self._copy(self.transcript.render())
        self.set_status("Текст скопирован")

    def open_folder(self) -> None:
        p = Path(self.cfg.get("folder") or default_folder())
        p.mkdir(parents=True, exist_ok=True)
        self._open(p)

    def open_file(self) -> None:
        if self.file_path and self.file_path.exists():
            self._open(self.file_path)

    @staticmethod
    def _open(p: Path) -> None:
        if sys.platform == "win32":
            os.startfile(p)  # noqa: S606
        else:
            subprocess.Popen(["xdg-open", str(p)])

    def on_close(self) -> None:
        if self.session is not None:
            if not messagebox.askyesno("Транскрибатор", "Идёт запись. Остановить и закрыть?"):
                return
            try:
                self.session.stop()
            except Exception:  # noqa: BLE001
                log(traceback.format_exc())
        if self.root.state() == "normal":
            self.cfg["mini_geometry" if self.mini else "geometry"] = self.root.geometry()
        self.cfg["was_mini"] = self.mini
        self.cfg["title"] = self.title_var.get()
        save_cfg(self.cfg)
        self.root.destroy()


def main() -> None:
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Transcriber.App")
        except Exception:  # noqa: BLE001
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log(traceback.format_exc())
        try:
            messagebox.showerror("Транскрибатор", f"Ошибка: {e}\nПодробности в log.txt")
        except Exception:  # noqa: BLE001
            pass
