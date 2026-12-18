"""Вызывается из install.bat: скачивает модели и создаёт ярлык на рабочем столе."""

import base64
import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")  # обычная загрузка по HTTPS
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402


def make_shortcut() -> None:
    pyw = ROOT / "runtime" / "venv" / "Scripts" / "pythonw.exe"
    script = ROOT / "app" / "transcriber.py"
    ps = f"""
$ws = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Desktop'), '{ROOT}')) {{
  $lnk = $ws.CreateShortcut((Join-Path $dir 'Транскрибатор.lnk'))
  $lnk.TargetPath = '{pyw}'
  $lnk.Arguments = '"{script}"'
  $lnk.WorkingDirectory = '{ROOT}'
  $lnk.IconLocation = '%SystemRoot%\\System32\\SndVol.exe,0'
  $lnk.Description = 'Транскрибатор созвонов'
  $lnk.Save()
}}
"""
    enc = base64.b64encode(ps.encode("utf-16-le")).decode()
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc], check=True)


def main() -> None:
    models = ROOT / "models"
    print("  Downloading models to", models)
    engine.download_models(models)
    print("  Checking that models load...")
    engine.load_models(models)
    print("  Models OK")
    if sys.platform == "win32":
        make_shortcut()
        print("  Shortcut created on the desktop")


if __name__ == "__main__":
    main()
