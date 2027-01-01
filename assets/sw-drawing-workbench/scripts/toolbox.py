#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""toolbox.py — SolidWorks Toolbox GB 标准件库直调（T-1 层）

背景（2026-10-23 真机勘察结论）：

    本机 Toolbox GB 库在 C:\\SOLIDWORKS Data\\browser\\GB（10 大类主件，
    每个主件是配置化零件：六角螺栓/螺母/垫圈/轴承/销/键/挡圈/O 圈/齿轮）。

    关键机制：主件出厂只有 Default/PreviewCfg 两个配置，**规格配置（M8x40 等）
    是惰性生成的**——Toolbox 设置里"生成配置"一次，或用户从 Toolbox 浏览器
    拖一次某规格，主件里才出现对应配置。

    真机实测（v1.4.6 轮证）：未生成规格配置时，AddComponent5 / AddComponents3 /
    AddComponent4 无论传什么配置名**全部静默返回 Nothing**（同会话普通零件
    同款调用成功，ShowConfiguration2 也成功）——这是 Toolbox 的权限拦截，
    不是环境故障，不要往 COM 环境上排查。

    因此 T-1 层只有一条路径：
      · pick 找得到规格配置 → 输出 path@config，装配脚本按 config 直插
        （`build_assembly.py` 的 `components[].config`）
      · 找不到 → 退出码 61，doctor 给出一次性配置生成引导；
        生成后该主件所有规格永久可 API 直调，不再需要人工。

    历史备注：v1.6.3 之前还有第二条 `stage` 路径（复制主件 → AddConfiguration2
    建配置 → 宏驱动尺寸 → 存盘）。它依赖 VBA 宏引擎，而本机 `RunMacro` 恒
    False（见 references/sw2024_api_quirks.md §26），已随宏链路一起移除，
    代码在 `_archive/v1.6.3_vba_path_removed/`。

命令：
    locate                          定位 Toolbox 库根目录
    search --q <中文名/关键词>       检索主件（内置中英映射表）
    pick   --file <sldprt> --spec <规格>   选规格配置，输出 path@config
    doctor                          体检：库在不在、配置生成状态、引导

退出码（号段 59-62、64，58 仍是 CLI_USAGE）：
    59 TOOLBOX_NOT_FOUND            库不存在
    60 TOOLBOX_PART_NOT_FOUND       检索无命中
    61 TOOLBOX_CONFIG_NOT_GENERATED 主件里没有该规格的配置（一次性引导见 doctor）
    62 TOOLBOX_COM_FAILED           SW COM 不可用 / 枚举配置失败
    64 TOOLBOX_BAD_SPEC             规格串非法或超出标准表
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from logio import parse_cli, EXIT_CLI_USAGE  # noqa: E402

EXIT_OK = 0
EXIT_TOOLBOX_NOT_FOUND = 59
EXIT_PART_NOT_FOUND = 60
EXIT_CONFIG_NOT_GENERATED = 61
EXIT_COM_FAILED = 62
EXIT_BAD_SPEC = 64

# Toolbox 库常见位置（按序探测）
TOOLBOX_ROOT_CANDIDATES = [
    r"C:\SOLIDWORKS Data\browser",
    r"C:\ProgramData\SOLIDWORKS\SOLIDWORKS 2024\Toolbox",
    r"C:\ProgramData\SolidWorks\SOLIDWORKS 2024\Toolbox",
    r"D:\SOLIDWORKS Data\browser",
]

# 中文名 → 主件文件名子串（小写）。search 时按子串命中计分。
# 覆盖装配体最高频的 GB 标准件；没命中的关键词回退英文 token 模糊匹配。
CN2PART = {
    "六角螺栓": "hexagon head bolts gb",
    "外六角螺栓": "hexagon head bolts gb",
    "六角头螺栓": "hexagon head bolts gb",
    "全螺纹螺栓": "hexagon head bolts-full thread",
    "细牙螺栓": "hex head bolts-fine pitch",
    "铰制孔螺栓": "hexagon fit bolts",
    "法兰螺栓": "hex flange bolts",
    "双头螺柱": "double end studs bm=1.25d",
    "螺柱": "double end studs",
    "内六角螺钉": "hexagon socket head cap screws",
    "圆柱头螺钉": "hexagon socket head cap screws",
    "沉头螺钉": "hexagon socket countersunk head screws",
    "半圆头螺钉": "hexagon socket button head screws",
    "紧定螺钉": "hexagon socket set screws with cup point",
    "机丝": "cross recessed cheese head screws",
    "十字螺钉": "cross recessed cheese head screws",
    "螺母": "hex nuts, style 1-grades ab",
    "细牙螺母": "hex nuts 1-fine pitch-grades ab",
    "法兰螺母": "hex nuts with flange",
    "平垫": "plain washers-n series-grade a",
    "平垫圈": "plain washers-n series-grade a",
    "弹垫": "single coil spring lock washers",
    "弹簧垫圈": "single coil spring lock washers",
    "挡圈": "circlips for",
    "卡簧": "circlips for",
    "弹性挡圈": "circlips for",
    "深沟球轴承": "deep groove ball bearings",
    "角接触轴承": "angular contact ball bearings",
    "圆锥滚子轴承": "tapered roller bearings",
    "圆柱滚子轴承": "cylindrical roller bearings",
    "推力轴承": "thrust ball bearings",
    "滚针轴承": "needle roller bearings",
    "圆柱销": "parallel pins",
    "圆锥销": "taper pins",
    "开口销": "split pins",
    "销": "parallel pins",
    "平键": "parallel keys",
    "普通平键": "parallel keys",
    "半圆键": "woodruff keys",
    "花键": "spline",
    "o型圈": "o-rings series a",
    "密封圈": "o-rings series",
    "直齿轮": "spur gear_gb",
    "斜齿轮": "helical gear",
    "锥齿轮": "straight bevel gear",
    "齿条": "rack spur",
}

BOOTSTRAP_GUIDE = (
    "Toolbox 规格配置是一次性生成、永久可用的。生成方法（二选一）：\n"
    "  A. 批量生成（推荐）：SolidWorks 菜单 → 工具 → 选项 → 异型孔向导/Toolbox →\n"
    "     点『配置』→ 选 GB 标准 → 勾选需要的零件类别 → 确定生成（几分钟）。\n"
    "  B. 随用随生成：Toolbox 任务窗格把某个规格的件拖进任意装配体一次，\n"
    "     该规格配置即写入主件。\n"
    "生成后重跑 pick 即可全自动直调。"
)




def parse_bolt_spec(spec: str):
    """'M8x40' -> (8.0, 40.0)；解析失败返回 (None, None)。"""
    m = re.match(r"^M(\d+(?:\.\d+)?)[xX×*](\d+(?:\.\d+)?)$", spec.strip())
    if not m:
        return None, None
    return float(m.group(1)), float(m.group(2))


def die(code: str, exit_code: int, detail: str = ""):
    sys.stderr.write(("ERROR %s%s\n" % (code, (": " + detail) if detail else "")))
    sys.exit(exit_code)


def out_json(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=1) + "\n")


# --------------------------------------------------------------------------
# locate
# --------------------------------------------------------------------------
def find_toolbox_root() -> str:
    # 显式覆盖（自检/CI 的 hermetic 夹具用，与 partlib 的 PARTLIB_INDEX_OVERRIDE
    # 同一思路）：只认 <override>/GB 真实存在的情况，且不再回退到本机候选路径，
    # 否则无 SolidWorks 的 CI runner 会走到 TOOLBOX_NOT_FOUND(59) 而不是被测的
    # 主件不存在(60)。
    override = os.environ.get("TOOLBOX_ROOT_OVERRIDE")
    if override:
        gb = os.path.join(override, "GB")
        return override if os.path.isdir(gb) else ""
    for cand in TOOLBOX_ROOT_CANDIDATES:
        gb = os.path.join(cand, "GB")
        if os.path.isdir(gb):
            return cand
    return ""


def cmd_locate(args):
    root = find_toolbox_root()
    if not root:
        die("TOOLBOX_NOT_FOUND", EXIT_TOOLBOX_NOT_FOUND,
            "候选路径均不存在: %s" % "; ".join(TOOLBOX_ROOT_CANDIDATES))
    out_json({"toolbox_root": root, "gb_dir": os.path.join(root, "GB"),
              "standard": "GB"})
    return EXIT_OK


# --------------------------------------------------------------------------
# search —— 索引 + 中文映射
# --------------------------------------------------------------------------
def index_parts(root: str) -> list:
    """扫描 GB 目录下全部 .sldprt 主件，返回 [{path, rel, folder_en, name_lc}]"""
    gb = os.path.join(root, "GB")
    results = []
    for dirpath, _dirnames, filenames in os.walk(gb):
        for fn in filenames:
            if not fn.lower().endswith(".sldprt"):
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, gb).replace("\\", "/")
            results.append({
                "path": full,
                "rel": rel,
                "folder_en": os.path.dirname(rel).lower(),
                "name_lc": fn.lower(),
            })
    return results


def score_part(p: dict, tokens: list, mapped_substr: str) -> int:
    s = 0
    if mapped_substr and mapped_substr in p["name_lc"]:
        s += 100
    for t in tokens:
        tl = t.lower()
        if tl in p["name_lc"]:
            s += 20
        if tl in p["folder_en"]:
            s += 8
    return s


def cmd_search(args):
    root = find_toolbox_root()
    if not root:
        die("TOOLBOX_NOT_FOUND", EXIT_TOOLBOX_NOT_FOUND)
    parts = index_parts(root)
    if not parts:
        die("TOOLBOX_PART_NOT_FOUND", EXIT_PART_NOT_FOUND, "GB 目录下没有 .sldprt")
    q = args.q.strip()
    ql = q.lower()
    # 中文映射：按最长关键词优先
    mapped = ""
    for kw in sorted(CN2PART, key=len, reverse=True):
        if kw in ql:
            mapped = CN2PART[kw]
            break
    # 英文 token 切词（去冠词）
    tokens = [t for t in re.split(r"[\s,，/]+", q) if t]
    scored = []
    for p in parts:
        s = score_part(p, tokens, mapped)
        if s > 0:
            scored.append((s, p))
    scored.sort(key=lambda x: (-x[0], x[1]["rel"]))
    if not scored:
        die("TOOLBOX_PART_NOT_FOUND", EXIT_PART_NOT_FOUND,
            "关键词无命中: %s（映射=%s）" % (q, mapped or "无"))
    hits = [dict(rel=p["rel"], path=p["path"], score=s) for s, p in scored[: args.limit]]
    out_json({"query": q, "mapped": mapped, "total_indexed": len(parts), "hits": hits})
    return EXIT_OK


# --------------------------------------------------------------------------
# pick —— 规格配置匹配（COM 枚举）
# --------------------------------------------------------------------------
def parse_spec_tokens(spec: str) -> list:
    """'M8x40' → ['M8','40']；'6204' → ['6204']；'8x7x36' → ['8','7','36']"""
    s = spec.strip().upper().replace("×", "X").replace("*", "X")
    tokens = []
    for m in re.finditer(r"M\d+(?:\.\d+)?|\d+(?:\.\d+)?", s):
        tokens.append(m.group(0))
    return tokens


def token_regex(tok: str):
    """数字 token 用词边界匹配，避免 8 撞上 80。"""
    if re.match(r"^M\d", tok):
        return re.compile(re.escape(tok) + r"(?![\d.])")
    return re.compile(r"(?<![\d.])" + re.escape(tok) + r"(?![\d.])")


def connect_sw():
    try:
        import win32com.client
        import pythoncom
        sw = win32com.client.Dispatch("SLDWORKS.Application")
        return sw
    except Exception as exc:
        die("TOOLBOX_COM_FAILED", EXIT_COM_FAILED,
            "连接 SolidWorks 失败: %s（先跑 sw_native.py --probe）" % exc)


def grab(obj, name):
    """COM 属性/方法双兼容取值（同一成员在不同文档对象上一个要()一个不要）。"""
    v = getattr(obj, name)
    if callable(v):
        try:
            return v()
        except Exception:
            return v
    return v


def doc_title(doc):
    try:
        return grab(doc, "GetTitle")
    except Exception:
        try:
            return grab(doc, "Title")
        except Exception:
            return ""


def close_doc(sw, doc):
    try:
        t = doc_title(doc)
        if t:
            sw.CloseDoc(t)
    except Exception:
        pass


def list_configs(sw, part_path: str) -> list:
    """只读打开主件，枚举配置名。返回 (configs, err_msg)。"""
    if not os.path.exists(part_path):
        return [], "文件不存在: %s" % part_path
    sw = connect_sw()
    try:
        import pythoncom
        import win32com.client
        errs = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        warns = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        doc = sw.OpenDoc6(part_path, 1, 1, "", errs, warns)  # 1=part, 1=readonly
        if doc is None:
            return [], "OpenDoc6 失败 err=%s" % errs.value
        names = grab(doc, "GetConfigurationNames") or []
        names = [str(n) for n in names]
        close_doc(sw, doc)
        return names, ""
    except Exception as exc:
        return [], "COM 异常: %s" % exc


def match_config(names: list, spec_tokens: list) -> tuple:
    """在配置名里找规格。返回 (best_name, candidates)。

    匹配规则（宽松但防误撞）：
      · 全部 token 词边界命中 → 得分 = 命中数*10 - 名长（优先短名）
      · 只做全命中，不做部分命中（M8 不许撞 M10）
    Default/PreviewCfg 永不参与。
    """
    cands = []
    for n in names:
        if n in ("Default", "PreviewCfg"):
            continue
        nu = n.upper()
        if all(token_regex(t).search(nu) for t in spec_tokens):
            cands.append(n)
    if not cands:
        return "", cands
    cands.sort(key=lambda n: len(n))
    return cands[0], cands


def cmd_pick(args):
    root = find_toolbox_root()
    if not root:
        die("TOOLBOX_NOT_FOUND", EXIT_TOOLBOX_NOT_FOUND)
    part = os.path.abspath(args.file)
    if not os.path.exists(part):
        die("TOOLBOX_PART_NOT_FOUND", EXIT_PART_NOT_FOUND, part)
    spec_tokens = parse_spec_tokens(args.spec)
    if not spec_tokens:
        die("TOOLBOX_PART_NOT_FOUND", EXIT_PART_NOT_FOUND,
            "spec 解析不出规格 token: %r" % args.spec)
    names, err = list_configs(connect_sw(), part)
    if err:
        die("TOOLBOX_COM_FAILED", EXIT_COM_FAILED, err)
    usable = [n for n in names if n not in ("Default", "PreviewCfg")]
    best, cands = match_config(names, spec_tokens)
    result = {
        "file": part,
        "spec": args.spec,
        "spec_tokens": spec_tokens,
        "config_total": len(names),
        "config_usable": len(usable),
        "matched_config": best,
        "candidates": cands[:8],
        "insert_ref": ("%s@%s" % (part, best)) if best else "",
    }
    if not best:
        result["bootstrap"] = BOOTSTRAP_GUIDE
        out_json(result)
        die("TOOLBOX_CONFIG_NOT_GENERATED", EXIT_CONFIG_NOT_GENERATED,
            "主件只有 %d 个可用配置（Default/PreviewCfg 不算），规格 %r 未生成。%s"
            % (len(usable), args.spec, BOOTSTRAP_GUIDE.splitlines()[0]))
    out_json(result)
    return EXIT_OK


def cmd_doctor(args):
    root = find_toolbox_root()
    info = {"toolbox_root": root or None, "gb_dir": None,
            "categories": 0, "parts": 0, "sample_config_status": None}
    if not root:
        out_json(info)
        die("TOOLBOX_NOT_FOUND", EXIT_TOOLBOX_NOT_FOUND)
    gb = os.path.join(root, "GB")
    info["gb_dir"] = gb
    parts = index_parts(root)
    info["parts"] = len(parts)
    info["categories"] = len(set(p["rel"].split("/")[0] for p in parts))
    # 抽查一个高频主件的配置生成状态
    probes = [p for p in parts if "hexagon head bolts gb" in p["name_lc"]]
    probes += [p for p in parts if "deep groove ball bearings" in p["name_lc"]]
    if probes:
        names, err = list_configs(connect_sw(), probes[0]["path"])
        if err:
            info["sample_config_status"] = {"file": probes[0]["rel"], "error": err}
        else:
            usable = [n for n in names if n not in ("Default", "PreviewCfg")]
            info["sample_config_status"] = {
                "file": probes[0]["rel"],
                "config_total": len(names),
                "config_usable": len(usable),
                "generated": len(usable) > 0,
                "note": "已生成规格配置，T-1 全自动可用" if usable
                        else "只有 Default/PreviewCfg：规格配置未生成，pick 将退 61",
            }
    out_json(info)
    return EXIT_OK


# --------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="SolidWorks Toolbox GB 标准件库直调")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("locate", help="定位 Toolbox 库根目录")
    sp = sub.add_parser("search", help="检索主件")
    sp.add_argument("--q", required=True, help="中文名或英文关键词")
    sp.add_argument("--limit", type=int, default=8)
    pp = sub.add_parser("pick", help="选规格配置")
    pp.add_argument("--file", required=True, help="主件 .sldprt 路径")
    pp.add_argument("--spec", required=True, help="规格，如 M8x40 / 6204 / 8x7x36")
    sub.add_parser("doctor", help="体检 + 配置生成状态")
    args = parse_cli(ap, argv)
    if args.cmd == "locate":
        return cmd_locate(args)
    if args.cmd == "search":
        return cmd_search(args)
    if args.cmd == "pick":
        return cmd_pick(args)
    if args.cmd == "doctor":
        return cmd_doctor(args)
    ap.print_usage(sys.stderr)
    return EXIT_CLI_USAGE


if __name__ == "__main__":
    sys.exit(main())
