#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local-first part intelligence CLI: rank library candidates before generating."""
from __future__ import print_function

import argparse
import json
import os
import sys

from swwb_core import (
    AssetLibrary, GeometryFingerprintService, NativePartDerivationService,
    PartForgeGenerationService, PartReuseService, WorkbenchStore,
)
from partforge_catalog import classify_part, load_catalog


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
    index = sub.add_parser("index-geometry", help="Analyze already-indexed STEP/SLDPRT files")
    index.add_argument("--format", choices=["STEP", "SLDPRT", "BOTH"], default="BOTH")
    index.add_argument("--limit", type=int, default=100)
    catalog = sub.add_parser("catalog", help="List supported PartForge archetypes without loading build123d")
    classify = sub.add_parser("classify", help="Suggest PartForge archetypes for a part description")
    classify.add_argument("--name", required=True)
    classify.add_argument("--category", default="")
    classify.add_argument("--features-json")
    classify.add_argument("--limit", type=int, default=8)
    derive = sub.add_parser("derive-native", help="Copy-on-write edit named driving dimensions in a verified SLDPRT")
    derive.add_argument("--request-json", required=True)
    forge = sub.add_parser("forge-native", help="Generate a PartForge archetype and convert it to native SLDPRT")
    forge.add_argument("--request-json", required=True)
    args = parser.parse_args(argv)
    if not args.command:
        parser.error("a command is required")
    if args.command == "catalog":
        print(json.dumps(load_catalog(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if args.command == "classify":
        features = {}
        if args.features_json:
            with open(args.features_json, "r", encoding="utf-8") as handle:
                features = json.load(handle)
        result = classify_part(args.name, args.category, features, limit=args.limit)
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    try:
        if args.command in ("index-geometry", "derive-native", "forge-native"):
            store = WorkbenchStore(os.path.abspath(args.db))
            try:
                library = AssetLibrary(store)
                if args.command == "index-geometry":
                    service = GeometryFingerprintService(library)
                    formats = None if args.format == "BOTH" else [args.format]
                    result = service.index_pending(formats=formats, limit=args.limit)
                    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
                    return 0 if result["skipped"] == 0 else 2
                with open(args.request_json, "r", encoding="utf-8") as handle:
                    request = json.load(handle)
                reuse = PartReuseService(library)
                if args.command == "derive-native":
                    service = NativePartDerivationService(library, reuse)
                    result = service.execute(
                        request["source_asset_revision_id"], request["source_file_id"],
                        request["output_dir"], request["output_name"],
                        request["dimension_changes"], request["configuration_name"],
                    )
                else:
                    service = PartForgeGenerationService(library, reuse)
                    result = service.generate(
                        request["archetype"], spec=request.get("spec", ""),
                        parameters=request.get("parameters"), name=request.get("name"),
                        category=request.get("category", "Unclassified"),
                        output_dir=request["output_dir"],
                    )
                print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
                return 0
            finally:
                store.close()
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
