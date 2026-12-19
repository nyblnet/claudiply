"""Allow running via `python -m claudiply`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
