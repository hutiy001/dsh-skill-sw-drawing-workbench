#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
generate_recipe.py — 合同 + 已解析 IR  ->  build_recipe.json

产物是**构建配方**（JSON）：描述"插哪些零件、摆到什么位姿、加哪些配合"。
它不再包含任何 VBA 宏。历史文件名是 `vba_recipe.json`，保留该名字是因为
`build_assembly.py` 与既有运行目录都按此约定读取；内容是纯数据，与 VBA 无关。

流程：
  1. 读 cad_job.yaml 与 feature_graph.resolved.json
  2. 组装配方，交给 validate_recipe.py 做 schema 门禁
  3. 写出 `<运行目录>/vba_recipe.json`

严格约束：
  * 配合（mate）必须在合同/IR 里给出 entities（实体名 + 类型）。
    不给就不生成——猜面名正是"假成功"的头号来源。
  * 组件 `placement.origin` 必须是 compile_ir 解析后的数值，不接受未解析引用。

用法:
    python scripts/generate_recipe.py <cad_job.yaml> <feature_graph.resolved.json>
                                      [--out-dir <运行目录>]

退出码:
    0  RECIPE_OK
    9  RECIPE_SCHEMA_INVALID
"""

from __future__ import annotations

import json
import os
import sys

from logio import EXIT_CLI_USAGE
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

EXIT_OK = 0
EXIT_RECIPE_INVALID = 9
EXIT_IR_MISMATCH = 10

DEFAULT_ALIGN = {"concentric": "aligned", "coincident": "aligned",
                 "distance": "aligned", "parallel": "closest",
                 "perpendicular": "closest", "tangent": "closest",
                 "angle": "aligned", "gear": "aligned", "lock": "aligned"}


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
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def abspath(base_dir: str, p: str) -> str:
    if os.path.isabs(p):
        return os.path.normpath(p)
    return os.path.normpath(os.path.join(base_dir, p))


# --------------------------------------------------------------------------
# 配方组装
# --------------------------------------------------------------------------

def build_recipe(contract: dict, ir: dict, out_dir: str) -> dict:
    job_id = contract.get("job", {}).get("id", "unnamed")
    src = contract.get("source", {})
    base_dir = src.get("base_dir") or ""
    base_component = contract.get("assembly", {}).get("base_component")
    base_stem = os.path.splitext(base_component)[0] if base_component else "base"

    asm_path = os.path.join(out_dir, "assembly.SLDASM")
    stl_path = os.path.join(out_dir, "export", "assembly.stl")

    base_pl = (ir.get("base") or {}).get("placement") or {}
    base_origin = base_pl.get("origin") or [0.0, 0.0, 0.0]

    recipe = {
        "job_id": job_id,
        "output_path": asm_path,
        "base": {
            "path": abspath(base_dir, base_component),
            "origin": [float(v) for v in base_origin],
            "rotation": list(base_pl.get("rotation") or [0.0, 0.0, 0.0]),
            "origin_ref": base_pl.get("origin_ref"),
            "config": (ir.get("base") or {}).get("config", ""),
        },
        "components": [],
        "mates": [],
        "interference": {
            "treat_coincidence": bool(
                (contract.get("acceptance", {}).get("interference") or {})
                .get("treat_coincidence_as_interference", False)),
            "scope": "all_components",
            "max_volume_mm3": float(
                (contract.get("acceptance", {}).get("interference") or {})
                .get("max_volume_mm3", 0.0)),
        },
        "policy": {
            "on_mate_failure": "fail",
            "source_policy": contract.get("job", {}).get("source_policy", "copy_on_write"),
        },
        # 配合期冻结策略（v1.6.11 接通）：合同写了 build_assembly 才看得到。
        # 历史版本配方不携带它 → 合同写 freeze_during_mates: false 只产一条
        # WARN，构建器行为照旧（半个哑字段）。默认 true = 构建器的 base 策略。
        "freeze_during_mates": bool(
            (contract.get("assembly") or {}).get("freeze_during_mates", True)),
        "export": {"stl_path": stl_path},
        "outputs": {
            "log_path": os.path.join(out_dir, "logs", "vba_exec.log"),
        },
    }

    # 合同里显式写了 origin/rotation 的组件 → **覆盖** IR 的 anchor 解析结果。
    # ★ 不加这段就会出现"schema 放行了新字段、配方却当它不存在"的哑字段：
    #   闸门在，但不在数据路径上（同类病第五次）。按节圆阵列的滚珠是典型用例——
    #   它们没有语义 anchor，坐标只能显式给。
    contract_comps = {}
    for _c in (contract.get("assembly", {}) or {}).get("components") or []:
        if isinstance(_c, dict) and _c.get("name"):
            contract_comps[str(_c["name"])] = _c

    for comp in ir.get("components") or []:
        pl = comp.get("placement") or {}
        origin = pl.get("origin")
        if origin is None:
            die("RECIPE_SCHEMA_INVALID", EXIT_RECIPE_INVALID,
                "组件 %r 的 placement.origin 未解析，请先跑 compile_ir.py" % comp.get("name"))
        rotation = list(pl.get("rotation") or [0.0, 0.0, 0.0])
        _cc = contract_comps.get(str(comp.get("name"))) or {}
        if _cc.get("origin"):
            origin = _cc["origin"]
        if _cc.get("rotation"):
            rotation = _cc["rotation"]
        qty = int(comp.get("quantity") or 1)
        for k in range(max(1, qty)):
            name = comp["name"] if qty <= 1 else "%s_%d" % (comp["name"], k + 1)
            recipe["components"].append({
                "name": name,
                "path": abspath(base_dir, comp["source"]),
                "origin": [float(v) for v in origin],
                "rotation": rotation,
                "origin_ref": pl.get("origin_ref"),
                "config": comp.get("config", ""),
                "quantity": 1,
            })

    # 配合：优先合同（可能带 entities），其次 IR
    contract_mates = (contract.get("assembly", {}) or {}).get("mates") or []
    ir_mates = list(ir.get("mates") or [])
    for comp in ir.get("components") or []:
        for m in comp.get("mates") or []:
            ir_mates.append(m)

    sources = contract_mates if contract_mates else ir_mates
    for i, m in enumerate(sources):
        if not isinstance(m, dict):
            continue
        mtype = m.get("type")
        between = m.get("between") or []
        ents = m.get("entities")
        if not ents:
            die("RECIPE_SCHEMA_INVALID", EXIT_RECIPE_INVALID,
                "第 %d 个配合(type=%s)缺少 entities：必须给出两个待配合实体的名称与类型"
                "（例如 {component: shaft, entity: Axis1, type: AXIS}）。"
                "拒绝猜测面名，因为猜错的配合会静默通过。" % (i, mtype))

        ents = list(ents)
        if len(ents) != 2:
            die("RECIPE_SCHEMA_INVALID", EXIT_RECIPE_INVALID,
                "第 %d 个配合必须给出恰好两个 entities" % i)

        a_name = ents[0].get("component") or (between[0] if between else None) or base_stem
        b_name = ents[1].get("component") or (between[1] if len(between) > 1 else None) or base_stem

        mate = {
            "type": mtype,
            "component_a": a_name,
            "component_b": b_name,
            "axis": m.get("axis"),
            "lock_rotation": bool(m.get("lock_rotation", False)),
            "align": m.get("align") or DEFAULT_ALIGN.get(mtype, "aligned"),
            "value": m.get("value"),
            "entities": [
                {"component": a_name, "entity": ents[0]["entity"], "type": ents[0]["type"]},
                {"component": b_name, "entity": ents[1]["entity"], "type": ents[1]["type"]},
            ],
            "label": "%s_%s_%s" % (mtype, a_name, b_name),
        }
        recipe["mates"].append(mate)

    return recipe


def main(argv: list) -> int:
    if len(argv) < 2:
        sys.stderr.write("用法: generate_recipe.py <cad_job.yaml> "
                         "<feature_graph.resolved.json> [--out-dir <运行目录>]\n")
        return EXIT_CLI_USAGE

    contract_path, ir_path = argv[0], argv[1]
    out_dir = None
    if "--out-dir" in argv:
        idx = argv.index("--out-dir")
        if idx + 1 < len(argv):
            out_dir = argv[idx + 1]

    for p in (contract_path, ir_path):
        if not os.path.isfile(p):
            die("RECIPE_SCHEMA_INVALID", EXIT_RECIPE_INVALID, "文件不存在: %s" % p)

    contract = load_yaml(contract_path)
    ir = load_json(ir_path)
    if not ir.get("resolved"):
        sys.stderr.write("WARN: 传入的 IR 不带 resolved 标记，建议先跑 compile_ir.py\n")

    # ★ job_id 必须双向对账。compile_ir.py 会查，但那只覆盖"刚编译完"的路径；
    # 直接把一份旧 resolved IR 递给本脚本时（v5 → v14 就这么过来的），
    # 配方里的 job_id 取自**合同**，IR 内容却属于另一个 job —— 两者不一致的
    # 组合能一路生成配方、建出装配体、过完所有几何门禁，因为没有一道闸读它。
    # 这不是洁癖：IR 决定零件来源与位姿语义，配错的 IR 是"装对了但不该这么装"。
    ir_job = ir.get("job_id")
    contract_job = (contract.get("job") or {}).get("id")
    if ir_job and contract_job and ir_job != contract_job:
        die("RECIPE_IR_JOB_MISMATCH", EXIT_IR_MISMATCH,
            "IR job_id=%r 与合同 job.id=%r 不一致（IR 未随合同重编译）。"
            "请重跑 compile_ir.py，或修正 IR 的 job_id 后再生成配方。"
            % (ir_job, contract_job))

    if out_dir is None:
        out_dir = os.path.dirname(os.path.abspath(contract_path))
    out_dir = os.path.abspath(out_dir)
    os.makedirs(os.path.join(out_dir, "logs"), exist_ok=True)
    os.makedirs(os.path.join(out_dir, "export"), exist_ok=True)
    os.makedirs(os.path.join(out_dir, "review"), exist_ok=True)

    recipe = build_recipe(contract, ir, out_dir)

    import validate_recipe  # 同目录
    errs = validate_recipe.validate(recipe)
    if errs:
        for e in errs:
            sys.stderr.write("  - %s\n" % e)
        die("RECIPE_SCHEMA_INVALID", EXIT_RECIPE_INVALID, "共 %d 处违规" % len(errs))

    recipe_path = os.path.join(out_dir, "vba_recipe.json")
    with open(recipe_path, "w", encoding="utf-8") as fh:
        json.dump(recipe, fh, ensure_ascii=False, indent=2)

    sys.stdout.write("RECIPE_OK %s\n" % recipe_path)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
