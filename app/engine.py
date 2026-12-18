"""Движок транскрибатора: захват звука, нарезка речи (Silero VAD), распознавание (GigaAM-v4).

Два независимых потока: микрофон ("Я") и звук компьютера ("Собеседник").
Каждый поток режется на фразы по паузам, фраза распознаётся целиком,
а пока человек говорит, раз в ~0.8 с распознаётся черновик (partial).
"""

from __future__ import annotations

import difflib
import os
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

SR = 16_000
FRAME = 512  # 32 мс — окно Silero VAD
FRAME_SEC = FRAME / SR

ME = "Я"
THEM = "Собеседник"

ASR_MODEL = "gigaam-v4-e2e-rnnt"
ASR_QUANT = "int8"


@dataclass
class Tuning:
    speech_on: float = 0.5        # вероятность речи, с которой начинается фраза
    speech_off: float = 0.35      # ниже этого кадр считается тишиной
    end_silence: float = 0.6      # пауза, после которой фраза считается законченной, с
    pre_roll: float = 0.3         # сколько звука до начала речи захватить, с
    min_voiced: float = 0.25      # фразы короче этого выбрасываются (щелчки, кашель), с
    soft_max: float = 10.0        # после этой длины режем на первой же паузе в речи, с
    hard_max: float = 15.0        # жёсткий предел длины куска, с
    partial_every: float = 0.8    # как часто обновлять черновик, с
    idle_close: float = 0.35      # звук перестал приходить (loopback молчит) — закрываем фразу, с


# ---------------------------------------------------------------- VAD

class SileroVad:
    """Потоковый Silero VAD v5 (ONNX). Один экземпляр на один источник звука."""

    def __init__(self, model_path: Path):
        import onnxruntime as ort

        so = ort.SessionOptions()
        so.intra_op_num_threads = 1
        so.inter_op_num_threads = 1
        self._sess = ort.InferenceSession(str(model_path), sess_options=so, providers=["CPUExecutionProvider"])
        self.reset()

    def reset(self) -> None:
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._ctx = np.zeros((1, 64), dtype=np.float32)

    def prob(self, frame: np.ndarray) -> float:
        x = np.concatenate((self._ctx, frame.reshape(1, -1)), axis=1)
        out, self._state = self._sess.run(
            ["output", "stateN"], {"input": x, "state": self._state, "sr": np.array([SR], dtype=np.int64)}
        )
        self._ctx = x[:, -64:]
        return float(out.reshape(-1)[0])


# ---------------------------------------------------------------- нарезка на фразы

@dataclass
class Segment:
    speaker: str
    audio: np.ndarray
    t_start: float  # секунды от начала записи
    t_end: float
    final: bool
    seg_id: int


class Segmenter:
    """Принимает 16 кГц моно и выдаёт черновики и законченные фразы."""

    def __init__(self, speaker: str, vad: SileroVad, tune: Tuning, emit: Callable[[Segment], None]):
        self.speaker = speaker
        self.vad = vad
        self.t = tune
        self.emit = emit
        self._pending = np.zeros(0, dtype=np.float32)
        self._pending_t = 0.0  # время начала self._pending
        self._pre: deque[np.ndarray] = deque(maxlen=max(1, int(tune.pre_roll / FRAME_SEC)))
        self._buf: list[np.ndarray] = []
        self._in_speech = False
        self._seg_start = 0.0
        self._voiced = 0
        self._silence = 0
        self._since_partial = 0
        self._last_frame_end = 0.0
        self._last_audio_wall = time.monotonic()
        self._seg_id = 0
        self.level = 0.0

    # audio: 16 кГц моно, t_end: время конца куска в секундах от начала записи
    def push(self, audio: np.ndarray, t_end: float) -> None:
        self._last_audio_wall = time.monotonic()
        if audio.size == 0:
            return
        self.level = float(np.sqrt(np.mean(audio * audio)))
        start = t_end - audio.size / SR
        if self._pending.size == 0 or start > self._pending_t + self._pending.size / SR + 0.1:
            # был разрыв (loopback молчал): старый хвост и «предзапись» к новому звуку не относятся
            if self._pending.size and not self._in_speech:
                self._pending = np.zeros(0, dtype=np.float32)
            if not self._in_speech:
                self._pre.clear()
                self._pending_t = start
            elif self._pending.size == 0:
                self._pending_t = start
        self._pending = np.concatenate((self._pending, audio))
        n = self._pending.size // FRAME
        for i in range(n):
            fr = self._pending[i * FRAME:(i + 1) * FRAME]
            f_end = self._pending_t + (i + 1) * FRAME_SEC
            self._frame(fr, f_end)
        self._pending = self._pending[n * FRAME:]
        self._pending_t += n * FRAME_SEC

    def tick(self) -> None:
        """Вызывается периодически: если звук перестал приходить посреди фразы — закрыть её."""
        if self._in_speech and time.monotonic() - self._last_audio_wall > self.t.idle_close:
            self._finish(self._last_frame_end)
            self.level = 0.0

    def flush(self) -> None:
        if self._in_speech:
            self._finish(self._last_frame_end)

    # ---- внутреннее
    def _frame(self, fr: np.ndarray, f_end: float) -> None:
        self._last_frame_end = f_end
        p = self.vad.prob(fr)
        t = self.t
        if not self._in_speech:
            self._pre.append(fr)
            if p >= t.speech_on:
                self._in_speech = True
                self._buf = list(self._pre)
                self._pre.clear()
                self._seg_start = f_end - len(self._buf) * FRAME_SEC
                self._voiced = 1
                self._silence = 0
                self._since_partial = 0
                self._seg_id += 1
            return

        self._buf.append(fr)
        self._since_partial += 1
        if p >= t.speech_off:
            self._voiced += 1
            self._silence = 0
        else:
            self._silence += 1

        length = len(self._buf) * FRAME_SEC
        if self._silence * FRAME_SEC >= t.end_silence:
            # отрезаем хвостовую тишину, оставляя 0.2 с
            keep = len(self._buf) - self._silence + int(0.2 / FRAME_SEC)
            self._buf = self._buf[:max(1, keep)]
            self._finish(self._seg_start + len(self._buf) * FRAME_SEC)
            return
        if (length >= t.soft_max and p < t.speech_off) or length >= t.hard_max:
            self._finish(f_end, continue_speech=True)
            return
        if self._since_partial * FRAME_SEC >= t.partial_every:
            self._since_partial = 0
            self.emit(Segment(self.speaker, np.concatenate(self._buf), self._seg_start, f_end, False, self._seg_id))

    def _finish(self, t_end: float, continue_speech: bool = False) -> None:
        audio = np.concatenate(self._buf) if self._buf else np.zeros(0, dtype=np.float32)
        voiced_sec = self._voiced * FRAME_SEC
        seg_id = self._seg_id
        start = self._seg_start
        self._buf = []
        self._voiced = 0
        self._silence = 0
        self._since_partial = 0
        if continue_speech:
            self._seg_id += 1
            self._seg_start = t_end
            self._in_speech = True
        else:
            self._in_speech = False
            self.vad.reset()
        if voiced_sec >= self.t.min_voiced and audio.size:
            self.emit(Segment(self.speaker, audio, start, t_end, True, seg_id))
        else:
            # пустышка: сообщаем, чтобы интерфейс стёр черновик
            self.emit(Segment(self.speaker, np.zeros(0, dtype=np.float32), start, t_end, True, seg_id))


# ---------------------------------------------------------------- распознавание

class AsrWorker(threading.Thread):
    """Один поток распознавания на оба источника. Законченные фразы важнее черновиков."""

    def __init__(self, model, on_text: Callable[[Segment, str, float], None]):
        super().__init__(daemon=True, name="asr")
        self.model = model
        self.on_text = on_text
        self._finals: deque[Segment] = deque()
        self._partials: dict[str, Segment] = {}
        self._cv = threading.Condition()
        self._stop = False

    def submit(self, seg: Segment) -> None:
        with self._cv:
            if seg.final:
                self._partials.pop(seg.speaker, None)
                self._finals.append(seg)
            else:
                self._partials[seg.speaker] = seg  # старый черновик больше не нужен
            self._cv.notify()

    def stop(self) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify()

    def drain(self, timeout: float = 20.0) -> None:
        """Дождаться распознавания всех законченных фраз."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self._cv:
                if not self._finals and not self._busy_final:
                    return
            time.sleep(0.05)

    _busy_final = False

    def has_final(self, speaker: str) -> bool:
        with self._cv:
            return any(f.speaker == speaker for f in self._finals) or (self._busy_final and self._busy_spk == speaker)

    def run(self) -> None:
        while True:
            with self._cv:
                while not self._stop and not self._finals and not self._partials:
                    self._cv.wait()
                if self._stop and not self._finals:
                    return
                if self._finals:
                    seg = self._finals.popleft()
                    self._busy_final = True
                    self._busy_spk = seg.speaker
                else:
                    spk = next(iter(self._partials))
                    seg = self._partials.pop(spk)
            text = ""
            t0 = time.monotonic()
            try:
                if seg.audio.size:
                    text = self.model.recognize(seg.audio).strip()
            except Exception as e:  # noqa: BLE001
                text = ""
                self.on_text(seg, f"__error__ {e}", 0.0)
            dt = time.monotonic() - t0
            with self._cv:
                if seg.final:
                    self._busy_final = False
                # черновик, устаревший к моменту готовности, не показываем
                stale = (not seg.final) and any(f.speaker == seg.speaker for f in self._finals)
            if not stale:
                self.on_text(seg, text, dt)


ASR_REPO = "istupakov/gigaam-v4-onnx"
ASR_FILES = ["config.json", "v4_rnnt_encoder.int8.onnx", "v4_rnnt_e2e_decoder.int8.onnx",
             "v4_rnnt_e2e_joint.int8.onnx", "v4_rnnt_e2e_vocab.txt"]
VAD_REPO = "istupakov/silero-vad-onnx"
VAD_FILES = ["silero_vad.onnx"]


def download_models(models_dir: Path) -> None:
    """Один раз при установке: скачать модели в папку программы (нужен интернет)."""
    import urllib.request

    from huggingface_hub import hf_hub_download

    for repo, files, sub in ((ASR_REPO, ASR_FILES, "gigaam-v4"), (VAD_REPO, VAD_FILES, "silero-vad")):
        for f in files:
            hf_hub_download(repo, f, local_dir=models_dir / sub)
    download_speaker_models(models_dir)


SPK_HF_REPO = "csukuangfj/speaker-embedding-models"  # те же файлы, что в релизах sherpa-onnx на GitHub


def download_speaker_models(models_dir: Path, log=print) -> list[str]:
    """Модели голоса: сначала с Hugging Face (оттуда же качается распознавание), при неудаче — с GitHub.
    Возвращает список ошибок (пустой — всё скачано)."""
    import urllib.request

    import speakers

    errors = []
    for name in speakers.ALL_MODELS:
        spk = models_dir / "speaker" / f"{name}.onnx"
        if spk.exists() and spk.stat().st_size > 1_000_000:
            continue
        spk.parent.mkdir(parents=True, exist_ok=True)
        log(f"  downloading {name}")
        try:
            from huggingface_hub import hf_hub_download
            hf_hub_download(SPK_HF_REPO, f"{name}.onnx", local_dir=models_dir / "speaker")
            continue
        except Exception as e:  # noqa: BLE001
            log(f"  huggingface failed for {name}: {e}")
        try:
            tmp = spk.with_suffix(".part")
            urllib.request.urlretrieve(speakers.BASE_URL + urllib.request.quote(f"{name}.onnx"), tmp)
            os.replace(tmp, spk)
        except Exception as e:  # noqa: BLE001
            log(f"  github failed for {name}: {e}")
            errors.append(f"{name}: {e}")
    return errors


def load_models(models_dir: Path):
    """Загружает модели только из локальной папки — в интернет не ходит.
    Возвращает (распознаватель, путь к VAD, путь к модели голосов или None)."""
    import onnx_asr

    asr_dir = models_dir / "gigaam-v4"
    vad_path = models_dir / "silero-vad" / "silero_vad.onnx"
    missing = [f for f in ASR_FILES if not (asr_dir / f).exists()] + ([] if vad_path.exists() else ["silero_vad.onnx"])
    if missing:
        raise FileNotFoundError("Не хватает файлов моделей: " + ", ".join(missing) + ". Запустите install.bat ещё раз.")
    model = onnx_asr.load_model(ASR_MODEL, path=str(asr_dir), quantization=ASR_QUANT)
    return model, vad_path, models_dir


# ---------------------------------------------------------------- стенограмма

MERGE_GAP = 3.0           # паузы короче этого внутри речи одного человека не разрывают реплику, с
PHANTOM_MAX_WORDS = 3     # «Okay», «Mm», «I don't» — короткие латинские обрывки
INTERJECTION_WORDS = 2    # «угу», «да, да» собеседника не разрывают чужой монолог


def _envelope(audio: np.ndarray, t0: float, w0: float, w1: float, hop: int = 160) -> np.ndarray:
    """Огибающая громкости (100 точек в секунду) куска [w0, w1] абсолютного времени."""
    n = int((w1 - w0) * SR) // hop
    out = np.zeros(max(n, 1), dtype=np.float32)
    off = int(round((t0 - w0) * SR))
    for k in range(len(out)):
        i = k * hop - off
        if i + hop <= 0 or i >= audio.size:
            continue
        x = audio[max(0, i):min(audio.size, i + hop)]
        out[k] = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
    return np.log(out + 1e-4)


def _lag(a: np.ndarray, a_t0: float, b: np.ndarray, b_t0: float, w0: float, w1: float,
         max_lag: float = 1.0) -> float | None:
    """На сколько секунд звук b запаздывает относительно a (по совпадению огибающих)."""
    ea, eb = _envelope(a, a_t0, w0, w1), _envelope(b, b_t0, w0, w1)
    if ea.size < 20:
        return None
    ea, eb = ea - ea.mean(), eb - eb.mean()
    if ea.std() < 1e-3 or eb.std() < 1e-3:
        return None
    m = int(max_lag * 100)
    best, best_k = -1e9, 0
    for k in range(-m, m + 1):
        if k >= 0:
            x, y = ea[: ea.size - k], eb[k:]
        else:
            x, y = ea[-k:], eb[: eb.size + k]
        if x.size < 20:
            continue
        c = float(np.dot(x, y)) / x.size
        if c > best:
            best, best_k = c, k
    return best_k / 100.0


def _unit(v: np.ndarray) -> np.ndarray:
    return v / (np.linalg.norm(v) + 1e-9)


def has_cyrillic(s: str) -> bool:
    return any("а" <= ch <= "я" or ch == "ё" for ch in s.lower())


def _norm(w: str) -> str:
    return "".join(ch for ch in w.lower().replace("ё", "е") if ch.isalnum())


def fmt_time(t: float) -> str:
    t = max(0, int(t))
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


class Replacements:
    """Словарь замен: «Смарт» -> «Смарент». Целые слова и фразы, без учёта регистра."""

    def __init__(self, pairs: list[list[str]] | None = None):
        self.set(pairs or [])

    def set(self, pairs: list[list[str]]) -> None:
        import re

        self.pairs = [(a.strip(), b.strip()) for a, b in pairs if a.strip()]
        self._rx = [(re.compile(r"(?<!\w)" + re.escape(a) + r"(?!\w)", re.IGNORECASE), b) for a, b in self.pairs]

    def apply(self, text: str) -> str:
        for rx, b in self._rx:
            def rep(m, b=b):
                src = m.group(0)
                if src[:1].isupper() and b[:1].islower():
                    return b[:1].upper() + b[1:]
                return b
            text = rx.sub(rep, text)
        return text


@dataclass
class Entry:
    id: int
    t_start: float
    t_end: float
    speaker: str             # ME или метка собеседника («Собеседник 2», «Тимур»)
    parts: list[str]
    words: int = 0
    pids: list[int] = field(default_factory=list)


@dataclass
class Phrase:
    pid: int
    t_start: float
    t_end: float
    speaker: str             # ME или метка собеседника
    text: str
    emb: np.ndarray | None = None
    dur: float = 0.0


class Transcript:
    """Реплики созвона. Файл целиком перезаписывается после каждой фразы (атомарно),
    поэтому реплики можно склеивать и переименовывать, а при сбое ничего не теряется."""

    def __init__(self, path: Path | None, me_name: str = ME, replacements: Replacements | None = None):
        self.path = path
        self.me_name = me_name or ME
        self.repl = replacements or Replacements()
        self.label_fn: Callable[[str], str] = lambda key: key
        self.entries: list[Entry] = []
        self._next = 1
        self._lock = threading.RLock()
        self._dirty = False
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)

    def label(self, key: str) -> str:
        return self.me_name if key == ME else self.label_fn(key)

    def add(self, t_start: float, t_end: float, speaker: str, text: str, pid: int | None = None,
            save: bool = True) -> None:
        n_words = len(text.split())
        with self._lock:
            cand = None
            for e in reversed(self.entries):
                if e.t_start > t_start:
                    continue
                if self.label(e.speaker) == self.label(speaker):
                    cand = e
                    break
                if e.words > INTERJECTION_WORDS:
                    break  # между ними кто-то сказал что-то содержательное
            if cand is not None and t_start - cand.t_end <= MERGE_GAP:
                cand.parts.append(text)
                cand.t_end = max(cand.t_end, t_end)
                cand.words += n_words
                if pid is not None:
                    cand.pids.append(pid)
            else:
                e = Entry(self._next, t_start, t_end, speaker, [text], n_words, [] if pid is None else [pid])
                self._next += 1
                i = len(self.entries)
                while i > 0 and self.entries[i - 1].t_start > t_start:
                    i -= 1
                self.entries.insert(i, e)
            if save:
                self.save()

    def rebuild(self, phrases: list["Phrase"]) -> None:
        """Собрать реплики заново из фраз (после пересчёта подписей или переименования)."""
        with self._lock:
            self.entries = []
            for ph in sorted(phrases, key=lambda x: x.t_start):
                self.add(ph.t_start, ph.t_end, ph.speaker, ph.text, ph.pid, save=False)
            self.save()

    def text_of(self, e: Entry) -> str:
        return self.repl.apply(" ".join(p.strip() for p in e.parts if p.strip()))

    def rows(self) -> list[tuple[Entry, str, str]]:
        with self._lock:
            return [(e, self.label(e.speaker), self.text_of(e)) for e in self.entries]

    def render(self) -> str:
        return "\n".join(f"[{fmt_time(e.t_start)}] {lab}: {txt}" for e, lab, txt in self.rows())

    def set_speaker(self, entry_id: int, speaker: str) -> None:
        with self._lock:
            for e in self.entries:
                if e.id == entry_id:
                    e.speaker = speaker
            self.save()

    def save(self) -> None:
        if not self.path:
            return
        with self._lock:
            data = self.render()
            tmp = self.path.with_name(self.path.name + ".tmp")
            try:
                with open(tmp, "w", encoding="utf-8", newline="\r\n") as f:
                    f.write(data + ("\n" if data else ""))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
                self._dirty = False
            except OSError:
                self._dirty = True  # файл занят другой программой — запишем со следующей фразой


# ---------------------------------------------------------------- сессия записи

@dataclass
class Event:
    kind: str  # partial | changed | status | error | ready | fatal | stopped
    speaker: str = ""
    text: str = ""
    t: float = 0.0
    latency: float = 0.0
    extra: dict = field(default_factory=dict)


class Session:
    """Одна запись: источники звука -> нарезка -> распознавание -> стенограмма + события интерфейсу."""

    def __init__(self, model, vad_path: Path, sources: dict, transcript: Transcript,
                 on_event: Callable[[Event], None], embedder=None, profiles=None,
                 tune: Tuning | None = None, filter_phantoms: bool = True, post_relabel: bool = True):
        self.tune = tune or Tuning()
        self.on_event = on_event
        self.transcript = transcript
        self.sources = sources  # speaker -> источник с методами start(cb)/stop()
        self.filter_phantoms = filter_phantoms
        self.t0 = time.monotonic()
        self._recent: dict[str, deque] = {spk: deque(maxlen=30) for spk in sources}
        self._levels: dict[str, deque] = {spk: deque(maxlen=40) for spk in sources}
        self._echo_decisions: dict[tuple, str] = {}
        self._spans: dict[str, deque] = {spk: deque(maxlen=200) for spk in sources}
        self._them_rms: deque[float] = deque(maxlen=30)
        self._lock = threading.Lock()
        self.embedder = embedder
        self.profiles = profiles
        self.post_relabel = post_relabel
        self.phrases: list[Phrase] = []
        self.clusterer = None
        if embedder is not None and THEM in sources:
            from speakers import Clusterer
            self.clusterer = Clusterer(THEM, embedder.mode, profiles)
        transcript.label_fn = self.display
        self.worker = AsrWorker(model, self._on_text)
        self.segmenters = {
            spk: Segmenter(spk, SileroVad(vad_path), self.tune, self._submit) for spk in sources
        }
        self._queues: dict[str, queue.Queue] = {spk: queue.Queue() for spk in sources}
        self._running = False
        self._threads: list[threading.Thread] = []
        self._held: list[tuple[float, Segment, str, float]] = []
        self.dropped: list[str] = []  # что отфильтровано (для журнала)

    def now(self) -> float:
        return time.monotonic() - self.t0

    def start(self) -> None:
        self._running = True
        self.t0 = time.monotonic()
        self.worker.start()
        for spk, src in self.sources.items():
            th = threading.Thread(target=self._pump, args=(spk,), daemon=True, name=f"pump-{spk}")
            th.start()
            self._threads.append(th)
            q = self._queues[spk]
            src.start(lambda audio, wall, q=q: q.put((audio, wall)))

    def stop(self) -> None:
        for src in self.sources.values():
            try:
                src.stop()
            except Exception:  # noqa: BLE001
                pass
        self._running = False
        for th in self._threads:
            th.join(timeout=3)
        for sg in self.segmenters.values():
            sg.flush()
        self.worker.drain()
        with self._lock:
            self._release_held(force=True)
        self.worker.stop()
        if self.post_relabel and self.clusterer is not None:
            try:
                self.relabel_after_call()
            except Exception as e:  # noqa: BLE001
                self.on_event(Event("error", THEM, f"relabel: {e}"))
        self.transcript.save()

    def levels(self) -> dict[str, float]:
        return {spk: sg.level for spk, sg in self.segmenters.items()}

    # ---- внутреннее
    def _submit(self, seg: Segment) -> None:
        if seg.final and seg.audio.size:
            self._spans[seg.speaker].append((seg.t_start, seg.t_end))
        self.worker.submit(seg)

    def _spoke(self, spk: str, a: float, b: float) -> bool:
        """Говорил ли spk в промежутке [a, b] (по нарезке, ещё до распознавания)."""
        if spk not in self.segmenters:
            return False
        sg = self.segmenters[spk]
        if sg._in_speech and sg._seg_start < b:
            return True
        return any(s < b and e > a for s, e in list(self._spans[spk]))

    def _pump(self, spk: str) -> None:
        q = self._queues[spk]
        sg = self.segmenters[spk]
        while self._running or not q.empty():
            try:
                audio, wall = q.get(timeout=0.1)
            except queue.Empty:
                sg.tick()
                if self._held:
                    with self._lock:
                        self._release_held()
                continue
            sg.push(audio, wall - self.t0)
            sg.tick()
            if self._held:
                with self._lock:
                    self._release_held()

    def _label_for(self, seg: Segment) -> tuple[str, np.ndarray | None]:
        if seg.speaker == ME or self.clusterer is None:
            return seg.speaker, None
        dur = seg.audio.size / SR
        try:
            if dur >= 0.5:
                v = self.embedder(seg.audio)
                return self.clusterer.assign(v, dur), v
        except Exception as e:  # noqa: BLE001
            self.on_event(Event("error", seg.speaker, f"speaker: {e}"))
        if self.clusterer.last is not None:
            return self.clusterer.names[self.clusterer.last], None
        return THEM, None

    # ---- подписи собеседников
    def resolve(self, key: str) -> str:
        return self.clusterer.resolve(key) if self.clusterer else key

    def display(self, key: str) -> str:
        """Если собеседник один и безымянный — просто «Собеседник»."""
        key = self.resolve(key)
        if key.startswith(THEM + " "):
            labels = {self.resolve(p.speaker) for p in self.phrases if p.speaker != ME}
            if len(labels) <= 1:
                return THEM
        return key

    def partial_label(self, spk: str) -> str:
        if spk == ME:
            return self.transcript.me_name
        if self.clusterer is not None and self.clusterer.last is not None:
            return self.display(self.clusterer.names[self.clusterer.last])
        return THEM

    def relabel_after_call(self) -> None:
        """После «Стоп»: заново сгруппировать все фразы собеседников, зная голоса всех участников."""
        from speakers import recluster

        them = [p for p in self.phrases if p.speaker != ME and p.emb is not None]
        if len(them) < 3:
            return
        new = recluster([p.emb for p in them], [p.dur for p in them], [self.resolve(p.speaker) for p in them],
                        self.embedder.mode, self.profiles, THEM)
        changed = sum(1 for p, n in zip(them, new) if self.resolve(p.speaker) != n)
        for p, n in zip(them, new):
            p.speaker = n
        for p in self.phrases:  # короткие без отпечатка — как у ближайшей по времени фразы собеседника
            if p.speaker != ME and p.emb is None and them:
                p.speaker = min(them, key=lambda q: abs(q.t_start - p.t_start)).speaker
        self.transcript.rebuild(self.phrases)
        self.on_event(Event("relabeled", THEM, str(changed)))
        # пассивное запоминание: голоса уже названных людей уточняются после каждого звонка
        if self.profiles is not None:
            for name in {p.speaker for p in them}:
                if not name.startswith(THEM) and name in self.profiles.items:
                    vs = [p.emb for p in them if p.speaker == name and p.dur >= 1.5]
                    if vs:
                        self.profiles.update(name, _unit(np.mean(vs, axis=0)), n=len(vs))

    def voice_of(self, label: str) -> tuple[np.ndarray | None, int]:
        vs = [p.emb for p in self.phrases if p.speaker != ME and p.emb is not None and p.dur >= 1.0
              and self.display(p.speaker) == label]
        return (_unit(np.mean(vs, axis=0)), len(vs)) if vs else (None, 0)

    def rename(self, label: str, new: str) -> None:
        """Переименовать собеседника (все его фразы) и запомнить голос под этим именем."""
        v, n = self.voice_of(label)
        for p in self.phrases:
            if p.speaker != ME and self.display(p.speaker) == label:
                p.speaker = new
        if self.clusterer is not None:
            for i, nm in enumerate(self.clusterer.names):
                if self.display(nm) == label or nm == label:
                    self.clusterer.names[i] = new
        self.transcript.rebuild(self.phrases)
        if v is not None and self.profiles is not None:
            self.profiles.update(new, v, n=n)

    def reassign(self, entry_id: int, key: str) -> None:
        """Исправление: эту реплику сказал другой человек. Голос этого человека уточняется."""
        entry = next((e for e in self.transcript.entries if e.id == entry_id), None)
        if entry is None:
            return
        moved = [p for p in self.phrases if p.pid in entry.pids]
        for p in moved:
            p.speaker = key
        self.transcript.rebuild(self.phrases)
        vs = [p.emb for p in moved if p.emb is not None and p.dur >= 1.0]
        if vs and key != ME and not key.startswith(THEM) and self.profiles is not None:
            self.profiles.update(key, _unit(np.mean(vs, axis=0)), n=len(vs))

    def _on_text(self, seg: Segment, text: str, dt: float) -> None:
        if text.startswith("__error__"):
            self.on_event(Event("error", seg.speaker, text[10:]))
            return
        if not seg.final:
            if text:
                self.on_event(Event("partial", seg.speaker, text, seg.t_start))
            return
        rms = float(np.sqrt(np.mean(seg.audio * seg.audio))) if seg.audio.size else 0.0
        with self._lock:
            if text:
                self._recent[seg.speaker].append((seg.t_start, seg.t_end, text, seg.audio))
                self._levels[seg.speaker].append(rms)
                self._held.append((time.monotonic() + 5.0, seg, text, rms))
            else:
                self.on_event(Event("changed", seg.speaker, "", seg.t_start))
            self._release_held()

    def _busy(self, spk: str, seg: Segment) -> bool:
        """Другой канал ещё говорит в это же время или его фраза ещё распознаётся."""
        if spk not in self.segmenters:
            return False
        sg = self.segmenters[spk]
        return (sg._in_speech and sg._seg_start < seg.t_end) or self.worker.has_final(spk)

    def _release_held(self, force: bool = False) -> None:
        keep = []
        for item in sorted(self._held, key=lambda x: x[1].t_start):
            deadline, seg, text, rms = item
            other = THEM if seg.speaker == ME else ME
            if force or time.monotonic() >= deadline or not self._busy(other, seg):
                self._commit(seg, text, rms)
            else:
                keep.append(item)
        self._held = keep

    def _rel_level(self, spk: str, rms: float) -> float:
        lv = self._levels.get(spk)
        if not lv:
            return 1.0
        return rms / (float(np.median(lv)) + 1e-9)

    def _is_phantom(self, seg: Segment, text: str, rms: float) -> bool:
        """«Okay», «Mm», «I don't»: короткий обрывок латиницей (без русских букв), пока говорил другой,
        или заметно тише обычной речи собеседника. Русскую речь и числа не трогаем никогда."""
        if not self.filter_phantoms or not text or has_cyrillic(text):
            return False
        if len(text.split()) > PHANTOM_MAX_WORDS or not any("a" <= ch <= "z" for ch in text.lower()):
            return False
        other = THEM if seg.speaker == ME else ME
        if self._spoke(other, seg.t_start - 1.0, seg.t_end + 0.5):
            return True
        return seg.speaker == THEM and len(self._them_rms) >= 3 and rms < 0.35 * float(np.median(self._them_rms))

    def _commit(self, seg: Segment, text: str, rms: float) -> None:
        latency = self.now() - seg.t_end
        orig = text
        text = self._strip_echo(seg, text, rms)
        if text and self._is_phantom(seg, text, rms):
            text = ""
        if text != orig:
            self.dropped.append(f"[{fmt_time(seg.t_start)}] {seg.speaker}: {orig}  ->  {text or '(убрано)'}")
        if text:
            if seg.speaker == THEM and has_cyrillic(text):
                self._them_rms.append(rms)
            label, v = self._label_for(seg) if seg.speaker == THEM else (ME, None)
            ph = Phrase(len(self.phrases) + 1, seg.t_start, seg.t_end, label, text, v, seg.audio.size / SR)
            self.phrases.append(ph)
            self.transcript.add(seg.t_start, seg.t_end, label, text, ph.pid)
        self.on_event(Event("changed", seg.speaker, text, seg.t_start, latency))

    def _win_level(self, spk: str, audio: np.ndarray, frac_a: float, frac_b: float) -> float:
        """Громкость куска фразы (доли от начала до конца) относительно обычной громкости этого канала."""
        n = audio.size
        if n == 0:
            return 0.0
        i, j = int(n * max(0.0, frac_a)), int(n * min(1.0, frac_b))
        if j - i < SR // 10:
            c = (i + j) // 2
            i, j = max(0, c - SR // 20), min(n, c + SR // 20)
        x = audio[i:j]
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        return self._rel_level(spk, rms)

    def _strip_echo(self, seg: Segment, text: str, rms: float) -> str:
        """Эхо: одни и те же слова в обоих каналах. Эхо — та копия, что тише относительно своего канала
        (сравниваем громкость именно в месте совпадения). Совпавшие слова убираем только у эха."""
        other = THEM if seg.speaker == ME else ME
        words = text.split()
        norm = [_norm(w) for w in words]
        drop = [False] * len(words)
        for o_start, o_end, other_text, o_audio in list(self._recent.get(other, ())):
            if o_end < seg.t_start - 3 or o_start > seg.t_end + 1:
                continue
            o_words = other_text.split()
            o = [_norm(w) for w in o_words]
            sm = difflib.SequenceMatcher(None, norm, o, autojunk=False)
            blocks = [b for b in sm.get_matching_blocks() if b.size >= 2]
            matched = sum(b.size for b in blocks)
            if not blocks or matched < min(3, len(o)) and matched < len(o):
                continue
            n_me, n_o = max(1, len(words)), max(1, len(o_words))
            for blk in blocks:
                key = (round(o_start, 2), blk.b, round(seg.t_start, 2), blk.a) if seg.speaker == ME else \
                      (round(seg.t_start, 2), blk.a, round(o_start, 2), blk.b)
                echo_side = self._echo_decisions.get(key)
                if echo_side is None:
                    d_me, d_o = seg.audio.size / SR, o_audio.size / SR
                    w0 = min(seg.t_start + d_me * blk.a / n_me, o_start + d_o * blk.b / n_o) - 0.3
                    w1 = max(seg.t_start + d_me * (blk.a + blk.size) / n_me, o_start + d_o * (blk.b + blk.size) / n_o) + 0.3
                    lag = _lag(seg.audio, seg.t_start, o_audio, o_start, w0, w1)
                    if lag is not None and abs(lag) >= 0.03:
                        echo_side = other if lag > 0 else seg.speaker  # эхо звучит позже оригинала
                    else:
                        mine = self._win_level(seg.speaker, seg.audio, blk.a / n_me, (blk.a + blk.size) / n_me)
                        theirs = self._win_level(other, o_audio, blk.b / n_o, (blk.b + blk.size) / n_o)
                        echo_side = seg.speaker if mine < theirs else other
                    self._echo_decisions[key] = echo_side  # второй канал примет то же решение
                if echo_side == seg.speaker:
                    for k in range(blk.a, blk.a + blk.size):
                        drop[k] = True
            # одиночные слова между совпавшими кусками эха — тоже эхо (ошибки распознавания)
            idx = [k for k in range(len(words)) if drop[k]]
            if idx:
                lo, hi = idx[0], idx[-1] + 1
                if sum(drop[lo:hi]) >= 0.6 * (hi - lo):
                    for k in range(lo, hi):
                        drop[k] = True
        if not any(drop):
            return text
        kept = [w for w, d in zip(words, drop) if not d]
        if len([w for w in kept if _norm(w)]) < 2:
            return ""
        return " ".join(kept)


# ---------------------------------------------------------------- захват звука Windows (WASAPI)

class WasapiSource:
    """Микрофон или loopback-захват устройства вывода через PyAudioWPatch."""

    def __init__(self, pa, device_info: dict):
        self.pa = pa
        self.dev = device_info
        self._stream = None
        self._rs = None

    def start(self, cb: Callable[[np.ndarray, float], None]) -> None:
        import pyaudiowpatch as pyaudio
        import soxr

        rate = int(self.dev["defaultSampleRate"])
        ch = max(1, int(self.dev["maxInputChannels"]))
        self._rs = soxr.ResampleStream(rate, SR, 1, dtype="float32", quality="HQ")

        def callback(in_data, frame_count, time_info, status):
            wall = time.monotonic()
            x = np.frombuffer(in_data, dtype=np.float32)
            if ch > 1:
                x = x.reshape(-1, ch).mean(axis=1)
            y = self._rs.resample_chunk(x)
            cb(np.ascontiguousarray(y, dtype=np.float32), wall)
            return (None, pyaudio.paContinue)

        self._stream = self.pa.open(
            format=pyaudio.paFloat32, channels=ch, rate=rate, input=True,
            input_device_index=self.dev["index"], frames_per_buffer=int(rate * 0.03),
            stream_callback=callback,
        )
        self._stream.start_stream()

    def stop(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop_stream()
            finally:
                self._stream.close()
                self._stream = None


def list_devices(pa) -> tuple[list[dict], list[dict]]:
    """(микрофоны, устройства вывода для loopback) — только WASAPI."""
    import pyaudiowpatch as pyaudio

    wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    mics, loops = [], []
    for i in range(pa.get_device_count()):
        d = pa.get_device_info_by_index(i)
        if d.get("hostApi") != wasapi["index"]:
            continue
        if d.get("isLoopbackDevice"):
            loops.append(d)
        elif d.get("maxInputChannels", 0) > 0:
            mics.append(d)
    return mics, loops


def default_devices(pa) -> tuple[dict, dict]:
    mic = pa.get_default_wasapi_device(d_in=True)
    loop = pa.get_default_wasapi_loopback()
    return mic, loop
