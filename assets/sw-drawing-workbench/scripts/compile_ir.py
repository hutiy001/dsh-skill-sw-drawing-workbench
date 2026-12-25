#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
compile_ir.py — Feature Graph IR 校验 + Reference Resolver

职责（设计文档 §5.1）：
  * 校验 feature_graph.json 结构
  * 把 IR 中的 semantic_ref 解析为确定性坐标 / 标量
  * 遇到无法解析的引用，**报出具体引用名并终止**，绝不猜坐标

解析优先级：
  1. geometry.anchors 中声明的锚点（支持 "component.name" 与末段名匹配）
  2. 基座原点 "<base_stem>.origin" -> [0, 0, 0]
  3. "param:<name>"  -> parameters.<name>.value（必须非 null 的数值）
  4. "lock:<name>"   -> geometry.hard_locks.<name>.nominal

用法:
    python scripts/compile_ir.py <cad_job.yaml> <feature_graph.json> [--out <resolved.json>]

退出码:
    0  IR_OK
    6  IR_SEMANTIC_REF_UNRESOLVED
    7  IR_SCHEMA_INVALID
    8  IR_CONTRACT_MISMATCH
"""

from __future__ import annotations

import json
import os
import sys

from logio import EXIT_CLI_USAGE
EXIT_OK = 0
EXIT_UNRESOLVED = 6
EXIT_SCHEMA_INVALID = 7
EXIT_CONTRACT_MISMATCH = 8

MATE_TYPES = {"concentric", "coincident", "distance", "parallel", "perpendicular",
              "tangent", "angle", "gear", "lock"}
ENTITY_TYPES = {"PLANE", "FACE", "AXIS", "EDGE", "SKETCH", "DATUMPOINT", "VERTEX"}


def die(code: str, exit_code: int, detail: str = ""):
    sys.stderr.write("ERROR %s%s\n" % (code, (": " + detail) if detail else ""))
    sys.exit(exit_code)


def load_yaml(path: str) -> dict:
    try:
        import yaml
    except Exception:
        die("CONTRACT_DEP_MISSING", 5, "pyyaml 未安装")
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:
        die("IR_SCHEMA_INVALID", EXIT_SCHEMA_INVALID,
            "JSON 解析失败: %s" % exc)


# --------------------------------------------------------------------------
# IR schema 校验
# --------------------------------------------------------------------------
def validate_ir(ir, errors: list, path="ir"):
    if not isinstance(ir, dict):
        errors.append("%s: 根节点必须是 object" % path)
        return
    for k in ("ir_version", "kind", "job_id", "base"):
        if k not in ir:
            errors.append("%s.%s: 必填字段缺失" % (path, k))
    for k in ir:
        if k not in ("ir_version", "kind", "job_id", "base", "components",
                     "mates", "acceptance_ref", "meta"):
            errors.append("%s.%s: 未知字段" % (path, k))

    if ir.get("kind") not in (None, "assembly", "batch"):
        errors.append("%s.kind: 只能是 assembly 或 batch" % path)

    base = ir.get("base")
    if isinstance(base, dict):
        if "source" not in base:
            errors.append("%s.base.source: 必填字段缺失" % path)
        pl = base.get("placement")
        if isinstance(pl, dict):
            if "origin" not in pl and "semantic_ref" not in pl:
                errors.append("%s.base.placement: 需要 origin 或 semantic_ref" % path)
    elif base is not None:
        errors.append("%s.base: 必须是 object" % path)

    for i, comp in enumerate(ir.get("components") or []):
        cp = "%s.components[%d]" % (path, i)
        if not isinstance(comp, dict):
            errors.append("%s: 必须是 object" % cp)
            continue
        for k in ("name", "source"):
            if k not in comp:
                errors.append("%s.%s: 必填字段缺失" % (cp, k))
        for k in comp:
            if k not in ("name", "source", "quantity", "config", "placement", "mates"):
                errors.append("%s.%s: 未知字段" % (cp, k))
        for j, mate in enumerate(comp.get("mates") or []):
            check_mate(mate, "%s.mates[%d]" % (cp, j), errors)

    for i, mate in enumerate(ir.get("mates") or []):
        check_mate(mate, "%s.mates[%d]" % (path, i), errors)


def check_mate(mate, path: str, errors: list):
    if not isinstance(mate, dict):
        errors.append("%s: 必须是 object" % path)
        return
    if "type" not in mate:
        errors.append("%s.type: 必填字段缺失" % path)
    elif mate["type"] not in MATE_TYPES:
        errors.append("%s.type: 未知配合类型 %r" % (path, mate["type"]))
    for k in mate:
        if k not in ("type", "target", "between", "lock_rotation", "value",
                     "align", "axis", "entities", "note"):
            errors.append("%s.%s: 未知字段" % (path, k))
    for j, ent in enumerate(mate.get("entities") or []):
        ep = "%s.entities[%d]" % (path, j)
        if not isinstance(ent, dict):
            errors.append("%s: 必须是 object" % ep)
            continue
        for k in ("entity", "type"):
            if k not in ent:
                errors.append("%s.%s: 必填字段缺失" % (ep, k))
        if ent.get("type") not in ENTITY_TYPES:
            errors.append("%s.type: 未知实体类型 %r" % (ep, ent.get("type")))


# --------------------------------------------------------------------------
# Reference Resolver
# --------------------------------------------------------------------------
class Resolver:
    def __init__(self, contract: dict):
        self.contract = contract
        self.anchors = {}          # key -> [x, y, z]
        self.scalars = {}          # key -> float
        self.log = []

        self.base_component = (contract.get("assembly", {}) or {}).get("base_component")
        self.base_stem = os.path.splitext(self.base_component)[0] if self.base_component else None

        geom = contract.get("geometry") or {}
        for anc in geom.get("anchors") or []:
            if not isinstance(anc, dict):
                continue
            name = anc.get("name")
            at = anc.get("at")
            comp = anc.get("component")
            if not name or not isinstance(at, list) or len(at) != 3:
                continue
            self.anchors[name] = [float(v) for v in at]
            if comp:
                self.anchors["%s.%s" % (comp, name)] = [float(v) for v in at]

        if self.base_stem:
            self.anchors.setdefault("%s.origin" % self.base_stem, [0.0, 0.0, 0.0])
        self.anchors.setdefault("assembly_origin", [0.0, 0.0, 0.0])

        for name, p in (contract.get("parameters") or {}).items():
            if isinstance(p, dict) and isinstance(p.get("value"), (int, float)) \
                    and not isinstance(p.get("value"), bool):
                self.scalars["param:%s" % name] = float(p["value"])

        for lock in geom.get("hard_locks") or []:
            if isinstance(lock, dict) and isinstance(lock.get("nominal"), (int, float)):
                self.scalars["lock:%s" % lock["name"]] = float(lock["nominal"])

    def resolve_point(self, ref: str):
        """返回 [x, y, z] 或 None"""
        if not isinstance(ref, str):
            return None
        if ref in self.anchors:
            return list(self.anchors[ref])
        tail = ref.split(".")[-1]
        for key, val in self.anchors.items():
            if key.split(".")[-1] == tail:
                self.log.append("anchor '%s' 通过末段名匹配到 '%s'" % (ref, key))
                return list(val)
        return None

    def resolve_scalar(self, ref: str):
        if not isinstance(ref, str):
            return None
        if ref in self.scalars:
            return self.scalars[ref]
        if ref.startswith("param:") or ref.startswith("lock:"):
            return None
        return None


def literal_matches_anchor(origin, resolver: Resolver) -> bool:
    if not isinstance(origin, list) or len(origin) != 3:
        return False
    return any(all(abs(float(a) - float(b)) < 1e-9 for a, b in zip(origin, v))
               for v in resolver.anchors.values())


def _resolve_rotation(placement, resolver: Resolver, path: str, errors: list):
    """解析 placement.rotation —— 欧拉角 [rx, ry, rz]（度，内旋 Z-Y-X）。

    为什么需要它（v1.4.7）：机构类装配（四连杆/曲柄滑块/摆杆）的杆件
    必须按角度摆放，仅有原点平移无法表达。允许三种写法：
      rotation: 60                 -> 绕 Z 轴 60°（平面机构最常用）
      rotation: [0, 0, 60]         -> 同上（显式三轴）
      rotation: "param:crank_angle" -> 引用合同 parameters 里的标量（单值 = 绕 Z）
    纯平移时省略该字段，行为与旧版完全一致。
    """
    rot = placement.get("rotation")
    if rot is None:
        return None
    if isinstance(rot, (int, float)):
        return [0.0, 0.0, float(rot)]
    if isinstance(rot, str):
        val = resolver.resolve_scalar(rot)
        if val is None:
            errors.append("%s.rotation: 无法解析 %r（需参数名或数值）"
                          % (path, rot))
            return None
        return [0.0, 0.0, float(val)]
    if isinstance(rot, list) and len(rot) == 3:
        try:
            return [float(v) for v in rot]
        except (TypeError, ValueError):
            errors.append("%s.rotation: 三个分量必须都是数值" % path)
            return None
    errors.append("%s.rotation: 需为数值/三元数组/参数引用" % path)
    return None


def resolve_placement(placement, resolver: Resolver, path: str,
                      unresolved: list, errors: list):
    if not isinstance(placement, dict):
        return {"origin": None, "origin_ref": None}
    rot = _resolve_rotation(placement, resolver, path, errors)
    ref = placement.get("semantic_ref")
    if ref is not None:
        pt = resolver.resolve_point(ref)
        if pt is None:
            unresolved.append("%s.semantic_ref=%s" % (path, ref))
            return {"origin": None, "rotation": rot, "origin_ref": ref}
        resolver.log.append("%s: %s -> %s" % (path, ref, pt))
        return {"origin": pt, "rotation": rot, "origin_ref": ref}
    origin = placement.get("origin")
    if origin is not None:
        if literal_matches_anchor(origin, resolver):
            resolver.log.append("%s: 字面坐标命中已声明锚点 %s" % (path, origin))
            return {"origin": [float(v) for v in origin], "rotation": rot,
                    "origin_ref": "literal_anchor"}
        errors.append("%s.origin: IR 中禁止硬编码坐标，除非该坐标已在合同 "
                      "geometry.anchors 中声明（IR_LITERAL_ORIGIN_FORBIDDEN）" % path)
        return {"origin": None, "rotation": rot, "origin_ref": "literal_forbidden"}
    return {"origin": None, "rotation": rot, "origin_ref": None}


def resolve_mate_value(mate: dict, resolver: Resolver, path: str, unresolved: list):
    val = mate.get("value")
    if isinstance(val, str) and (val.startswith("param:") or val.startswith("lock:")):
        got = resolver.resolve_scalar(val)
        if got is None:
            unresolved.append("%s.value=%s" % (path, val))
            return None
        resolver.log.append("%s: %s -> %s" % (path, val, got))
        return got
    return val


def main(argv: list) -> int:
    if len(argv) < 2:
        sys.stderr.write("用法: compile_ir.py <cad_job.yaml> <feature_graph.json> "
                         "[--out <resolved.json>]\n")
        return EXIT_CLI_USAGE

    contract_path, ir_path = argv[0], argv[1]
    out_path = None
    if "--out" in argv:
        idx = argv.index("--out")
        if idx + 1 < len(argv):
            out_path = argv[idx + 1]

    for p in (contract_path, ir_path):
        if not os.path.isfile(p):
            die("IR_SCHEMA_INVALID", EXIT_SCHEMA_INVALID, "文件不存在: %s" % p)

    contract = load_yaml(contract_path)
    ir = load_json(ir_path)

    errors: list = []
    validate_ir(ir, errors)
    if errors:
        for e in errors:
            sys.stderr.write("  - %s\n" % e)
        die("IR_SCHEMA_INVALID", EXIT_SCHEMA_INVALID, "共 %d 处违规" % len(errors))

    # 合同一致性
    if ir.get("job_id") != (contract.get("job") or {}).get("id"):
        die("IR_CONTRACT_MISMATCH", EXIT_CONTRACT_MISMATCH,
            "IR job_id=%r 与合同 job.id=%r 不一致"
            % (ir.get("job_id"), (contract.get("job") or {}).get("id")))

    declared = {f.get("path") for f in (contract.get("source", {}).get("files") or [])
                if isinstance(f, dict)}
    if ir.get("base", {}).get("source") not in declared:
        die("IR_CONTRACT_MISMATCH", EXIT_CONTRACT_MISMATCH,
            "IR base.source=%r 未在合同 source.files 中声明" % ir.get("base", {}).get("source"))
    for comp in ir.get("components") or []:
        if comp.get("source") not in declared:
            die("IR_CONTRACT_MISMATCH", EXIT_CONTRACT_MISMATCH,
                "IR 组件 %r 的 source=%r 未在合同中声明"
                % (comp.get("name"), comp.get("source")))

    resolver = Resolver(contract)
    unresolved: list = []

    resolved = json.loads(json.dumps(ir))  # deep copy
    resolved["resolved"] = True
    resolved["resolution_log"] = []

    base_pl = resolve_placement(resolved.get("base", {}).get("placement"),
                                resolver, "base.placement", unresolved, errors)
    if "base" in resolved and isinstance(resolved["base"], dict):
        resolved["base"]["placement"] = base_pl

    for i, comp in enumerate(resolved.get("components") or []):
        pl = resolve_placement(comp.get("placement"), resolver,
                               "components[%d].placement" % i, unresolved, errors)
        comp["placement"] = pl
        for j, mate in enumerate(comp.get("mates") or []):
            mate["value"] = resolve_mate_value(
                mate, resolver, "components[%d].mates[%d]" % (i, j), unresolved)

    for i, mate in enumerate(resolved.get("mates") or []):
        mate["value"] = resolve_mate_value(mate, resolver, "mates[%d]" % i, unresolved)

    if errors:
        for e in errors:
            sys.stderr.write("  - %s\n" % e)
        die("IR_SCHEMA_INVALID", EXIT_SCHEMA_INVALID, "IR 中存在被禁止的写法")

    if unresolved:
        for u in unresolved:
            sys.stderr.write("  - %s\n" % u)
        die("IR_SEMANTIC_REF_UNRESOLVED", EXIT_UNRESOLVED,
            "共 %d 处语义引用无法解析" % len(unresolved))

    resolved["resolution_log"] = resolver.log

    if out_path is None:
        stem = ir_path[:-5] if ir_path.lower().endswith(".json") else ir_path
        out_path = stem + ".resolved.json"
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(resolved, fh, ensure_ascii=False, indent=2)

    sys.stdout.write("IR_OK %s\n" % os.path.abspath(out_path))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
