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
    FeatureGraphValidator, FeatureGraphPlanner, FeatureGraphSerializer,
    FeatureEditPlanner, NativeStepExportService,
    EngineeringAcceptanceService, generate_fmea, DesignWorkflowPlanner,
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


def _write_json(value, stream=None):
    """Write UTF-8 JSON consistently to Windows consoles and redirected pipes."""
    stream = stream or sys.stdout
    payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\\n"
    if not stream.isatty() and hasattr(stream, "buffer"):
        stream.buffer.write(payload.encode("utf-8"))
        stream.buffer.flush()
        return
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")
    stream.write(payload)
    stream.flush()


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
    graph_cmd = sub.add_parser("feature-graph", help="Validate or plan a versioned Feature Graph")
    graph_cmd.add_argument("action", choices=["validate", "plan"])
    graph_cmd.add_argument("--request-json", required=True)
    edit_plan = sub.add_parser("edit-features-plan", help="Create a guarded plan for native feature edits (no COM execution)")
    edit_plan.add_argument("--request-json", required=True)
    step_plan = sub.add_parser("export-step-plan", help="Create a guarded native STEP export plan (no COM execution)")
    step_plan.add_argument("--request-json", required=True)
    acceptance = sub.add_parser("acceptance-evaluate", help="Evaluate engineering evidence completeness")
    acceptance.add_argument("--request-json", required=True)
    fmea = sub.add_parser("fmea-generate", help="Generate an FMEA worksheet from a Feature Graph")
    fmea.add_argument("--request-json", required=True)
    design_plan = sub.add_parser("design-plan", help="Create a reviewable multi-part design workflow plan")
    design_plan.add_argument("--request-json", required=True)
    design_plan.add_argument("--include-unverified-sources", action="store_true")
    args = parser.parse_args(argv)
    if not args.command:
        parser.error("a command is required")
    if args.command == "catalog":
        _write_json(load_catalog())
        return 0
    if args.command == "classify":
        features = {}
        if args.features_json:
            with open(args.features_json, "r", encoding="utf-8") as handle:
                features = json.load(handle)
        result = classify_part(args.name, args.category, features, limit=args.limit)
        _write_json(result)
        return 0
    try:
        if args.command == "feature-graph":
            with open(args.request_json, "r", encoding="utf-8") as handle:
                request = json.load(handle)
            graph = request.get("graph", request) if isinstance(request, dict) else request
            if args.action == "validate":
                result = FeatureGraphValidator().validate(graph)
            else:
                result = FeatureGraphPlanner().plan(graph, request.get("source_context", {}))
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        if args.command == "acceptance-evaluate":
            with open(args.request_json, "r", encoding="utf-8") as handle:
                request = json.load(handle)
            result = EngineeringAcceptanceService().evaluate(
                request["asset_context"], request.get("requirements", []),
                request.get("evidence", []),
                require_independent_reviewer=request.get("require_independent_reviewer", True),
            )
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            return 0 if result["outcome"] == "ACCEPTED" else 2
        if args.command == "fmea-generate":
            with open(args.request_json, "r", encoding="utf-8") as handle:
                request = json.load(handle)
            result = generate_fmea(request["graph"], request.get("risk_inputs"))
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        if args.command in ("index-geometry", "derive-native", "forge-native",
                            "edit-features-plan", "export-step-plan", "design-plan"):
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
                if args.command == "design-plan":
                    reuse_results = {}
                    reuse_service = PartReuseService(library)
                    for component in request.get("components", []):
                        geometry = component.get("target_geometry") if isinstance(component, dict) else None
                        required_geometry = ("bbox_mm", "volume_mm3", "surface_area_mm2",
                                             "solid_count", "face_count")
                        if (isinstance(component, dict)
                                and isinstance(component.get("component_id"), str)
                                and isinstance(geometry, dict)
                                and all(key in geometry for key in required_geometry)):
                            reuse_results[component["component_id"]] = reuse_service.decide(
                                component.get("name", component["component_id"]), geometry,
                                target_interfaces=component.get("target_interfaces"),
                                category=component.get("category"),
                                include_unverified=args.include_unverified_sources,
                            )
                    result = DesignWorkflowPlanner().plan(request, reuse_results)
                    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
                    return 0
                if args.command == "edit-features-plan":
                    result = FeatureEditPlanner().plan(request, library.allowed_roots)
                    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
                    return 0
                if args.command == "export-step-plan":
                    result = NativeStepExportService().plan(request, library.allowed_roots)
                    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
                    return 0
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
        _write_json(payload, sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
