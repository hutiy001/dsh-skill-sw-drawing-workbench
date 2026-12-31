"""Offline G6 repair-plan builder from a persisted G5 quality report."""
from __future__ import absolute_import

import hashlib
import json
import os

from swwb_core.assembly_repair import build_repair_plan


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def create_repair_plan(assembly_path, quality_report_path, output_path, policy=None):
    if not os.path.isfile(assembly_path) or os.path.getsize(assembly_path) <= 0:
        raise ValueError("Assembly source must exist and be non-empty")
    if not os.path.isfile(quality_report_path) or os.path.getsize(quality_report_path) <= 0:
        raise ValueError("G5 quality report must exist and be non-empty")
    if os.path.exists(output_path):
        raise ValueError("Refusing to overwrite an existing repair plan")
    with open(quality_report_path, "r", encoding="utf-8") as handle:
        report = json.load(handle)
    plan = build_repair_plan(report, {
        "assembly_path": os.path.abspath(assembly_path),
        "assembly_sha256": sha256_file(assembly_path),
        "policy": policy or {},
    })
    plan["quality_report_path"] = os.path.abspath(quality_report_path)
    plan["quality_report_sha256"] = sha256_file(quality_report_path)
    fingerprint_body = dict(plan)
    fingerprint_body.pop("plan_fingerprint", None)
    encoded = json.dumps(fingerprint_body, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    plan["plan_fingerprint"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as handle:
        json.dump(plan, handle, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True)
    return plan
