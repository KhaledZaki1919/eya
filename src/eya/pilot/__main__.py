import shutil
import sys
from pathlib import Path


def adopt(home: Path) -> None:
    """The first start after the name change: take over the settings, the
    unfinished requests and the speech models. The old folder stays."""
    old, new = home / ".freefall", home / ".eya"
    if (new / "pilot.json").exists() or not (old / "pilot.json").is_file():
        return
    new.mkdir(exist_ok=True)
    for name in ("voice-tasks.sqlite", "models", "pilot.json"):
        try:
            if (old / name).is_dir():
                shutil.copytree(old / name, new / name, dirs_exist_ok=True)
            elif (old / name).is_file():
                shutil.copy2(old / name, new / name)
        except OSError as exc:
            print(f"{name} was not copied: {exc}", file=sys.stderr)


def main() -> int:
    if sys.platform != "win32":
        print("Eya Voice runs on Windows only.", file=sys.stderr)
        return 2
    adopt(Path.home())
    try:
        from .ui import run
    except ImportError as exc:
        print(f'{exc}\nInstall it with: pip install -e ".[pilot]"', file=sys.stderr)
        return 2
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
