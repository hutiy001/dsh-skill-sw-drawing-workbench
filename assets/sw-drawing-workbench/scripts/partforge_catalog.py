#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Dependency-free reader for the PartForge prototype registry.

Reads literal registry metadata from source AST; it never imports PartForge or
build123d and never executes model-generation functions.
"""
from __future__ import print_function

import argparse
import ast
import json
import os


def _literal_dict(path, assignment_name):
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=path)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            if assignment_name in names and isinstance(node.value, ast.Dict):
                result = {}
                for key, value in zip(node.value.keys, node.value.values):
                    try:
                        k = ast.literal_eval(key)
                    except Exception:
                        continue
                    result[k] = value
                return result
    return {}


def _entry(key, value):
    if not isinstance(value, ast.Tuple) or len(value.elts) < 3:
        return None
    try:
        display_name = ast.literal_eval(value.elts[1])
        example_spec = ast.literal_eval(value.elts[2])
    except Exception:
        return None
    if not isinstance(display_name, str) or not isinstance(example_spec, str):
        return None
    return {
        "key": str(key), "display_name": display_name,
        "example_spec": example_spec,
        "source": "PARTFORGE_REGISTRY",
        "generation_supported": True,
        "requires_parameter_validation": True,
    }


def load_catalog(skill_root=None):
    root = os.path.realpath(skill_root or os.path.dirname(os.path.dirname(__file__)))
    scripts = os.path.join(root, "scripts")
    main_path = os.path.join(scripts, "partforge.py")
    hygienic_path = os.path.join(scripts, "partforge_hygienic.py")
    entries = {}
    aliases = {}
    for path, registry_name, alias_name in (
        (main_path, "REGISTRY", "ALIASES"),
        (hygienic_path, "PROTOTYPES", "ALIASES"),
    ):
        registry = _literal_dict(path, registry_name)
        alias_ast = _literal_dict(path, alias_name)
        for key, value in registry.items():
            item = _entry(key, value)
            if item:
                entries[item["key"]] = item
        for alias, value_node in alias_ast.items():
            try:
                target = ast.literal_eval(value_node)
            except Exception:
                continue
            if isinstance(alias, str) and isinstance(target, str):
                aliases[alias] = target
    return {
        "schema": "swwb.partforge-catalog.v1",
        "count": len(entries),
        "entries": sorted(entries.values(), key=lambda item: item["key"]),
        "aliases": aliases,
        "source_files": ["scripts/partforge.py", "scripts/partforge_hygienic.py"],
        "execution": "AST_LITERAL_METADATA_ONLY",
        "build123d_imported": False,
    }


def classify_part(name, category="", feature_summary=None, skill_root=None, limit=8):
    catalog = load_catalog(skill_root)
    text = " ".join(str(x or "") for x in (name, category)).casefold()
    feature_summary = feature_summary or {}
    feature_text = " ".join(
        str(key) + " " + str(value)
        for key, value in (feature_summary.get("feature_types") or {}).items()
    ).casefold()
    combined = text + " " + feature_text
    candidates = []
    for item in catalog["entries"]:
        # Example specifications are display-only: numeric fragments such as "8"
        # must never create false archetype matches (e.g. M8 -> washer size 8).
        terms = [item["key"].replace("_", " "), item["display_name"]]
        alias_terms = [alias for alias, target in catalog["aliases"].items()
                       if target == item["key"]]
        best = 0.0
        matched = []
        for term in terms + alias_terms:
            token = term.casefold().strip()
            if not token:
                continue
            if token in text:
                score = 1.0
            else:
                tokens = [part for part in token.replace("-", " ").replace("_", " ").split()
                          if len(part) > 2 and not part.isdigit()]
                hits = sum(1 for part in tokens if part in combined)
                score = hits / float(len(tokens)) if tokens else 0.0
                if token in feature_text:
                    score = max(score, 0.7)
            if score > best:
                best = score
                matched = [term]
            elif score == best and score > 0:
                matched.append(term)
        if best > 0:
            candidates.append({
                "key": item["key"], "display_name": item["display_name"],
                "example_spec": item["example_spec"],
                "match_score": round(best, 4), "matched_terms": matched,
                "generation_supported": True,
                "decision": "REVIEW_ARCHETYPE_AND_DIMENSIONS",
            })
    candidates.sort(key=lambda x: (-x["match_score"], x["key"]))
    return {
        "name": str(name or ""), "category": str(category or ""),
        "candidate_count": len(candidates), "candidates": candidates[:max(1, int(limit))],
        "automatic_generation": False,
        "note": "Archetype matching is a suggestion only; dimensions, interfaces, standards and evidence must be checked before forging.",
        "catalog_count": catalog["count"],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only PartForge archetype catalog")
    parser.add_argument("--skill-root", default=None)
    parser.add_argument("--name", default=None)
    parser.add_argument("--category", default="")
    parser.add_argument("--features-json", default=None)
    parser.add_argument("--limit", type=int, default=8)
    args = parser.parse_args(argv)
    if args.name is None:
        result = load_catalog(args.skill_root)
    else:
        features = {}
        if args.features_json:
            with open(args.features_json, "r", encoding="utf-8") as handle:
                features = json.load(handle)
        result = classify_part(args.name, args.category, features, args.skill_root, args.limit)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
