#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SW Workbench local CAD asset library CLI.

Migration is opt-in and requires an explicit source root. Existing PartLib files
and indexes are read-only; a SQLite backup is made before modifying an existing DB.
"""
from __future__ import print_function

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime

from swwb_core import AssetLibrary, WorkbenchStore


def _backup_database(db_path):
    if not os.path.isfile(db_path):
        return None
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = db_path + ".pre-asset-migration-" + stamp + ".bak"
    source = sqlite3.connect(db_path)
    target = sqlite3.connect(backup_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    return backup_path


def _json_print(payload):
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def main(argv=None):
    parser = argparse.ArgumentParser(description="SW Workbench local CAD asset library")
    parser.add_argument("--db", required=True, help="Workbench SQLite database path")
    sub = parser.add_subparsers(dest="command")

    migrate = sub.add_parser("migrate-legacy", help="Import legacy partlib/index.json as quarantined candidates")
    migrate.add_argument("--index", required=True, help="Legacy JSON index path")
    migrate.add_argument("--source-root", required=True,
                          help="Explicit local root for relative paths in the legacy index")
    migrate.add_argument("--no-backup", action="store_true",
                          help="Do not back up an existing SQLite database (not recommended)")

    search = sub.add_parser("search", help="Search current logical assets")
    search.add_argument("--q", default="")
    search.add_argument("--format", action="append", dest="formats")
    search.add_argument("--include-unverified", action="store_true")
    search.add_argument("--limit", type=int, default=50)

    sub.add_parser("duplicates", help="Report exact physical-file hash duplicates; never auto-merge")

    args = parser.parse_args(argv)
    if not args.command:
        parser.error("a command is required")

    db_path = os.path.abspath(args.db)
    parent = os.path.dirname(db_path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent)

    backup_path = None
    if args.command == "migrate-legacy" and not args.no_backup:
        backup_path = _backup_database(db_path)

    store = None
    try:
        store = WorkbenchStore(db_path)
        if args.command == "migrate-legacy":
            library = AssetLibrary(store, allowed_roots=[args.source_root])
            result = library.import_legacy_index(args.index, args.source_root)
            result["database"] = db_path
            result["backup"] = backup_path
            result["status"] = "completed_with_warnings" if result["skipped"] else "completed"
            _json_print(result)
            return 0
        library = AssetLibrary(store)
        if args.command == "search":
            _json_print({
                "query": args.q,
                "assets": library.search_assets(
                    args.q, formats=args.formats,
                    include_unverified=args.include_unverified,
                    limit=args.limit,
                ),
            })
            return 0
        if args.command == "duplicates":
            _json_print({"duplicates": library.find_exact_duplicates()})
            return 0
        parser.error("unsupported command")
    except Exception as exc:
        _json_print({
            "status": "failed",
            "error_type": type(exc).__name__,
            "message": str(exc),
        })
        return 1
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    sys.exit(main())
