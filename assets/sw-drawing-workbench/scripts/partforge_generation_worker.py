#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Isolated PartForge build123d worker; returns an auditable STEP manifest."""
from __future__ import print_function

import ast
import inspect
import json
import math
import os
import sys


def generate(request):
    scripts = os.path.dirname(os.path.abspath(__file__))
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import partforge as pf

    archetype = str(request.get("archetype") or "")
    key = pf.resolve_type(archetype)
    if not key:
        raise ValueError("Unsupported PartForge archetype: " + archetype)
    params = pf.parse_spec(key, request.get("spec") or "")
    overrides = request.get("parameters") or {}
    if not isinstance(overrides, dict):
        raise ValueError("parameters must be an object")
    params.update(overrides)
    generator = pf.REGISTRY[key][0]
    signature = inspect.signature(generator)
    parameter_names = list(signature.parameters)
    if parameter_names != ["p"]:
        raise ValueError("PartForge generator does not expose the expected parameter-dictionary contract")
    source_tree = ast.parse(inspect.getsource(generator))
    allowed = set()
    for node in ast.walk(source_tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get" and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "p" and node.args):
            try:
                allowed.add(ast.literal_eval(node.args[0]))
            except Exception:
                pass
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and node.value.id == "p"):
            try:
                allowed.add(ast.literal_eval(node.slice))
            except Exception:
                pass
    unknown = sorted(set(params) - allowed)
    if unknown:
        raise ValueError("Unknown parameters for %s: %s" % (key, ", ".join(unknown)))
    for name, value in params.items():
        if isinstance(value, bool) or value is None:
            raise ValueError("Invalid parameter value for %s" % name)
        if isinstance(value, (int, float)) and not math.isfinite(float(value)):
            raise ValueError("Non-finite parameter value for %s" % name)
        if isinstance(value, str) and (len(value) > 128 or any(ord(c) < 32 for c in value)):
            raise ValueError("Invalid text parameter value for %s" % name)
    output = os.path.realpath(request["step_path"])
    if os.path.exists(output) or not output.lower().endswith((".step", ".stp")):
        raise ValueError("STEP output must be a new .step/.stp path")
    name = str(request.get("name") or key)
    manifest = pf.forge(key, params, output, name=name)
    if not os.path.isfile(output) or os.path.getsize(output) <= 0:
        raise RuntimeError("PartForge did not create a STEP file")
    return {
        "status": "PARTFORGE_STEP_GENERATED",
        "archetype": key, "name": name, "parameters": params,
        "partforge_manifest": manifest, "step_path": output,
        "standard_verified": bool(manifest.get("standard_verified")),
        "engineering_verification": "NOT_PERFORMED",
    }


def main():
    if len(sys.argv) != 2:
        sys.stderr.write("usage: partforge_generation_worker.py request.json\n")
        return 2
    try:
        with open(sys.argv[1], "r", encoding="utf-8") as handle:
            request = json.load(handle)
        print(json.dumps(generate(request), ensure_ascii=False))
        return 0
    except Exception as exc:
        sys.stderr.write("%s: %s\n" % (type(exc).__name__, exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
