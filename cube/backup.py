"""Consistent offline-readable SQLite snapshot."""

import argparse
import os
import sqlite3
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    source = Path(os.environ.get("DATA_DIR", "/app/data")) / "cube.sqlite3"
    destination = args.destination.resolve()
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as original:
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        try:
            with sqlite3.connect(destination) as backup:
                original.backup(backup)
                if backup.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("Резервная копия не прошла проверку")
        except BaseException:
            destination.unlink()
            raise


if __name__ == "__main__":
    main()
