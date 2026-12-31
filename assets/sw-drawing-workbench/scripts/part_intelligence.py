#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local-first part intelligence CLI: rank library candidates before generating."""
from __future__ import print_function

import argparse
import json
import os
import sys

from swwb_core import AssetLibrary, PartReuseService, WorkbenchStore


def default_database_path():
    override = os.environ.get("DSH_SW_WORKBENCH_HOME")
    if override:
        base = os.path.abspath(os.path.expanduser(override))
    else:
        base = (os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
                or os.path.join(os.path.expanduser("~"), ".sw-workbench"))
        base = os.path.abspath(os.path.expanduser(base))
    return os.path.join(base, "SWWorkbench", "state", "workbench.sqlite3")


def main(argv=None):
    parser = argparse.ArgumentParser(description="SW Workbench local-first part intelligence")
    parser.add_argument("--db", default=default_database_path())
    sub = parser.add_subparsers(dest="command")
    plan = sub.add_parser("plan", help="Compare a target part profile with local library assets")
    plan.add_argument("--target-json", required=True, help="JSON file with name, geometry and optional interfaces")
    plan.add_argument("--category")
    plan.add_argument("--include-unverified", action="store_true")
    plan.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    if not args.command:
        parser.error("a command is required")
    try:
        with open(args.target_json, "r", encoding="utf-8") as handle:
            target = json.load(handle)
        if not isinstance(target, dict) or not isinstance(target.get("geometry"), dict):
            raise ValueError("target JSON must contain a geometry object")
        store = WorkbenchStore(os.path.abspath(args.db))
        try:
            library = AssetLibrary(store)
            service = PartReuseService(library)
            result = service.decide(
                target.get("name", "Unnamed Part"), target["geometry"],
                target_interfaces=target.get("interfaces"),
                category=args.category or target.get("category"),
                include_unverified=args.include_unverified,
                limit=args.limit,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        finally:
            store.close()
    except Exception as exc:
        payload = {"status": "failed", "error_type": type(exc).__name__, "message": str(exc)}
        if hasattr(exc, "to_dict"):
            payload["error"] = exc.to_dict()
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
