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


def default_database_path():
    """Per-user state location; never place the index inside the source model library."""
    override = os.environ.get("DSH_SW_WORKBENCH_HOME")
    if override:
        base = os.path.abspath(os.path.expanduser(override))
    else:
        base = (os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
                or os.path.join(os.path.expanduser("~"), ".sw-workbench"))
        base = os.path.abspath(os.path.expanduser(base))
    return os.path.join(base, "SWWorkbench", "state", "workbench.sqlite3")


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
    parser.add_argument("--db", default=default_database_path(),
                        help="Workbench SQLite database path (default: per-user application data)")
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
    sub.add_parser("db-info", help="Show the resolved per-user SQLite database path")
    sub.add_parser("setup-status", help="Show whether first-run model library setup is required")

    root_add = sub.add_parser("root-add", help="Register a user-selected local model library root")
    root_add.add_argument("--path", required=True)
    root_add.add_argument("--label")
    root_add.add_argument("--scan-mode", choices=["FULL", "INCREMENTAL"], default="INCREMENTAL")

    root_list = sub.add_parser("root-list", help="List registered model library roots")
    root_list.add_argument("--include-disabled", action="store_true")

    root_disable = sub.add_parser("root-disable", help="Disable a root without deleting indexed assets")
    root_disable.add_argument("--root-id", required=True)

    root_enable = sub.add_parser("root-enable", help="Re-enable a previously registered root")
    root_enable.add_argument("--root-id", required=True)

    root_move = sub.add_parser("root-move", help="Update a root path after the user moves the library folder")
    root_move.add_argument("--root-id", required=True)
    root_move.add_argument("--path", required=True)

    preview = sub.add_parser("scan-preview", help="Preview a registered root without indexing files")
    preview.add_argument("--root-id", required=True)

    scan = sub.add_parser("scan", help="Index a registered root after explicit user confirmation")
    scan.add_argument("--root-id", required=True)
    scan.add_argument("--confirm", action="store_true",
                      help="Required acknowledgement after reviewing scan-preview")
    scan.add_argument("--preview-id", required=True,
                      help="Exact preview_id displayed in the reviewed scan-preview")
    scan.add_argument("--full", action="store_true",
                      help="Re-hash every supported file instead of using size/mtime fast checks")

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
        if args.command == "db-info":
            _json_print({"database": db_path, "source_library_is_separate": True})
            return 0
        if args.command == "setup-status":
            roots = library.list_library_roots(include_disabled=True)
            enabled = [root for root in roots if root["enabled"]]
            _json_print({
                "database": db_path,
                "configured": bool(enabled),
                "first_run_required": not bool(enabled),
                "registered_root_count": len(roots),
                "enabled_root_count": len(enabled),
                "next_action": "ask_user_for_model_library_path" if not enabled
                               else "show_registered_model_libraries",
            })
            return 0
        if args.command == "root-add":
            _json_print(library.register_library_root(
                args.path, label=args.label, scan_mode=args.scan_mode,
            ))
            return 0
        if args.command == "root-list":
            _json_print({"roots": library.list_library_roots(
                include_disabled=args.include_disabled,
            )})
            return 0
        if args.command == "root-disable":
            _json_print(library.set_library_root_enabled(args.root_id, False))
            return 0
        if args.command == "root-enable":
            _json_print(library.set_library_root_enabled(args.root_id, True))
            return 0
        if args.command == "root-move":
            _json_print(library.update_library_root_path(args.root_id, args.path))
            return 0
        if args.command == "scan-preview":
            _json_print(library.preview_library_scan(args.root_id))
            return 0
        if args.command == "scan":
            _json_print(library.scan_library_root(
                args.root_id, confirm=args.confirm, preview_id=args.preview_id,
                full=args.full,
            ))
            return 0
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
        payload = {
            "status": "failed",
            "error_type": type(exc).__name__,
            "message": str(exc),
        }
        if hasattr(exc, "to_dict"):
            payload["error"] = exc.to_dict()
        _json_print(payload)
        return 1
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    sys.exit(main())
