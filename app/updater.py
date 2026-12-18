"""Автообновление с GitHub (публичный репозиторий, без токенов).

Новая версия = в репозитории изменился файл app/version.txt. Программа при запуске
(и раз в 6 часов) сравнивает его со своей версией, скачивает архив ветки main,
заменяет файлы программы (настройки, словарь, голоса, модели и записи не трогает),
при необходимости доустанавливает библиотеки и перезапускается.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

REPO = "MrDmitry911/transcriber"
BRANCH = "main"
API_VERSION_URL = f"https://api.github.com/repos/{REPO}/contents/app/version.txt?ref={BRANCH}"
API_COMMIT_URL = f"https://api.github.com/repos/{REPO}/commits/{BRANCH}"
VERSION_URL = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/app/version.txt"  # запасной, с кэшем до 5 минут
ZIP_URL = f"https://github.com/{REPO}/archive/refs/heads/{BRANCH}.zip"
UPDATABLE = ("app", "requirements.txt", "install.bat", "start.bat", "Instruktsiya.txt")
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def local_version(root: Path) -> str:
    try:
        return (root / "app" / "version.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return "0"


def _ver(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.strip().lstrip("v").split(".") if x.isdigit())


def _get(url: str, timeout: int = 20, accept: str | None = None) -> bytes:
    headers = {"User-Agent": "Transcriber-updater", "Cache-Control": "no-cache"}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def check(root: Path) -> str | None:
    """Номер новой версии или None."""
    try:  # API GitHub отдаёт свежий файл сразу после выкладки
        remote = _get(API_VERSION_URL, accept="application/vnd.github.raw").decode("utf-8").strip()
    except Exception:  # noqa: BLE001
        remote = _get(VERSION_URL).decode("utf-8").strip()
    return remote if _ver(remote) > _ver(local_version(root)) else None


def apply(root: Path, log=print) -> None:
    try:  # архив конкретного последнего коммита — без риска получить устаревший кэш
        import json
        sha = json.loads(_get(API_COMMIT_URL, accept="application/vnd.github+json"))["sha"]
        data = _get(f"https://github.com/{REPO}/archive/{sha}.zip", timeout=120)
    except Exception:  # noqa: BLE001
        data = _get(ZIP_URL, timeout=120)
    tmp = root / "runtime" / "update_tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        z.extractall(tmp)
    src = next(p for p in tmp.iterdir() if p.is_dir())
    old_req = (root / "requirements.txt").read_text(encoding="utf-8") if (root / "requirements.txt").exists() else ""
    for name in UPDATABLE:
        s, d = src / name, root / name
        if s.is_dir():
            shutil.copytree(s, d, dirs_exist_ok=True)
        elif s.exists():
            shutil.copy2(s, d)
    shutil.rmtree(tmp, ignore_errors=True)
    py = root / "runtime" / "venv" / "Scripts" / "python.exe"
    uv = root / "runtime" / "uv.exe"
    new_req = (root / "requirements.txt").read_text(encoding="utf-8")
    if new_req != old_req and uv.exists():
        log("updater: installing libraries")
        subprocess.run([str(uv), "pip", "install", "--python", str(py), "-r", str(root / "requirements.txt")],
                       cwd=root, check=True, creationflags=NO_WINDOW,
                       env={**__import__("os").environ, "UV_PYTHON_INSTALL_DIR": str(root / "runtime" / "python"),
                            "UV_CACHE_DIR": str(root / "runtime" / "cache"), "UV_LINK_MODE": "copy"})
    if py.exists():
        log("updater: checking models")
        subprocess.run([str(py), str(root / "app" / "setup_app.py")], cwd=root, check=True,
                       creationflags=NO_WINDOW)


def restart(root: Path) -> None:
    pyw = Path(sys.executable)
    if pyw.name.lower() == "python.exe" and (pyw.parent / "pythonw.exe").exists():
        pyw = pyw.parent / "pythonw.exe"
    flags = 0x00000008 | 0x00000200 if sys.platform == "win32" else 0  # DETACHED | NEW_PROCESS_GROUP
    subprocess.Popen([str(pyw), str(root / "app" / "transcriber.py")], cwd=root, creationflags=flags,
                     close_fds=True)
