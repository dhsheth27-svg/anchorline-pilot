"""Command line: `python -m anchorline check` runs the startup safety check and creates the database."""
from __future__ import annotations

import json
import sys
from dataclasses import asdict

from .broker import NotPaperError, startup_check, trading_client
from .config import Settings
from .db import init_db, make_engine


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "check"
    s = Settings.from_env()
    if cmd == "check":
        init_db(make_engine(s.database_url))
        print(f"database ready: {s.database_url.split('@')[-1]}")
        print(f"DRY_RUN={s.dry_run}")
        try:
            rep = startup_check(trading_client(s))
        except NotPaperError as e:
            print(f"REFUSING TO RUN: {e}")
            return 2
        print(json.dumps(asdict(rep), indent=2, default=str))
        return 0
    print(f"unknown command {cmd!r}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
