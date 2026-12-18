"""Различение собеседников по голосу (локально, ONNX).

Каждая фраза собеседника превращается в «отпечаток голоса» — вектор чисел, из которого
голос восстановить нельзя. Во время звонка похожие отпечатки собираются в людей «на лету».
После «Стоп» все фразы звонка группируются заново, уже зная голоса всех участников,
и подписи в файле уточняются. Запомненные голоса (имена) хранятся в voices.json.

Режимы (замер на 11 дикторах, 2–8 собеседников, звук как в звонке; доля верно подписанных фраз):
  fast      TitaNet small                 во время звонка 89%, после «Стоп» 93%
  balanced  TitaNet small + CAM++         во время звонка 91%, после «Стоп» 96%
  accurate  TitaNet large + CAM++         во время звонка 91%, после «Стоп» 97%
                                          (худший из 320 тестовых звонков 82%)
  с запомненными голосами                                            99%
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import numpy as np

BASE_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
ALL_MODELS = ["nemo_en_titanet_small", "wespeaker_en_voxceleb_CAM++", "nemo_en_titanet_large"]

MODES = {
    "fast": {"models": ["nemo_en_titanet_small"], "th": 0.55, "merge": 0.55, "smooth": 0.05,
             "post_th": 0.55, "post_minlong": 1.5},
    "balanced": {"models": ["nemo_en_titanet_small", "wespeaker_en_voxceleb_CAM++"], "th": 0.55, "merge": 0.55,
                 "smooth": None, "post_th": 0.55, "post_minlong": 2.5},
    "accurate": {"models": ["nemo_en_titanet_large", "wespeaker_en_voxceleb_CAM++"], "th": 0.55, "merge": 0.55,
                 "smooth": None, "post_th": 0.55, "post_minlong": 2.5},
}
MODE_TITLES = {
    "fast": "Быстро — TitaNet small",
    "balanced": "Баланс — TitaNet small + CAM++",
    "accurate": "Точно — TitaNet large + CAM++ (рекомендую)",
}

NEW_SPEAKER_MIN_SEC = 2.0   # новый собеседник появляется только по фразе не короче этого
PHRASE_PROFILE_SIM = 0.62   # одна фраза похожа на запомненный голос
CLUSTER_PROFILE_SIM = 0.75  # несколько фраз человека похожи на запомненный голос (надёжно)
MAX_SPEAKERS = 12
SPLIT_SIM = 0.62           # после звонка: половинки группы так непохожи — это два разных человека
SPLIT_MIN = 4


def model_files(models_dir: Path, mode: str) -> list[Path]:
    return [models_dir / "speaker" / f"{m}.onnx" for m in MODES[mode]["models"]]


def available_modes(models_dir: Path) -> list[str]:
    return [m for m in MODES if all(p.exists() for p in model_files(models_dir, m))]


def _unit(v: np.ndarray) -> np.ndarray:
    return v / (np.linalg.norm(v) + 1e-9)


class Embedder:
    """Отпечаток голоса: склейка отпечатков от одной или двух моделей."""

    def __init__(self, models_dir: Path, mode: str):
        import sherpa_onnx

        self.mode = mode
        self.key = "+".join(MODES[mode]["models"])
        self._ex = []
        for p in model_files(models_dir, mode):
            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(p), num_threads=1)
            self._ex.append(sherpa_onnx.SpeakerEmbeddingExtractor(cfg))
        self._lock = threading.Lock()

    def __call__(self, audio: np.ndarray) -> np.ndarray:
        parts = []
        with self._lock:
            for ex in self._ex:
                st = ex.create_stream()
                st.accept_waveform(16000, audio)
                st.input_finished()
                parts.append(_unit(np.asarray(ex.compute(st), dtype=np.float32)))
        return _unit(np.concatenate(parts))


class Profiles:
    """Запомненные голоса. Для каждого набора моделей свой отпечаток."""

    def __init__(self, path: Path, key: str):
        self.path = path
        self.key = key
        self.data: dict = {"version": 2, "sets": {}}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("version") == 2:
                self.data = raw
            elif isinstance(raw, dict):  # формат версии 0.2: {имя: вектор TitaNet small}
                self.data["sets"]["nemo_en_titanet_small"] = {n: {"v": v, "n": 3} for n, v in raw.items()}
        except (OSError, ValueError):
            pass
        self._lock = threading.Lock()

    @property
    def items(self) -> dict:
        return self.data["sets"].setdefault(self.key, {})

    def names(self) -> list[str]:
        out = set()
        for s in self.data["sets"].values():
            out.update(s)
        return sorted(out)

    def match(self, v: np.ndarray, exclude: set[str], threshold: float) -> str | None:
        best, name = threshold, None
        for n, p in self.items.items():
            if n in exclude:
                continue
            s = float(np.dot(v, np.asarray(p["v"], dtype=np.float32)))
            if s > best:
                best, name = s, n
        return name

    def update(self, name: str, v: np.ndarray, n: int = 1) -> None:
        """Пополнить голос человека (среднее с весами по числу фраз, не больше 50)."""
        with self._lock:
            old = self.items.get(name)
            if old is not None:
                k = min(int(old.get("n", 1)), 50)
                v = _unit(np.asarray(old["v"], dtype=np.float32) * k + v * n)
                n = k + n
            self.items[name] = {"v": [round(float(x), 5) for x in v], "n": int(n)}
            self._save()

    def delete(self, name: str) -> None:
        with self._lock:
            for s in self.data["sets"].values():
                s.pop(name, None)
            self._save()

    def _save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass


class Clusterer:
    """Группировка фраз собеседников по голосу во время звонка."""

    def __init__(self, base_label: str, mode: str = "accurate", profiles: Profiles | None = None):
        self.base = base_label
        self.p = MODES[mode]
        self.profiles = profiles
        self.sums: list[np.ndarray] = []
        self.counts: list[int] = []
        self.names: list[str] = []
        self.last: int | None = None
        self.aliases: dict[str, str] = {}
        self._auto_n = 0
        self._lock = threading.Lock()

    def _centroid(self, i: int) -> np.ndarray:
        return _unit(self.sums[i])

    def _new_name(self) -> str:
        self._auto_n += 1
        return f"{self.base} {self._auto_n}"

    def assign(self, v: np.ndarray, dur: float) -> str:
        with self._lock:
            sims = [float(np.dot(v, self._centroid(i))) for i in range(len(self.sums))]
            best = int(np.argmax(sims)) if sims else -1
            if best < 0 or (sims[best] < self.p["th"] and dur >= NEW_SPEAKER_MIN_SEC
                            and len(self.sums) < MAX_SPEAKERS):
                self.sums.append(v.copy())
                self.counts.append(1)
                name = self.profiles.match(v, set(self.names), PHRASE_PROFILE_SIM) if self.profiles else None
                self.names.append(name or self._new_name())
                self.last = len(self.sums) - 1
                return self.names[-1]
            if best < 0:
                return self.base
            sm = self.p.get("smooth")
            if sm is not None and dur < 1.5 and self.last is not None and sims[self.last] >= sims[best] - sm:
                best = self.last  # короткая реплика без явного отличия — тот же человек, что говорил
            if dur >= 1.0:
                self.sums[best] = self.sums[best] + v
                self.counts[best] += 1
                self._maybe_name(best)
            self.last = best
            self._merge()
            return self.names[self.last]

    def _maybe_name(self, i: int) -> None:
        """Когда у безымянного собеседника набралось 3+ фраз — проверить запомненные голоса."""
        if not self.profiles or not self.names[i].startswith(self.base + " ") or self.counts[i] < 3:
            return
        name = self.profiles.match(self._centroid(i), set(self.names), CLUSTER_PROFILE_SIM)
        if name:
            self.aliases[self.names[i]] = name
            self.names[i] = name

    def _merge(self) -> None:
        n = len(self.sums)
        for i in range(n):
            for j in range(i + 1, n):
                if self.counts[i] >= 2 and self.counts[j] >= 2 and \
                        float(np.dot(self._centroid(i), self._centroid(j))) > self.p["merge"]:
                    self.sums[i] = self.sums[i] + self.sums[j]
                    self.counts[i] += self.counts[j]
                    self.aliases[self.names[j]] = self.names[i]
                    del self.sums[j], self.counts[j], self.names[j]
                    if self.last is not None and self.last >= j:
                        self.last = i if self.last == j else self.last - 1
                    return

    def resolve(self, label: str) -> str:
        seen = set()
        while label in self.aliases and label not in seen:
            seen.add(label)
            label = self.aliases[label]
        return label


def recluster(embs: list[np.ndarray], durs: list[float], live: list[str], mode: str,
              profiles: Profiles | None, base: str) -> list[str]:
    """Пересчёт после «Стоп»: группировка всех фраз звонка сразу (иерархическая, по косинусу)."""
    from scipy.cluster.hierarchy import fcluster, linkage

    p = MODES[mode]
    X = np.asarray(embs, dtype=np.float32)
    d = np.asarray(durs)
    longi = np.where(d >= p["post_minlong"])[0]
    if len(longi) < 2:
        longi = np.where(d >= 1.0)[0]
    if len(longi) < 2:
        return live
    cl = fcluster(linkage(X[longi], "average", metric="cosine"), t=p["post_th"], criterion="distance")
    groups = [list(longi[cl == c]) for c in sorted(set(cl))]
    # проверка «не слились ли два похожих голоса в одного»: пробуем разделить каждую группу надвое
    changed = True
    while changed:
        changed = False
        for gi, g in enumerate(groups):
            if len(g) < 2 * SPLIT_MIN:
                continue
            sub = fcluster(linkage(X[g], "ward"), t=2, criterion="maxclust")
            a = [g[i] for i in range(len(g)) if sub[i] == 1]
            b = [g[i] for i in range(len(g)) if sub[i] == 2]
            if len(a) < SPLIT_MIN or len(b) < SPLIT_MIN:
                continue
            if float(np.dot(_unit(X[a].mean(0)), _unit(X[b].mean(0)))) < SPLIT_SIM:
                groups[gi:gi + 1] = [a, b]
                changed = True
                break
    keys = list(range(len(groups)))
    C = np.array([_unit(X[g].mean(0)) for g in groups])
    assign = (X @ C.T).argmax(1)
    # имена: запомненный голос -> имя из звонка большинством -> новое «Собеседник N»
    names: dict[int, str] = {}
    used: set[str] = set()
    order = sorted(range(len(keys)), key=lambda i: -int((assign == i).sum()))
    for i in order:
        if profiles:
            n = profiles.match(C[i], used, CLUSTER_PROFILE_SIM)
            if n:
                names[i] = n
                used.add(n)
    for i in order:
        if i in names:
            continue
        votes: dict[str, int] = {}
        for k in np.where(assign == i)[0]:
            votes[live[k]] = votes.get(live[k], 0) + 1
        for lab, _ in sorted(votes.items(), key=lambda x: -x[1]):
            if lab not in used:
                names[i] = lab
                used.add(lab)
                break
    n = 1
    for i in order:
        if i not in names:
            while f"{base} {n}" in used:
                n += 1
            names[i] = f"{base} {n}"
            used.add(names[i])
    return [names[int(a)] for a in assign]
