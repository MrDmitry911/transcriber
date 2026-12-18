"""Вызывается из install.bat и при автообновлении: докачивает модели и создаёт ярлыки."""

import os
import sys
from pathlib import Path

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")  # обычная загрузка по HTTPS
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402

APP_ID = "Transcriber.App"  # тот же идентификатор ставит себе окно программы — одна иконка на панели задач
NAME = "Транскрибатор"


def _write_link(path: Path, target: Path, args: str, workdir: Path, icon: Path) -> None:
    """Ярлык с AppUserModelID: Windows понимает, что ярлык и окно — одна программа."""
    import pythoncom
    from win32com.propsys import propsys, pscon
    from win32com.shell import shell

    link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER,
                                      shell.IID_IShellLink)
    link.SetPath(str(target))
    link.SetArguments(args)
    link.SetWorkingDirectory(str(workdir))
    link.SetIconLocation(str(icon), 0)
    link.SetDescription("Транскрибатор созвонов")
    store = link.QueryInterface(propsys.IID_IPropertyStore)
    store.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType(APP_ID))
    store.Commit()
    path.parent.mkdir(parents=True, exist_ok=True)
    link.QueryInterface(pythoncom.IID_IPersistFile).Save(str(path), 0)


def make_shortcuts() -> None:
    pyw = ROOT / "runtime" / "venv" / "Scripts" / "pythonw.exe"
    args = f'"{ROOT / "app" / "transcriber.py"}"'
    icon = ROOT / "app" / "icon.ico"
    appdata = Path(os.environ.get("APPDATA", ""))
    from win32com.shell import shell, shellcon

    desktop = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_DESKTOPDIRECTORY, None, 0))
    places = [desktop / f"{NAME}.lnk", ROOT / f"{NAME}.lnk",
              appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{NAME}.lnk"]
    # уже закреплённый на панели задач ярлык тоже обновляем, иначе останутся две иконки
    pinned = appdata / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned" / "TaskBar"
    if pinned.exists():
        for p in pinned.glob("*.lnk"):
            if NAME in p.stem or "transcriber" in p.stem.lower():
                places.append(p)
    for p in places:
        try:
            _write_link(p, pyw, args, ROOT, icon)
        except Exception as e:  # noqa: BLE001
            print("  shortcut failed:", p, e)
    try:  # сбросить кэш иконок Проводника, чтобы новая иконка показалась сразу
        import ctypes
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)  # SHCNE_ASSOCCHANGED
    except Exception:  # noqa: BLE001
        pass


def main() -> None:
    models = ROOT / "models"
    print("  Downloading models to", models)
    engine.download_models(models)
    print("  Checking that models load...")
    engine.load_models(models)
    print("  Models OK")
    if sys.platform == "win32":
        try:
            make_shortcuts()
        except Exception as e:  # noqa: BLE001
            print("  shortcuts failed:", e)
        print("  Shortcuts: desktop, Start menu, taskbar pin (if any)")


if __name__ == "__main__":
    main()
