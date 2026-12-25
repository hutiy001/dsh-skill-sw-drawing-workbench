#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""logio.py — 统一读取 SolidWorks / VBA 产出的文本文件。

为什么需要单独一个模块：

    VBA 的 `Print #f` 写入的是**系统 ANSI 代码页**（中文 Windows = GBK/cp936），
    不是 UTF-8。而 skill 里所有门禁脚本原先都写死 `encoding="utf-8"`，
    结果中文组件名 `立柱-1` 被读成 `����-1`，身份门禁据此判定
    "期望组件 '立柱' 未出现在装配体树名单中"，报出假的
    ASSEMBLY_TREE_MISMATCH —— 装配其实完全正确。

    这不是"日志难看"，而是**门禁假阴性**：真装配体被判成复合体。

顺序很重要：utf-8 优先（英文日志 / 未来若宏改写成 UTF-8），
失败再退 gbk。反过来会把 UTF-8 中文解成乱码却不报错。
"""

from __future__ import annotations

import json
import os
import sys

# argparse 缺参/未知参数时 SystemExit(2)，与 validate_contract.py 的业务错误码
# 2（CONTRACT_SCHEMA_INVALID）撞号。号段纪律只约束业务返回值，管不住 argparse
# 内部的 sys.exit(2)，必须在调用层重映射为专用码 58（盲区 B-SW1 的落地修复）。
EXIT_CLI_USAGE = 58


def read_log_text(path: str) -> str:
    """按 utf-8 → gbk 顺序解码日志，返回文本。"""
    with open(path, "rb") as fh:
        raw = fh.read()
    for enc in ("utf-8-sig", "utf-8", "gbk", "cp936"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    # 兜底：GBK 都解不动说明是混合/损坏文件，替换字符读出来也比抛异常好
    return raw.decode("latin-1", errors="replace")


def read_log_lines(path: str) -> list:
    return read_log_text(path).splitlines()


def parse_cli(parser, argv=None):
    """包装 parser.parse_args()：用法错误退出码 2 → 58（CLI_USAGE）。

    所有带 argparse 的 CLI 脚本必须用本函数取参，不得直接调 parse_args。
    其它 SystemExit（如 --help 的 0）原样放行。
    """
    try:
        return parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code == 2:
            sys.exit(EXIT_CLI_USAGE)
        raise


# ---- 门禁证据文件名（v1.6.3 起的唯一真源）--------------------------------
#
# assemble_report.py 只认这几个名字。历史上调用方各写各的（identity.json /
# mesh.json / interference_gate.json …），结果是**证据明明在、报告却判「缺少
# 报告」整体 FAILED**；而重跑门禁要重连 SolidWorks（每次 20-30s），代价远高于
# 让脚本自己落到规范位置。现在：不传 --report 就自动落盘，传了也不拦。
EVIDENCE_MESH = "mesh_assertions.json"
EVIDENCE_TREE = "assembly_tree.json"
EVIDENCE_INTERFERENCE = "interference.json"
EVIDENCE_MATE_GEOMETRY = "mate_geometry.json"
EVIDENCE_DOF = "dof_probe.json"

# 探针（producer）与门禁（judge）必须分文件。两者都曾默认写
# review/interference.json，但 schema 不同：探针那份没有 status 字段，
# assemble_report 读到它只会说「干涉检查未通过: None」——一个假失败。
EVIDENCE_INTERFERENCE_PROBE = "interference_probe.json"

# 结构取证闸（v1.6.8）。唯一一道防「画错东西」的闸：其余六道验证的都是
# *装配是否自洽*，两个同心光环共轴且能相对转动，在装配层面完全自洽。
EVIDENCE_STRUCTURE = "structure.json"

# 视觉预览（v1.6.9）。渲染本身不判对错，它只保证"有一张能看的图"存在；
# 没有图的交付等于没人看过这张图 —— 而 6204 光环事故正是"没人看"造成的。
EVIDENCE_VISUAL = "visual.json"
PREVIEW_PNG = "preview.png"

# 人工目视签认（v1.7.0）。EVIDENCE_VISUAL 里的 PREVIEW_OK 由渲染器自己写，
# 它证明的是「图生成了且不是白图」，**不证明有人看过**。6204 事故就是在这个
# 缝里漏过去的：四盏灯全绿、用户一秒看出两个同心光环。
# 所以签认单独成文件、单独由人写，并钉住图片的 sha256 —— 图一变签认即失效。
EVIDENCE_VISUAL_REVIEW = "visual_review.json"

# 目视闸的判定结论（v1.7.0）。由 verify_visual.py 产出：它只读签认与图片，
# 复核「签的还是不是现在这张图」。判官与签认工具分文件，是这条链上唯一
# 阻止「自己给自己发合格证」的地方。
EVIDENCE_VISUAL_VERDICT = "visual_verdict.json"

# 整机包络与比例闸（v1.8.2 / B-SW14）：整机装不装得下必装件、零件与整机比例
# 是否自洽。此前没有任何一道闸核对「整机 ≥ 必装件」——机箱装不进 ATX 主板、
# 零件表缺显卡，七道门禁照样全绿。
EVIDENCE_ENVELOPE = "envelope.json"

# 装配散落检测（v1.24.0）：组件 bbox 间隙图连通分量必须 == 1（紧凑成组），
# 装配体总 bbox ≤ envelope.max_bbox_mm（此前该字段是"写了没人读"的哑字段）。
EVIDENCE_SCATTER = "scatter.json"


def review_report_path(contract_path: str, name: str) -> str:
    """把证据报告落到 `<run>/review/<name>`。

    run 目录以**合同**位置为锚（合同恒在 `<run>/cad_job.yaml`）。不能用装配体
    或 STL 路径推导：STL 落在 `<run>/export/`，装配体还可能被 `--out` 指到
    别的运行目录 —— 都会算出一个报告脚本不看的 `review/`。
    """
    run_dir = os.path.dirname(os.path.abspath(contract_path)) or "."
    return os.path.join(run_dir, "review", name)


# ---------------------------------------------------------------------------
# B-SW7 根治（v1.7.2）：判官「缺证据 / 缺依赖」分支也必须落盘诚实状态
# ---------------------------------------------------------------------------
def _iso_now() -> str:
    from datetime import datetime

    return datetime.now().astimezone().isoformat(timespec="seconds")


def write_judge_absent(report_path, status, code, detail,
                      kind="evidence", missing=None):
    """判官在「判不出结论」的分支落盘一份带标记的状态文件（B-SW7 根治）。

    背景（已登记缺陷 B-SW7）：判官以「缺证据」退出时若不写自己的构件文件，
    盘上要么留着上一轮的旧结论（旧证据冒充新结论），要么是空白（下游分不清
    「判官没跑」还是「判官跑了但没证据」）。两种都让 fail-closed 失效。

    本函数让判官在**任何**判不出结论的分支都落一份诚实状态：
      kind="evidence" -> 判官要读的输入证据（日志行 / STL / 装配体）缺失，
                         归一化层（judge_proto）据此判 MISSING；
      kind="tooling"  -> 判官因依赖（pyyaml/trimesh/pywin32）或 SolidWorks
                         打不开而无法运行，归一化层据此判 ERROR。
    `status` 保留判官原有退出码词汇（可追溯）；`judged_at` 给出本次判定时间，
    与证据哈希一起证明这份结论确实来自本次运行，而非陈年旧文件。
    """
    if not report_path:
        return
    payload = {
        "status": status,
        "error_code": code,
        "error_detail": detail,
        "judged_at": _iso_now(),
    }
    if kind == "evidence":
        payload["evidence_missing"] = True
    elif kind == "tooling":
        payload["tooling_missing"] = True
    if missing:
        payload["missing"] = missing
    os.makedirs(os.path.dirname(os.path.abspath(report_path)) or ".", exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
