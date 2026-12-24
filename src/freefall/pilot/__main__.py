import sys


def main() -> int:
    if sys.platform != "win32":
        print("Freefall Voice runs on Windows only.", file=sys.stderr)
        return 2
    try:
        from .ui import run
    except ImportError as exc:
        print(f'{exc}\nInstall it with: pip install -e ".[pilot]"', file=sys.stderr)
        return 2
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
