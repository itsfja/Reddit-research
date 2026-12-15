"""Allow running via `python -m reddit_research`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
