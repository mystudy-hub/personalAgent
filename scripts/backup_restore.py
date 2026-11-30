"""Consistent SQLite online backup and verified restore utility for Personal Agent (M5)."""

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
import sys


def verify_sqlite(path: Path) -> int:
    if not path.is_file():
        raise FileNotFoundError(f"Database file not found: {path}")
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise RuntimeError(f"SQLite integrity check failed: {check}")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        return int(version)


def backup_database(source: Path, destination: Path) -> dict:
    if not source.is_file():
        raise FileNotFoundError(f"Source database not found: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_suffix(destination.suffix + ".tmp")
    tmp.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(str(source), timeout=5)) as src, \
             closing(sqlite3.connect(str(tmp), timeout=5)) as dst:
            src.backup(dst)
        version = verify_sqlite(tmp)
        tmp.replace(destination)
        return {"action": "backup", "source": str(source), "destination": str(destination),
                "schema_version": version, "bytes": destination.stat().st_size}
    finally:
        tmp.unlink(missing_ok=True)


def restore_database(backup_file: Path, target: Path, *, force: bool = False) -> dict:
    version = verify_sqlite(backup_file)
    if target.exists() and not force:
        raise FileExistsError(f"Target database already exists (pass --force to overwrite): {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".restore")
    tmp.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(str(backup_file), timeout=5)) as src, \
             closing(sqlite3.connect(str(tmp), timeout=5)) as dst:
            src.backup(dst)
        verify_sqlite(tmp)
        tmp.replace(target)
        return {"action": "restore", "backup": str(backup_file), "target": str(target),
                "schema_version": version, "bytes": target.stat().st_size}
    finally:
        tmp.unlink(missing_ok=True)


def main(argv=None):
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_bak = sub.add_parser("backup", help="Create a consistent online backup")
    p_bak.add_argument("source", type=Path)
    p_bak.add_argument("destination", type=Path)
    p_res = sub.add_parser("restore", help="Restore a verified backup to target path")
    p_res.add_argument("backup_file", type=Path)
    p_res.add_argument("target", type=Path)
    p_res.add_argument("--force", action="store_true")
    p_ver = sub.add_parser("verify", help="Verify SQLite integrity and schema version")
    p_ver.add_argument("database", type=Path)
    args = parser.parse_args(argv)

    if args.cmd == "backup":
        print(json.dumps(backup_database(args.source, args.destination), ensure_ascii=False))
    elif args.cmd == "restore":
        print(json.dumps(restore_database(args.backup_file, args.target, force=args.force), ensure_ascii=False))
    elif args.cmd == "verify":
        print(json.dumps({"database": str(args.database), "integrity": "ok",
                          "schema_version": verify_sqlite(args.database)}, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
