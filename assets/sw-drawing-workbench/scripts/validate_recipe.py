#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
validate_recipe.py — VBA 配方 JSON 的 schema 门禁

设计文档 §1.3 原则四要求配方 JSON 在交给 VBA 前必须通过独立 schema 校验。
（注：设计文档 §2.2 的目录树只列了七个脚本，但 §1.3 明确要求 validate_recipe.py，
  二者冲突；本实现以原则四为准，把它拆成独立脚本，供 generate_recipe.py 调用。）

用法:
    python scripts/validate_recipe.py <vba_recipe.json>

退出码:
    0  RECIPE_OK
    9  RECIPE_SCHEMA_INVALID
"""

from __future__ import annotations

import json
import os
import sys

from logio import EXIT_CLI_USAGE
EXIT_OK = 0
EXIT_RECIPE_INVALID = 9

MATE_TYPES = {"concentric", "coincident", "distance", "parallel", "perpendicular",
              "tangent", "angle", "gear", "lock"}
ENTITY_TYPES = {"PLANE", "FACE", "AXIS", "EDGE", "SKETCH", "DATUMPOINT", "VERTEX"}
ALIGN = {"aligned", "anti_aligned", "closest"}
AXES = {"X", "Y", "Z"}


def validate(recipe) -> list:
    """返回错误列表；空列表表示通过。"""
    errs: list = []
    if not isinstance(recipe, dict):
        return ["recipe: 根节点必须是 object"]

    for k in ("job_id", "output_path", "base"):
        if k not in recipe:
            errs.append("recipe.%s: 必填字段缺失" % k)
    for k in recipe:
        if k not in ("job_id", "output_path", "base", "components",
                     "mates", "interference", "policy", "outputs", "export",
                     # 配合期冻结策略（v1.6.11 起配方携带，供 build_assembly
                     # 读取；合同 freeze_during_mates: false 的落地通道）。
                     "freeze_during_mates"):
            errs.append("recipe.%s: 未知字段" % k)

    # base
    base = recipe.get("base")
    if isinstance(base, dict):
        for k in ("path", "origin"):
            if k not in base:
                errs.append("recipe.base.%s: 必填字段缺失" % k)
        for k in base:
            if k not in ("path", "origin", "config", "origin_ref", "rotation"):
                errs.append("recipe.base.%s: 未知字段" % k)
        _check_origin(base.get("origin"), "recipe.base.origin", errs)
        if not isinstance(base.get("path"), str):
            errs.append("recipe.base.path: 必须是字符串绝对路径")
    elif base is not None:
        errs.append("recipe.base: 必须是 object")

    # components
    comps = recipe.get("components")
    if comps is not None:
        if not isinstance(comps, list):
            errs.append("recipe.components: 必须是数组")
        else:
            for i, c in enumerate(comps):
                p = "recipe.components[%d]" % i
                if not isinstance(c, dict):
                    errs.append("%s: 必须是 object" % p)
                    continue
                for k in ("name", "path", "origin"):
                    if k not in c:
                        errs.append("%s.%s: 必填字段缺失" % (p, k))
                for k in c:
                    if k not in ("name", "path", "origin", "rotation", "config",
                                "origin_ref", "quantity"):
                        errs.append("%s.%s: 未知字段" % (p, k))
                _check_origin(c.get("origin"), "%s.origin" % p, errs)
                if not isinstance(c.get("path"), str):
                    errs.append("%s.path: 必须是字符串绝对路径" % p)
                if c.get("origin") is not None and not str(c.get("path", "")).strip():
                    errs.append("%s.path: 不能为空" % p)

    # mates
    # ★ 先收集合法组件名（v1.14.0）：base 的基名 + 每个 components[].name。
    #   base 用文件名基名（如 精混腔壳体.SLDPRT -> 精混腔壳体）。
    _known_names = set()
    _b = recipe.get("base")
    if isinstance(_b, dict) and _b.get("path"):
        _known_names.add(os.path.splitext(os.path.basename(str(_b["path"])))[0])
    for _c in (recipe.get("components") or []):
        if isinstance(_c, dict) and _c.get("name"):
            _known_names.add(str(_c["name"]))

    mates = recipe.get("mates")
    if mates is not None:
        if not isinstance(mates, list):
            errs.append("recipe.mates: 必须是数组")
        else:
            for i, m in enumerate(mates):
                p = "recipe.mates[%d]" % i
                if not isinstance(m, dict):
                    errs.append("%s: 必须是 object" % p)
                    continue
                if "type" not in m:
                    errs.append("%s.type: 必填字段缺失" % p)
                elif m["type"] not in MATE_TYPES:
                    errs.append("%s.type: 未知配合类型 %r" % (p, m["type"]))
                for k in m:
                    if k not in ("type", "component_a", "component_b", "axis",
                                 "lock_rotation", "align", "value", "entities", "label"):
                        errs.append("%s.%s: 未知字段" % (p, k))
                if m.get("type") == "distance" and m.get("value") is None:
                    errs.append("%s: distance 配合必须带 value" % p)
                if m.get("align") not in (None, *ALIGN):
                    errs.append("%s.align: 取值必须是 %s" % (p, sorted(ALIGN)))
                if m.get("axis") not in (None, *AXES):
                    errs.append("%s.axis: 取值必须是 X/Y/Z" % p)
                ents = m.get("entities")
                if ents is not None:
                    if not isinstance(ents, list) or len(ents) != 2:
                        errs.append("%s.entities: 必须是恰好两个实体描述" % p)
                    else:
                        for j, e in enumerate(ents):
                            ep = "%s.entities[%d]" % (p, j)
                            if not isinstance(e, dict):
                                errs.append("%s: 必须是 object" % ep)
                                continue
                            for k in ("entity", "type"):
                                if k not in e:
                                    errs.append("%s.%s: 必填字段缺失" % (ep, k))
                            if e.get("type") not in ENTITY_TYPES:
                                errs.append("%s.type: 未知实体类型 %r" % (ep, e.get("type")))
                            # ★ 组件存在性校验（v1.14.0，2026-11-04 自检抓出的漏洞）：
                            #   本闸原来只校验 entity/type 的**类型**，从不检查
                            #   `component` 指向的零件是否真在配方里。
                            #   于是「配合引用了不存在的零件」一路放行到
                            #   SW 构建阶段才炸，错误现场离根因很远。
                            #   组件集合 = base 的基名 + components 的 name。
                            cname = e.get("component")
                            if cname is not None and cname not in _known_names:
                                errs.append(
                                    "%s.component: 引用了不存在的组件 %r"
                                    "（配方里只有 %s）"
                                    % (ep, cname, sorted(_known_names)[:8]))

    # interference
    inf = recipe.get("interference")
    if isinstance(inf, dict):
        for k in inf:
            if k not in ("treat_coincidence", "scope", "max_volume_mm3"):
                errs.append("recipe.interference.%s: 未知字段" % k)
        if inf.get("scope") not in (None, "selected_components", "all_components"):
            errs.append("recipe.interference.scope: 取值不合法")
    elif inf is not None:
        errs.append("recipe.interference: 必须是 object")

    # policy
    pol = recipe.get("policy")
    if isinstance(pol, dict):
        for k in pol:
            if k not in ("on_mate_failure", "source_policy"):
                errs.append("recipe.policy.%s: 未知字段" % k)
        if pol.get("on_mate_failure") not in (None, "fail", "warn"):
            errs.append("recipe.policy.on_mate_failure: 取值必须是 fail 或 warn")
    elif pol is not None:
        errs.append("recipe.policy: 必须是 object")

    return errs


def _check_origin(origin, path: str, errs: list):
    if origin is None:
        return
    if not isinstance(origin, list) or len(origin) != 3:
        errs.append("%s: 必须是 [x, y, z] 三元数组" % path)
        return
    for v in origin:
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            errs.append("%s: 元素必须是数值" % path)
            break


def selftest() -> int:
    """正反用例（v1.14.0，2026-11-04）。

    背景：技能里 15 个门禁脚本只有 5 个有 selftest，本闸之前没有。
    没有自检的门禁，「能不能拦住错误」是未知的——本轮已实测到闸 126
    的判据本身写错（拿 min(gaps) 判，放过了 X 相距 423mm 的断口）。
    """
    ok = True

    # 正例：最小合法配方
    # ★ 测试数据必须按**真实结构**写（2026-11-04 自检第一轮就栽在这）：
    #   我凭想象写了个只有 components/mates 的配方，结果被"必填字段缺失"拒掉，
    #   自检报"正例失败"——那不是闸错，是测试数据错。
    #   教训同 takeaway：自检用例的期望值要由真实产物反推，不能拍脑袋。
    good = {
        "job_id": "selftest",
        "output_path": "C:/tmp/selftest.SLDASM",
        "base": {"path": "C:/tmp/A.SLDPRT", "origin": [0, 0, 0],
                 "rotation": [0, 0, 0]},
        "components": [
            {"name": "B", "path": "C:/tmp/B.SLDPRT",
             "origin": [100, 0, 0], "rotation": [0, 0, 0], "quantity": 1},
        ],
        "mates": [
            {"type": "concentric",
             "entities": [
                 {"component": "A", "entity": "CYLX:10.00@0,0,0", "type": "FACE"},
                 {"component": "B", "entity": "CYLX:10.00@100,0,0", "type": "FACE"},
             ]},
        ],
        "freeze_during_mates": True,
    }
    errs = validate(good)
    if errs:
        sys.stderr.write("  selftest 正例失败：合法配方被拒 %s\n" % errs[:3])
        ok = False

    # 反例 1：非法配合类型
    bad1 = json.loads(json.dumps(good))
    bad1["mates"][0]["type"] = "welded"          # 不在 MATE_TYPES 里
    if not validate(bad1):
        sys.stderr.write("  selftest 反例1失败：非法配合类型没被检出\n")
        ok = False

    # 反例 2：非法实体类型
    bad2 = json.loads(json.dumps(good))
    bad2["mates"][0]["entities"][0]["type"] = "MAGIC"
    if not validate(bad2):
        sys.stderr.write("  selftest 反例2失败：非法实体类型没被检出\n")
        ok = False

    # 反例 3：配合引用了不存在的组件
    bad3 = json.loads(json.dumps(good))
    bad3["mates"][0]["entities"][1]["component"] = "不存在的件"
    if not validate(bad3):
        sys.stderr.write("  selftest 反例3失败：引用不存在组件没被检出\n")
        ok = False

    # 反例 4：origin 长度不对
    bad4 = json.loads(json.dumps(good))
    bad4["components"][0]["origin"] = [0, 0]
    if not validate(bad4):
        sys.stderr.write("  selftest 反例4失败：origin 长度错误没被检出\n")
        ok = False

    if ok:
        sys.stdout.write("RECIPE_SELFTEST_OK (1 正例 + 4 反例)\n")
        return EXIT_OK
    sys.stdout.write("RECIPE_SELFTEST_FAILED\n")
    return 1


def main(argv: list) -> int:
    if argv and "--selftest" in argv:
        return selftest()
    if not argv:
        sys.stderr.write("用法: validate_recipe.py <vba_recipe.json>\n"
                         "      validate_recipe.py --selftest\n")
        return EXIT_CLI_USAGE
    path = argv[0]
    if not os.path.isfile(path):
        sys.stderr.write("ERROR RECIPE_SCHEMA_INVALID: 文件不存在 %s\n" % path)
        return EXIT_RECIPE_INVALID
    with open(path, "r", encoding="utf-8") as fh:
        recipe = json.load(fh)
    errs = validate(recipe)
    if errs:
        for e in errs:
            sys.stderr.write("  - %s\n" % e)
        sys.stderr.write("ERROR RECIPE_SCHEMA_INVALID: 共 %d 处违规\n" % len(errs))
        return EXIT_RECIPE_INVALID
    sys.stdout.write("RECIPE_OK\n")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
