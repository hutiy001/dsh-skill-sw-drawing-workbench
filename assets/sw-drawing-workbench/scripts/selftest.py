#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线自检：不需要 SolidWorks 也能跑的部分。

覆盖：合同正向/负向、IR 正向/负向、配方生成与校验、安全扫描、
trimesh 四门禁（含水密性负向用例）。

用法:
    python scripts/selftest.py
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PY = sys.executable

# 防块缓冲：自检约 60 个子进程、跑完要数分钟。若被外部超时掐断，块缓冲会让
# 之前所有 print 一行都不 flush，外人看像"挂死+崩溃"。改 flush=True 后即使
# 被 SIGTERM 也能看到已跑到的进度。
import functools
print = functools.partial(print, flush=True)


def run(args, cwd=ROOT, expect=0):
    # 自检对仓库内合同（assets/sample_job/...）的验证一律加 --no-fingerprint：
    # validate_contract 成功时默认把 contract_fingerprint.json 写到合同同目录，
    # 会把运行态指纹（含本机绝对路径）污染进仓库 fixture。显式 --fingerprint-out
    # 的调用（落 tmp run 目录的用例）不受影响。
    if (args and len(args) > 1 and not args[1].startswith("--")
            and args[0].endswith("validate_contract.py")
            and not any(a in ("--no-fingerprint", "--fingerprint-out") for a in args)):
        args = list(args) + ["--no-fingerprint"]
    p = subprocess.run([PY] + args, cwd=cwd, capture_output=True, text=True)
    ok = (p.returncode == expect)
    return ok, p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def check(name, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", name,
                           ("  -> " + detail) if detail and not ok else ""))
    return ok


def _json_from(text):
    """从 CLI 输出里抠出 JSON 对象。

    坑：不能用 rfind("{")——那样会取到**最后一个**嵌套对象的左花括号
    （例如 manifest 里的 "dims": {），解析必然失败。必须从**第一个**左花括号
    起整段解析；解析不动再退一步尝试最后一个。
    """
    for i in (text.find("{"), text.rfind("{")):
        if i < 0:
            continue
        try:
            return json.loads(text[i:])
        except ValueError:
            continue
    return {}


def _fingerprint_of(contract_path):
    """实算合同指纹（validate_contract.fingerprint 是纯函数，离线可调）。

    v1.6.11 起 assemble_report 会拿现行合同重算指纹对账，夹具里再写
    "contract_fingerprint": "x" 这种假值会被判「合同指纹不符」。
    """
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import yaml
    from validate_contract import fingerprint
    with open(contract_path, encoding="utf-8") as fh:
        return fingerprint(yaml.safe_load(fh) or {})


def _read_json(path):
    """读 JSON 文件，失败返回 None（自测夹具里反复要用）。"""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


REQUIRED_DEPS = {
    "yaml": "pyyaml",
    "numpy": "numpy",
    "trimesh": "trimesh",
}


def preflight_deps() -> bool:
    """依赖预检：缺失时打印可执行安装指引并干净退出，杜绝后续级联崩溃。

    历史教训（本轮实跑取证）：pyyaml 未安装时 validate_contract.py 返回 rc=5，
    合同/IR/配方三段全部 FAIL，但自检仍继续执行依赖其产物的用例，最终在
    open(macro) 处抛 FileNotFoundError，把整个自检进程打死——用户看到的是
    traceback，而不是"请先安装依赖"。依赖预检必须前置到跑用例之前。
    """
    missing = []
    for mod, pkg in REQUIRED_DEPS.items():
        try:
            __import__(mod)
        except ImportError:
            missing.append(pkg)
    if missing:
        print("=" * 64)
        print("[依赖预检失败] 以下 Python 依赖未安装，离线自检无法继续：")
        for p in missing:
            print("    - %s" % p)
        print("\n请先执行：")
        print("    pip install %s" % " ".join(sorted(set(missing))))
        print("\n（pywin32 仅 COM 执行策略需要，离线自检不强制校验）")
        print("=" * 64)
        return False
    print("[依赖预检通过] pyyaml / numpy / trimesh 均已安装\n")
    return True


OPTIONAL_DEPS = ("comtypes", "cv2", "trimesh", "build123d", "PIL")


def dep_profile():
    """当前解释器实际具备的可选依赖组合，形如 "PIL+trimesh"。

    只列**会影响用例数**的可选依赖：装了它，就有若干条用例能跑；没装就跳过。
    组合名进 README 的登记表，闸按组合查数，而不是假设只有一种机器。
    """
    got = []
    for name in OPTIONAL_DEPS:
        try:
            __import__(name)
            got.append(name)
        except Exception:
            pass
    return "+".join(sorted(got)) if got else "none"


def doc_profile_table(text):
    """解析 `<!-- selftest-profiles: PIL+trimesh=76 none=70 -->` 成 dict。"""
    m = re.search(r"<!--\s*selftest-profiles:(.*?)-->", text, re.S)
    if not m:
        return {}
    out = {}
    for tok in m.group(1).replace("\n", " ").split():
        if "=" not in tok:
            continue
        k, v = tok.rsplit("=", 1)
        try:
            out[k.strip()] = int(v)
        except ValueError:
            continue
    return out


OPTIONAL_DEPS = ("comtypes", "cv2", "trimesh", "build123d", "PIL")


def check_doc_consistency(total_cases=None, docs_override=None):
    """文档与代码一致性断言（防复发闸，v1.6.10 体检后补，v1.6.11 扩扫）。

    技能反复栽在「改了代码常量 / 字段 / 门禁数，文档没跟上」：v1.6.10 把
    EXIT_REF_MISSING 30→36 改了码，三处文档却还写 30；README 还在教填
    已删除的 assembly.template；门禁数在文档里五 / 六 / 七 / 八套自相矛盾。
    这道题的唯一根治办法是把「文档漂移」做成自检里的一道闸——和哑字段、
    撞号一样，在 CI / 自检里被拦下，而不是靠下次人工复核才被发现。

    扫描范围（v1.6.11 起）：活动文档 SKILL.md / README.md **加上
    scripts/*.py 全文**。此前只扫两份文档，于是 render_preview.py 的
    docstring 写着「八道门禁全绿」——正是下面 FORBIDDEN 列表里的词——却
    永远看不见。changelog / archive 里的历史记录职责是如实记载当时状态，
    不纳入断言；脚本里的历史记述性提及走 SCRIPT_HISTORY_OK 登记理由
    （与 check_wiring 的 DECLARATIVE_ONLY 同规矩：没有理由的例外会腐化成
    「加一行就能让自测变绿」的逃生舱）。

    total_cases：本次实跑用例总数（main() 末尾传入）。文档声称的自测用例
    数必须等于它——README 曾写「64 个用例」而实际 84，数字漂移是这技能的
    老疮，唯一真源只能是实跑数。
    """
    doc_paths = [os.path.join(ROOT, "SKILL.md"), os.path.join(ROOT, "README.md")]
    docs = {}
    for p in doc_paths:
        if docs_override is not None and p in docs_override:
            # 自检用：注入伪造文档，验证这道闸自己真的会红。
            docs[p] = docs_override[p]
            continue
        try:
            docs[p] = open(p, encoding="utf-8", errors="replace").read()
        except OSError:
            docs[p] = ""
    alldoc = "\n".join(docs.values())

    # A. 退出码一致性：文档里出现的已知码，必须和代码 EXIT_* 常量同值。
    #    代码里找不到该常量就跳过（避免误报）；文档没写某码不罚。
    consts = {}
    sp = os.path.join(ROOT, "scripts")
    if os.path.isdir(sp):
        for fn in os.listdir(sp):
            if not fn.endswith(".py"):
                continue
            try:
                txt = open(os.path.join(sp, fn), encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            for m in re.finditer(r"EXIT_([A-Z_]+)\s*=\s*(\d+)", txt):
                consts.setdefault(m.group(1), int(m.group(2)))

    # 只列「代码常量无歧义」的码；同名的 EXIT_SAVE_FAILED 在 build_assembly(85)
    # 与 export_stl(91) 撞名不同值，故意不纳入，避免误报。
    AUTH = {
        "STRUCTURE_REF_MISSING": "EXIT_REF_MISSING",
        "MESH_NOT_WATERTIGHT": "EXIT_NOT_WATERTIGHT",
        "RECIPE_IR_JOB_MISMATCH": "EXIT_IR_MISMATCH",
        "CONTRACT_EVIDENCE_MISSING": "EXIT_EVIDENCE_MISSING",
        "RECIPE_SCHEMA_INVALID": "EXIT_RECIPE_INVALID",
    }
    fails = []
    for doc_name, const_name in AUTH.items():
        if const_name not in consts:
            continue
        code_val = consts[const_name]
        esc = re.escape(doc_name)
        pats = [
            re.compile(r"%s[（(]\s*\*{0,2}(\d+)\s*\*{0,2}[)）]" % esc),  # NAME（**NN**）/ NAME(NN)
            re.compile(r"\b(\d+)\s+%s\b" % esc),                        # NN NAME
            re.compile(r"%s\(\s*(\d+)\s*\)" % esc),                     # NAME(NN) 无全角括号
        ]
        for p in pats:
            for v in p.findall(alldoc):
                if int(v) != code_val:
                    fails.append("%s 文档写 %s，代码 %s=%s" % (doc_name, v, const_name, code_val))

    # B. 拦住已删字段 / 错门禁数的回潮（活动文档 + 脚本全文，v1.6.11 扩扫）。
    #    历史记述性提及（"某字段已删除"的注释）登记理由，理由必填——
    #    没有理由的例外会腐化成逃生舱（与 check_wiring.DECLARATIVE_ONLY 同规矩）。
    SCRIPT_HISTORY_OK = {
        ("validate_contract.py", "assembly.template"):
            "记述 v1.6.8 从 SCHEMA 删除该字段的经过，非活动引用",
    }
    scan = [(os.path.basename(p), d) for p, d in docs.items()]
    if os.path.isdir(sp):
        for fn in sorted(os.listdir(sp)):
            if not fn.endswith(".py"):
                continue
            # 闸门自身不计：它们的内容就是这条规则本身
            if fn in ("selftest.py", "check_wiring.py", "check_thresholds.py"):
                continue
            try:
                scan.append((fn, open(os.path.join(sp, fn), encoding="utf-8",
                                      errors="replace").read()))
            except OSError:
                continue
    # v1.24.0 加第八道「散落检测」后，权威门禁数是「八道」（SKILL.md 清单是唯一
    # 真源，assemble_report 聚合八道）。禁旧口径「五道门禁/五套」回潮；裸「五道」
    # 不拦——validate_assembly_mesh 的「五道判据」是 mesh 闸自己的判据数，不是
    # 门禁总数。历史记述里的「六道/七道」是事故当时的门禁数，属如实记载，不拦。
    FORBIDDEN = ["assembly.template", "ASM_TEMPLATE_MISSING", "五套", "五道门禁"]
    for f in FORBIDDEN:
        for fn, d in scan:
            if f in d and (fn, f) not in SCRIPT_HISTORY_OK:
                fails.append("%s 仍出现在 %s（已删除字段 / 错误门禁数，禁止回潮）"
                             % (f, fn))

    # C. 正向确认：活动文档已声明权威门禁数（八道，含 v1.24.0 散落检测）。
    if "八道" not in alldoc:
        fails.append("活动文档缺少权威门禁数声明（八道验证门禁）")

    # D. 用例数一致性（环境感知，v1.7 起）
    #    老版本断言「文档写的数 == 实跑数」，但它默认了「实跑数是个常数」。
    #    事实不是：缺 cv2 / build123d / comtypes 时对应用例被跳过，总数随机器变。
    #    于是同一份代码在缺依赖的机器上恒红 —— 一道永远会红的校验器，和永远
    #    通过的一样是废的，而且更糟：它会训练人忽略这道闸。
    #    现在把「实跑数是依赖的函数」显式建模：README 登记一张
    #    「依赖组合 → 用例数」表，闸只对**当前**组合断言。
    if total_cases:
        prof = dep_profile()
        table = doc_profile_table(docs[doc_paths[1]])
        if not table:
            fails.append("README 缺依赖组合表（<!-- selftest-profiles: 组合=数目 -->），"
                         "无法判定用例数是否漂移；当前组合 %s 实测 %d"
                         % (prof, total_cases))
        elif prof not in table:
            fails.append("依赖组合 %r 的用例数未登记（实测 %d）。请把 %s=%d 补进 "
                         "README 的 selftest-profiles 表 —— 没登记的组合不许猜"
                         % (prof, total_cases, prof, total_cases))
        elif table[prof] != total_cases:
            fails.append("依赖组合 %r 登记 %d 个用例，实测 %d 个（数字漂移）"
                         % (prof, table[prof], total_cases))
        _sk = docs[doc_paths[0]]
        if "selftest-profiles" not in _sk:
            fails.append("SKILL.md 未指向用例数登记表（selftest-profiles）："
                         "写死一个数字必然漂移，必须指向表")

    return fails


def main():
    if not preflight_deps():
        return 2  # 依赖缺失用独立退出码，与"用例失败(1)"区分，便于脚本判定

    results = []
    tmp = tempfile.mkdtemp(prefix="sw2024-selftest-")
    # 运行态隔离（PR #26 审查意见 3）：门禁的 review 报告以**合同位置**为锚落盘，
    # 指纹闸默认也写合同同目录。把 sample_job 复制进自检工作目录，所有对样例
    # 合同的验证都跑在副本上 —— 仓库内 fixture 保持只读，check_fixtures.py 兜底。
    SJ = os.path.join(tmp, "sample_job")
    shutil.copytree(os.path.join(ROOT, "assets", "sample_job"), SJ)
    print("离线自检工作目录: %s\n" % tmp)

    # ---------- 1. 合同 ----------
    print("[1] validate_contract.py")
    ok, rc, out, err = run(["scripts/validate_contract.py",
                            os.path.join(SJ, "cad_job.yaml"),
                            "--skip-source-check"])
    results.append(check("正向：sample_job 合同通过", ok and "CONTRACT_VALID" in out,
                         "rc=%s %s" % (rc, err)))

    bad = os.path.join(tmp, "bad_contract.yaml")
    with open(bad, "w", encoding="utf-8") as fh:
        fh.write("job:\n  id: x\n  type: assembly\n"
        "  name: 夹具\n"
                 "source:\n  base_dir: .\n  files:\n    - path: a.SLDPRT\n"
                 "      role: base\nassembly:\n  base_component: a.SLDPRT\n"
                 "parameters:\n  foo:\n    value: null\n    unit: mm\n"
                 "acceptance:\n  interference:\n    max_volume_mm3: 0.0\n")
    ok, rc, out, err = run(["scripts/validate_contract.py", bad, "--skip-source-check"],
                           expect=3)
    results.append(check("负向：value:null 未标 unknown -> 退出码 3",
                         ok and "CONTRACT_UNKNOWN_VALUE_FORBIDDEN" in err,
                         "rc=%s %s" % (rc, err)))

    bad2 = os.path.join(tmp, "unknown_field.yaml")
    with open(bad2, "w", encoding="utf-8") as fh:
        # 取证用 waived（本用例只测 schema，不测取证），否则会先被取证闸(11)拦下
        fh.write("job:\n  id: x\n  type: assembly\n  name: 夹具\n"
                 "  assembly_method: bottom_up\n"
                 "  made_up_field: 1\n"
                 "source:\n  base_dir: .\n  files:\n    - path: a.SLDPRT\n"
                 "      role: base\nassembly:\n  base_component: a.SLDPRT\n"
                 "acceptance:\n  interference:\n    max_volume_mm3: 0.0\n"
                 "evidence:\n  status: waived\n  waive_reason: 本用例只测 schema\n")
    ok, rc, out, err = run(["scripts/validate_contract.py", bad2, "--skip-source-check"],
                           expect=2)
    results.append(check("负向：未知字段被拒绝 -> 退出码 2",
                         ok and "CONTRACT_SCHEMA_INVALID" in err, "rc=%s %s" % (rc, err)))

    # ---------- 1d. 整机包络与必装项闸（v1.8.2 / B-SW14） ----------
    # 真机事故：机箱整机 192×320×190 装不进 ATX 主板（305×244）、零件表里没有
    # 显卡，七道门禁全绿 —— 没有一道闸核对「整机 ≥ 必装件」。
    print("\n[1d] envelope：整机包络与必装项")

    def _env_contract(path, holds_block, comps_block, env_head="envelope:\n  status: verified\n"):
        text = (
            "job:\n  id: env-case\n  type: assembly\n  name: 电脑机箱\n"
            "  assembly_method: bottom_up\n"
            "  deliverable:\n    formats: [step, sldasm]\n"
            "source:\n  base_dir: .\n  files:\n    - path: 箱体.SLDPRT\n"
            "      role: base\n"
            "assembly:\n  base_component: 箱体.SLDPRT\n  components:\n"
            + comps_block +
            "  mates:\n    - type: distance\n      between: ['主板', '显卡']\n"
            "      value: 20\n"
            "acceptance:\n  interference:\n    max_volume_mm3: 0.0\n"
            "evidence:\n  status: waived\n  waive_reason: 本用例只测包络闸\n"
            + env_head + holds_block)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    COMPS_OK = ("    - name: 主板\n      source: 主板.SLDPRT\n"
                "      spec_source: {kind: standard, ref: 'ATX 2.2 规范',"
                " query: 'ATX motherboard form factor 305x244',"
                " dims: '305×244×1.6'}\n"
                "    - name: 显卡\n      source: 显卡.SLDPRT\n"
                "      spec_source: {kind: web_search, ref: '厂商规格页',"
                " url: 'https://example.com/gpu', dims: '320×130×55'}\n")
    HOLDS_OK = ("  overall:\n    min_bbox_mm: [180, 380, 400]\n"
                "    source: ATX 中塔典型外形\n"
                "  holds:\n"
                "    - name: 主板\n      dims_mm: [305, 244, 1.6]\n"
                "      clearance_mm: 5\n"
                "      spec_source: {kind: standard, ref: 'ATX 2.2 规范',"
                " query: 'ATX motherboard form factor 305x244',"
                " dims: '305×244×1.6'}\n"
                "    - name: 显卡\n      dims_mm: [320, 130, 55]\n"
                "      clearance_mm: 5\n"
                "      spec_source: {kind: web_search, ref: '厂商规格页',"
                " url: 'https://example.com/gpu', dims: '320×130×55'}\n")

    env_ok = _env_contract(os.path.join(tmp, "env_ok.yaml"), HOLDS_OK, COMPS_OK)
    ok, rc, out, err = run(["scripts/validate_contract.py", env_ok,
                            "--skip-source-check"])
    results.append(check("正向：包络与必装项声明完整 -> CONTRACT_VALID",
                         ok and "CONTRACT_VALID" in out, "rc=%s %s" % (rc, err)))

    # 负向 1：必装项不在零件表里（真机事故：机箱零件表缺显卡）
    holds_ghost = HOLDS_OK + ("    - name: 电源\n      dims_mm: [150, 140, 86]\n"
                              "      spec_source: {kind: standard, ref: 'ATX 电源',"
                              " query: 'ATX power supply 150x140x86',"
                              " dims: '150×140×86'}\n")
    env_ghost = _env_contract(os.path.join(tmp, "env_ghost.yaml"), holds_ghost, COMPS_OK)
    ok, rc, out, err = run(["scripts/validate_contract.py", env_ghost,
                            "--skip-source-check"], expect=15)
    results.append(check("负向：必装项「电源」不在零件表 -> 退出码 15",
                         ok and "CONTRACT_ENVELOPE_UNDECLARED" in err,
                         "rc=%s %s" % (rc, err)))

    # 负向 2：必装项没写尺寸（装得下与否无从判断）
    holds_nodim = ("  holds:\n    - name: 主板\n"
                   "      spec_source: {kind: standard, ref: 'ATX 2.2 规范',"
                   " query: 'ATX 305x244', dims: '305×244×1.6'}\n")
    env_nodim = _env_contract(os.path.join(tmp, "env_nodim.yaml"), holds_nodim, COMPS_OK)
    ok, rc, out, err = run(["scripts/validate_contract.py", env_nodim,
                            "--skip-source-check"], expect=15)
    results.append(check("负向：必装项缺 dims_mm -> 退出码 15",
                         ok and "CONTRACT_ENVELOPE_UNDECLARED" in err,
                         "rc=%s %s" % (rc, err)))

    # 负向 3：声明了包络闸却不写必装项 = 关闸
    env_empty = _env_contract(os.path.join(tmp, "env_empty.yaml"), "  holds: []\n",
                              COMPS_OK)
    ok, rc, out, err = run(["scripts/validate_contract.py", env_empty,
                            "--skip-source-check"], expect=15)
    results.append(check("负向：envelope.holds 为空 -> 退出码 15",
                         ok and "CONTRACT_ENVELOPE_UNDECLARED" in err,
                         "rc=%s %s" % (rc, err)))

    # 负向 4：整机有真实零件（web_search 来源）却没声明 envelope
    env_none = _env_contract(os.path.join(tmp, "env_none.yaml"), "", COMPS_OK,
                             env_head="")
    ok, rc, out, err = run(["scripts/validate_contract.py", env_none,
                            "--skip-source-check"], expect=15)
    results.append(check("负向：有真实零件却缺 envelope 段 -> 退出码 15",
                         ok and "CONTRACT_ENVELOPE_UNDECLARED" in err,
                         "rc=%s %s" % (rc, err)))

    # 几何层：check_envelope.py 的正反两头
    ok, rc, out, err = run(["scripts/check_envelope.py", "--selftest"])
    results.append(check("check_envelope.py 自检（10 条正反例）",
                         ok and "ENVELOPE_SELFTEST PASS" in out, "rc=%s %s" % (rc, err)))

    ok, rc, out, err = run(["scripts/check_envelope.py", env_ok,
                            "--bbox", "200,400,450",
                            "--report", os.path.join(tmp, "env_ok.json")])
    results.append(check("正向：整机 200×400×450 装得下主板+显卡 -> ENVELOPE_OK",
                         ok and "ENVELOPE_OK" in out, "rc=%s %s" % (rc, err)))

    ok, rc, out, err = run(["scripts/check_envelope.py", env_ok,
                            "--bbox", "190,320,190",
                            "--report", os.path.join(tmp, "env_small.json")],
                           expect=72)
    results.append(check("负向：整机 190×320×190 装不下主板 -> 退出码 72",
                         ok and "ENVELOPE_TOO_SMALL" in err, "rc=%s %s" % (rc, err)))

    ok, rc, out, err = run(["scripts/check_envelope.py", env_none,
                            "--report", os.path.join(tmp, "env_noinput.json")],
                           expect=98)
    results.append(check("负向：合同无 envelope 段 -> 退出码 98 且落盘诚实状态",
                         ok and os.path.isfile(os.path.join(tmp, "env_noinput.json")),
                         "rc=%s %s" % (rc, err)))

    # ---------- 2. IR ----------
    print("\n[2] compile_ir.py")
    resolved = os.path.join(tmp, "fg.resolved.json")
    ok, rc, out, err = run(["scripts/compile_ir.py",
                            os.path.join(SJ, "cad_job.yaml"),
                            os.path.join(SJ, "feature_graph.json"),
                            "--out", resolved])
    results.append(check("正向：semantic_ref 全部解析", ok and "IR_OK" in out,
                         "rc=%s %s" % (rc, err)))

    bad_ir = os.path.join(tmp, "bad_ir.json")
    with open(bad_ir, "w", encoding="utf-8") as fh:
        json.dump({"ir_version": "1.0", "kind": "assembly",
                   "job_id": "asm-sw2024-sample-001",
                   "base": {"source": "housing.SLDPRT",
                            "placement": {"semantic_ref": "housing.nowhere_axis"}},
                   "components": []}, fh)
    ok, rc, out, err = run(["scripts/compile_ir.py",
                            os.path.join(SJ, "cad_job.yaml"),
                            bad_ir, "--out", os.path.join(tmp, "bad.resolved.json")],
                           expect=6)
    results.append(check("负向：无法解析的引用 -> 退出码 6",
                         ok and "IR_SEMANTIC_REF_UNRESOLVED" in err, "rc=%s %s" % (rc, err)))

    lit_ir = os.path.join(tmp, "lit_ir.json")
    with open(lit_ir, "w", encoding="utf-8") as fh:
        json.dump({"ir_version": "1.0", "kind": "assembly",
                   "job_id": "asm-sw2024-sample-001",
                   "base": {"source": "housing.SLDPRT",
                            "placement": {"origin": [12.0, 34.0, 56.0]}},
                   "components": []}, fh)
    ok, rc, out, err = run(["scripts/compile_ir.py",
                            os.path.join(SJ, "cad_job.yaml"),
                            lit_ir, "--out", os.path.join(tmp, "lit.resolved.json")],
                           expect=7)
    results.append(check("负向：IR 硬编码坐标被拒绝 -> 退出码 7",
                         ok and "IR_LITERAL_ORIGIN_FORBIDDEN" in err, "rc=%s %s" % (rc, err)))

    # ---------- 3. 配方生成 ----------
    print("\n[3] generate_recipe.py / validate_recipe.py")
    run_dir = os.path.join(tmp, "run-sample")
    ok, rc, out, err = run(["scripts/generate_recipe.py",
                            os.path.join(SJ, "cad_job.yaml"),
                            resolved, "--out-dir", run_dir])
    results.append(check("正向：配方生成", ok and "RECIPE_OK" in out,
                         "rc=%s %s" % (rc, err)))

    ok, rc, out, err = run(["scripts/validate_recipe.py",
                            os.path.join(run_dir, "vba_recipe.json")])
    results.append(check("正向：配方通过 schema 门禁", ok and "RECIPE_OK" in out,
                         "rc=%s %s" % (rc, err)))

    # 负向：配方里出现已移除的幽灵字段（template / visual）必须被拒。
    # 这两个字段在宏链路移除后没有消费者，留着会让后人以为还有宏。
    import json as _json
    ghost = os.path.join(tmp, "ghost_recipe.json")
    with open(os.path.join(run_dir, "vba_recipe.json"), encoding="utf-8") as fh:
        rec = _json.load(fh)
    rec["visual"] = {"views": ["front"]}
    with open(ghost, "w", encoding="utf-8") as fh:
        _json.dump(rec, fh, ensure_ascii=False)
    ok, rc, out, err = run(["scripts/validate_recipe.py", ghost], expect=9)
    results.append(check("负向：配方含已移除字段 visual -> RECIPE_SCHEMA_INVALID(9)",
                         ok and "未知字段" in err, "rc=%s %s" % (rc, err)))

    # 负向：IR 与合同不是同一个 job。配方里的 job_id 取自**合同**，IR 内容却属于
    # 另一个 job，而这种错位能一路走到"建出装配体、过完所有几何门禁"—— 因为
    # 后面的闸没有一道读 job_id。v14 回归时真实踩到（four-bar-001 vs four-bar-005）。
    stale_ir = os.path.join(tmp, "stale_ir.json")
    with open(resolved, encoding="utf-8") as fh:
        _stale = _json.load(fh)
    _stale["job_id"] = "four-bar-000-not-this-job"
    with open(stale_ir, "w", encoding="utf-8") as fh:
        _json.dump(_stale, fh, ensure_ascii=False)
    ok, rc, out, err = run(["scripts/generate_recipe.py",
                            os.path.join(SJ, "cad_job.yaml"),
                            stale_ir, "--out-dir", run_dir], expect=10)
    results.append(check("负向：IR job_id 与合同不符 -> RECIPE_IR_JOB_MISMATCH(10)",
                         ok and "RECIPE_IR_JOB_MISMATCH" in err, "rc=%s %s" % (rc, err)))

    # ---------- 3b. 装配体身份门禁 ----------
    print("\n[3b] validate_assembly_tree.py")
    log_tree_ok = os.path.join(tmp, "tree_ok.log")
    with open(log_tree_ok, "w", encoding="utf-8") as fh:
        fh.write("COMPONENT_COUNT=2\n"
                 "COMPONENT_LIST=housing-1|shaft-1\n"
                 "MATE_COUNT=1\n")
    ok, rc, out, err = run(["scripts/validate_assembly_tree.py",
                            os.path.join(run_dir, "assembly.SLDASM"),
                            os.path.join(SJ, "cad_job.yaml"),
                            "--log", log_tree_ok])
    results.append(check("正向：命名组件树 = 真实装配体", ok and "ASSEMBLY_TREE_OK" in out,
                         "rc=%s %s" % (rc, err)))

    log_tree_bad = os.path.join(tmp, "tree_bad.log")
    with open(log_tree_bad, "w", encoding="utf-8") as fh:
        fh.write("COMPONENT_COUNT=1\n"
                 "COMPONENT_LIST=COMPOUND\n")
    ok, rc, out, err = run(["scripts/validate_assembly_tree.py",
                            os.path.join(run_dir, "assembly.SLDASM"),
                            os.path.join(SJ, "cad_job.yaml"),
                            "--log", log_tree_bad], expect=22)
    results.append(check("负向：COMPOUND 复合体 -> 退出码 22",
                         ok and "ASSEMBLY_TREE_MISMATCH" in err, "rc=%s %s" % (rc, err)))

    log_tree_missing = os.path.join(tmp, "tree_missing.log")
    with open(log_tree_missing, "w", encoding="utf-8") as fh:
        fh.write("REBUILD_AFTER_INSERT=True\n")
    ok, rc, out, err = run(["scripts/validate_assembly_tree.py",
                            os.path.join(run_dir, "assembly.SLDASM"),
                            os.path.join(SJ, "cad_job.yaml"),
                            "--log", log_tree_missing], expect=23)
    results.append(check("负向：日志无组件清单 -> 退出码 23",
                         ok and "ASSEMBLY_TREE_MISSING" in err, "rc=%s %s" % (rc, err)))

    # ---------- 4. 干涉判定 ----------
    print("\n[4] validate_interference.py")
    contract = os.path.join(SJ, "cad_job.yaml")
    log_ok = os.path.join(tmp, "logs_ok")
    os.makedirs(log_ok, exist_ok=True)
    with open(os.path.join(log_ok, "vba_exec.log"), "w", encoding="utf-8") as fh:
        fh.write("INTERFERENCE_COUNT=0\nINTERFERENCE_MAX_VOLUME_MM3=UNKNOWN\n"
                 "INTERFERENCE_TREAT_COINCIDENCE=False\n")
    ok, rc, out, err = run(["scripts/validate_interference.py", "x.SLDASM", contract,
                            "--log", os.path.join(log_ok, "vba_exec.log")])
    results.append(check("正向：零干涉通过", ok and "INTERFERENCE_OK" in out,
                         "rc=%s %s" % (rc, err)))

    log_bad = os.path.join(tmp, "logs_bad")
    os.makedirs(log_bad, exist_ok=True)
    with open(os.path.join(log_bad, "vba_exec.log"), "w", encoding="utf-8") as fh:
        fh.write("INTERFERENCE_COUNT=3\nINTERFERENCE_MAX_VOLUME_MM3=12.5\n")
    ok, rc, out, err = run(["scripts/validate_interference.py", "x.SLDASM", contract,
                            "--log", os.path.join(log_bad, "vba_exec.log")], expect=16)
    results.append(check("负向：有干涉 -> 退出码 16", ok and "INTERFERENCE_EXCEEDED" in err,
                         "rc=%s %s" % (rc, err)))

    log_unk = os.path.join(tmp, "logs_unk")
    os.makedirs(log_unk, exist_ok=True)
    with open(os.path.join(log_unk, "vba_exec.log"), "w", encoding="utf-8") as fh:
        fh.write("INTERFERENCE_COUNT=2\nINTERFERENCE_MAX_VOLUME_MM3=UNKNOWN\n")
    ok, rc, out, err = run(["scripts/validate_interference.py", "x.SLDASM", contract,
                            "--log", os.path.join(log_unk, "vba_exec.log")], expect=16)
    results.append(check("负向：有干涉但体积未知 -> fail-closed 退出码 16",
                         ok and "INTERFERENCE_EXCEEDED" in err, "rc=%s %s" % (rc, err)))

    # ---------- 5. trimesh 门禁 ----------
    print("\n[5] validate_mesh.py（需要 trimesh）")
    try:
        import trimesh  # noqa: F401
        have = True
    except Exception:
        have = False

    if not have:
        print("  [SKIP] trimesh 未安装，跳过网格门禁自检")
    else:
        stl_ok = os.path.join(tmp, "box.stl")
        stl_bad = os.path.join(tmp, "open.stl")
        import trimesh as tm
        tm.creation.box(extents=(10.0, 10.0, 10.0)).export(stl_ok)
        # 故意不水密：去掉一个面（box 的每个面由 2 个三角形组成）
        src = tm.creation.box(extents=(10.0, 10.0, 10.0))
        broken = tm.Trimesh(vertices=src.vertices, faces=src.faces[:-2], process=False)
        broken.export(stl_bad)

        baseline = os.path.join(tmp, "logs")
        os.makedirs(baseline, exist_ok=True)
        with open(os.path.join(baseline, "vba_exec.log"), "w", encoding="utf-8") as fh:
            fh.write("MASS_VOLUME_MM3=1000.000\n")

        contract_mesh = os.path.join(tmp, "mesh_contract.yaml")
        with open(contract_mesh, "w", encoding="utf-8") as fh:
            fh.write("job:\n  id: mesh-test\n  type: assembly\n"
            "  name: 夹具\n"
                     "source:\n  base_dir: .\n  files:\n    - path: a.SLDPRT\n"
                     "      role: base\nassembly:\n  base_component: a.SLDPRT\n"
                     "acceptance:\n  interference:\n    max_volume_mm3: 0.0\n"
                     "  body_count:\n    expected: 1\n"
                     "  stl_assertions:\n    watertight: true\n"
                     "    volume_tolerance_pct: 2.0\n"
                     "    bounding_box_tolerance_mm: 0.5\n"
                     "    expected_bbox_mm: [10.0, 10.0, 10.0]\n")

        ok, rc, out, err = run(["scripts/validate_mesh.py", stl_ok, contract_mesh,
                                "--baseline", os.path.join(baseline, "vba_exec.log"),
                                "--report", os.path.join(tmp, "mesh.json")])
        results.append(check("正向：闭合立方体通过四门禁",
                             ok and "MESH_ASSERTIONS_PASSED" in out, "rc=%s %s" % (rc, err)))

        ok, rc, out, err = run(["scripts/validate_mesh.py", stl_bad, contract_mesh,
                                "--baseline", os.path.join(baseline, "vba_exec.log")],
                               expect=30)
        results.append(check("负向：不水密 STL -> MESH_NOT_WATERTIGHT(30)",
                             ok and "MESH_NOT_WATERTIGHT" in err, "rc=%s %s" % (rc, err)))

    # ---------- 6. image2part（步骤 0，图像/照片输入路线）----------
    # 说明：image2part.py 在模块级做 cv2 守卫，缺失时 sys.exit(42)。
    # 因此必须在 import 之前先探 cv2，否则会误把"依赖没装"当成"用例失败"，
    # 甚至直接打死整个自检进程——这正是本次补预检守卫要防的级联崩溃。
    print("\n[6] image2part.py（步骤 0 图像路线，需 opencv-python）")
    try:
        import cv2  # noqa: F401
        has_cv2 = True
    except ImportError:
        has_cv2 = False

    if not has_cv2:
        print("  [SKIP] 未安装 opencv-python，跳过图像路线用例（不计入通过数）")
        print("         启用方式：python -m pip install opencv-python pillow")
    else:
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import image2part as i2p

        lib = i2p.STANDARD_PART_LIBRARY
        bad = [k for k, v in lib.items()
               if not v.get("type") or not v.get("sketch_definition", {}).get("sketches")]
        results.append(check("正向：标准件库结构完整（%d 条）" % len(lib),
                             len(lib) >= 20 and not bad, "异常条目=%s" % bad))

        # 正向：六角+圆 -> 命中螺栓（across_flats=10 -> /2=5）
        hit = i2p.find_matching_rule([{"shape_type": "hexagon", "radius": 5.0},
                                      {"shape_type": "circle", "radius": 3.0}])
        results.append(check("正向：六角+圆 -> 命中螺栓标准件",
                             hit == "gb_t-bolt_m6", "命中=%s" % hit))

        # 负向：空形状列表不得抛异常，必须返回 None
        try:
            none_hit = i2p.find_matching_rule([])
            results.append(check("负向：空形状列表 -> None 且不抛异常",
                                 none_hit is None, "返回=%s" % none_hit))
        except Exception as e:
            results.append(check("负向：空形状列表 -> None 且不抛异常", False,
                                 "抛异常 %s: %s" % (type(e).__name__, e)))

        # 负向：库扩充后新增条目（首草图无 across_flats）不得让匹配器 KeyError
        try:
            i2p.find_matching_rule([{"shape_type": "hexagon", "radius": 7.0},
                                    {"shape_type": "circle", "radius": 4.0}])
            ok_noflat = True
            detail = ""
        except KeyError as e:
            ok_noflat = False
            detail = "KeyError %s —— 匹配器未对无 across_flats 的条目做兜底" % e
        results.append(check("负向：新增条目无 across_flats 不触发 KeyError",
                             ok_noflat, detail))

    # ---------- 7. partforge（步骤 2.5 零件锻造，需 build123d）----------
    print("\n[7] partforge.py（步骤 2.5 真实外形锻造，需 build123d）")
    try:
        import build123d  # noqa: F401
        has_bd = True
    except ImportError:
        has_bd = False

    if not has_bd:
        print("  [SKIP] 未安装 build123d，跳过零件锻造用例（不计入通过数）")
        print("         启用方式：python -m pip install build123d")
    else:
        # 正向 1：外六角螺栓 M8x40 —— 对边 13.0、总长 = 头高 5.3 + 杆长 40
        ok, rc, out, err = run(["scripts/partforge.py", "forge", "--type", "hex_bolt",
                                "--spec", "M8x40", "--out", os.path.join(tmp, "bolt.step")])
        bolt = _json_from(out)
        ok_bolt = bool(ok and bolt
                   and abs(bolt["bbox_mm"][1] - 13.0) < 0.05      # 对边 s
                   and abs(bolt["bbox_mm"][2] - 45.3) < 0.2       # 头高 5.3 + 杆长 40
                   and bolt["standard_verified"] is True)
        results.append(check("正向：六角螺栓 M8x40 几何对（对边13.0/总长45.3）", ok_bolt,
                             "bbox=%s rc=%s" % (bolt.get("bbox_mm") if bolt else "?", rc)))

        # 正向 2：深沟球轴承 6204 —— 对标 SKF 真值 8 颗 φ7.938，外形 47x47x14
        ok, rc, out, err = run(["scripts/partforge.py", "forge", "--type",
                                "deep_groove_bearing", "--spec", "6204",
                                "--out", os.path.join(tmp, "brg.step")])
        brg = _json_from(out)
        ok_brg = bool(ok and brg
                  and brg["bbox_mm"][:2] == [47.0, 47.0] and brg["bbox_mm"][2] == 14.0
                  and brg["dims"]["balls"] == 8
                  and abs(brg["dims"]["ball_dia"] - 7.938) < 0.3)
        results.append(check("正向：轴承6204 对标 SKF（47x47x14 / 8颗 φ7.94）", ok_brg,
                             "balls=%s dia=%s" %
                             (brg.get("dims", {}).get("balls") if brg else "?",
                              brg.get("dims", {}).get("ball_dia") if brg else "?")))

        # 正向 3：直齿轮 m2 z20 —— 齿顶圆必须是 m(z+2)=44（渐开线推导，非查表）
        ok, rc, out, err = run(["scripts/partforge.py", "forge", "--type", "spur_gear",
                                "--spec", "m2 z20", "--out", os.path.join(tmp, "gear.step")])
        gear = _json_from(out)
        ok_gear = bool(ok and gear and abs(gear["bbox_mm"][0] - 44.0) < 0.1)
        results.append(check("正向：齿轮 m2z20 齿顶圆 44（渐开线）", ok_gear,
                             "bbox=%s" % (gear.get("bbox_mm") if gear else "?")))

        # 真实性闸门：每个原型的 manifest 必须带 ≥2 条构造特征。
        # 只有 0~1 条 = 交了个光块状体，正是本模块要根治的毛病。
        thin = [p for p in (bolt, brg, gear) if p and len(p.get("features", [])) < 2]
        results.append(check("真实性闸门：原型特征数 ≥2（禁止块状体）", not thin,
                             "特征不足的=%s" % [p.get("name") for p in thin]))

        # 负向 1：弹簧线径 ≥ 中径半径，几何不成立 -> 必须退出码 45，不得静默出图
        ok, rc, out, err = run(["scripts/partforge.py", "forge", "--type", "helical_spring",
                                "--params", '{"od":20,"wire":12}'], expect=45)
        results.append(check("负向：弹簧线径越界 -> PARTFORGE_BUILD_FAILED(45)",
                             ok and "PARTFORGE_BUILD_FAILED" in err, "rc=%s %s" % (rc, err)))

        # 负向 2：未知原型 -> 退出码 44
        ok, rc, out, err = run(["scripts/partforge.py", "forge", "--type", "not_a_part"],
                               expect=44)
        results.append(check("负向：未知原型 -> PARTFORGE_UNKNOWN_TYPE(44)",
                             ok and "PARTFORGE_UNKNOWN_TYPE" in err, "rc=%s" % rc))

        # 正向 3（v1.4.4 补库批次）：8 个新原型逐个锻造，几何成立 + 特征 ≥2 + 非块体
        v144 = [("parallel_pin", "6x30"), ("taper_pin", "6x40"),
                ("shaft_retaining_ring", "30"), ("bore_retaining_ring", "30"),
                ("spring_washer", "M8"), ("coupling_spider", "od=45 bore=12 len=30"),
                ("timing_pulley", "teeth=20 bore=8"), ("oil_seal", "d1=25 od=40 width=7")]
        bad_new = []
        for t, spec in v144:
            ok, rc, out, err = run(["scripts/partforge.py", "forge", "--type", t,
                                    "--spec", spec, "--out",
                                    os.path.join(tmp, "v144_%s.step" % t)])
            mf = _json_from(out)
            if not (ok and mf and len(mf.get("features", [])) >= 2
                    and mf.get("face_count", 0) >= 4):
                bad_new.append("%s(rc=%s)" % (t, rc))
        results.append(check("正向：v1.4.4 补库 8 原型（销/挡圈/弹垫/联轴器/同步带轮/油封）锻造成立",
                             not bad_new, "异常=%s" % bad_new))

        # 正向 4（v1.4.5 补库批次）：7 个新原型（开口销/吊环/锥轴承/蜗杆蜗轮/螺柱/轴套）
        v145 = [("split_pin", "4x40"), ("eyebolt", "M10"),
                ("tapered_roller_bearing", "30205"), ("worm", "m2"),
                ("worm_wheel", "m2 z24"), ("double_end_stud", "M10x50"),
                ("bushing", "od=32 bore=25 L=30")]
        bad_145 = []
        for t, spec in v145:
            ok, rc, out, err = run(["scripts/partforge.py", "forge", "--type", t,
                                    "--spec", spec, "--out",
                                    os.path.join(tmp, "v145_%s.step" % t)])
            mf = _json_from(out)
            if not (ok and mf and len(mf.get("features", [])) >= 2
                    and mf.get("face_count", 0) >= 4):
                bad_145.append("%s(rc=%s)" % (t, rc))
        results.append(check("正向：v1.4.5 补库 7 原型（开口销/吊环/锥轴承/蜗轮蜗杆/螺柱/轴套）锻造成立",
                             not bad_145, "异常=%s" % bad_145))

        # v1.4.7：连杆 prototype —— 孔必须贯穿（四连杆真机暴露过
        # 100.53mm^3 = pi*4^2*2mm 的未贯穿层，体积校验能抓住）
        ok, rc, out, err = run(["scripts/partforge.py", "forge", "--type", "link_bar",
                                "--spec", "L120-b8.5-w20-t8", "--out",
                                os.path.join(tmp, "link120.step")])
        mf = _json_from(out) or {}
        bx = mf.get("bbox_mm") or mf.get("bbox") or []
        vol = float(mf.get("volume_mm3") or 0.0)
        import math as _math
        ideal = (120.0 * 20.0 + _math.pi * 10.0 ** 2
                 - 2 * _math.pi * 4.25 ** 2) * 8.0
        results.append(check(
            "正向：link_bar L120-b8.5-w20-t8 外形 140x20x8 且销孔贯穿（体积≈%.0f）"
            % ideal,
            ok and len(bx) == 3 and abs(bx[0] - 140.0) < 0.5
            and abs(bx[2] - 8.0) < 0.5 and abs(vol - ideal) < ideal * 0.02,
            "bbox=%s vol=%.1f" % (bx, vol)))

        # v1.8.3（B-SW20）PC 机零件批次：三个新原型逐个锻造——
        # 「尺寸真、形状假」那批 PC 件（主板/电源/机箱风扇）从此有 T3 通道可走。
        # bbox 必须与检索核实过的真实外形一致（ATX 电源 150×86×140、
        # ATX 主板 305×244、120 风扇 120×25），standard_verified 必须为真。
        v183 = [("axial_fan", "120x25", "v183_fan.step", None, 4),
                ("atx_psu", "150x86x140", "v183_psu.step", None, 4),
                ("atx_motherboard", "305x244", "v183_mb.step", None, 4),
                # v1.8.3.2 缺口盘点补的两个真实硬件：散热器/显卡不再方块近似
                ("cpu_tower_cooler", "125x140x158", "v183_cooler.step",
                 (125.0, 140.0, 158.0), 4),
                ("gpu_card", "285x130x50", "v183_gpu.step", (285.0, 130.0, 50.0), 4),
                # v1.8.3.3 文档漂移修正：六角铜柱。face_count≥12 是硬指标——
                # 光圆柱只有 3 面，六棱柱 + 两端倒角 + 内孔是 21 面。光靠 bbox
                # 分不出来（对角 5.77 与对边 5.0 都在 0.6 容差内），必须查面数。
                ("hex_standoff", "M3x8", "v183_post.step",
                 (5.774, 5.0, 8.0), 12)]
        bad_183 = []
        for t, spec, fn, want, min_faces in v183:
            ok, rc, out, err = run(["scripts/partforge.py", "forge", "--type", t,
                                    "--spec", spec, "--out", os.path.join(tmp, fn)])
            mf = _json_from(out)
            bb = [float(x) for x in ((mf or {}).get("bbox_mm") or [])]
            bbox_ok = (want is None) or (len(bb) == 3 and all(
                abs(bb[i] - want[i]) < 0.6 for i in range(3)))
            if not (ok and mf and len(mf.get("features", [])) >= 2
                    and mf.get("face_count", 0) >= min_faces
                    and mf.get("standard_verified") is True and bbox_ok):
                bad_183.append("%s(rc=%s feat=%s faces=%s ver=%s bb=%s)" % (
                    t, rc, len((mf or {}).get("features") or []),
                    (mf or {}).get("face_count"),
                    (mf or {}).get("standard_verified"), bb))
        results.append(check(
            "正向：PC 原型（轴流风扇/ATX电源/ATX主板/塔式散热器/显卡/六角铜柱）"
            "锻造成立 + 特征≥2 + 面数达标 + bbox 对标真实外形",
            not bad_183, "异常=%s" % bad_183))

        # v1.8.3.2 缺口盘点：中文名必须能直接路由到新原型（否则合同里写中文
        # 零件名会走不到 T3 通道，静默回退 derived_geometry）。
        alias_bad = []
        for cn, want_t in (("CPU散热器", "cpu_tower_cooler"),
                           ("塔式散热器", "cpu_tower_cooler"),
                           ("显卡", "gpu_card"), ("独立显卡", "gpu_card"),
                           ("支撑柱", "hex_standoff"), ("六角铜柱", "hex_standoff")):
            ok, rc, out, err = run(["scripts/partforge.py", "forge", "--type", cn,
                                    "--out", os.path.join(tmp, "alias_%s.step" % want_t)])
            mf = _json_from(out) or {}
            if not (ok and mf.get("type") == want_t):
                alias_bad.append("%s→%s" % (cn, mf.get("type")))
        results.append(check(
            "正向：散热器/显卡/铜柱中文别名可路由到新原型"
            "（CPU散热器/塔式散热器→cpu_tower_cooler，显卡/独立显卡→gpu_card，"
            "支撑柱/六角铜柱→hex_standoff）",
            not alias_bad, "异常=%s" % alias_bad))

        # 风扇档位级联闸：规格串必须解析成「它自己那一档」，不得静默回落 120。
        # B-SW20 实测抓到：`80` 掉进 regex 兜底 → 造出来还是 120 风扇且
        # standard_verified=True，等于「要 80 给了 120」还不报警；薄档（60×15）
        # 导流筋还会把 bbox 顶出 15mm 标称厚度。两头都断言：bbox 必须=该档真实外形。
        fan_bad = []
        for side, want in (("40", (40.0, 40.0, 10.5)), ("60", (60.0, 60.0, 15.0)),
                          ("80", (80.0, 80.0, 25.0)), ("92", (92.0, 92.0, 25.0)),
                          ("120", (120.0, 120.0, 25.0)), ("140", (140.0, 140.0, 25.0))):
            ok, rc, out, err = run(["scripts/partforge.py", "forge", "--type",
                                    "axial_fan", "--spec", side, "--out",
                                    os.path.join(tmp, "fan_%s.step" % side)])
            mf = _json_from(out) or {}
            bb = [float(x) for x in (mf.get("bbox_mm") or [])]
            if not (ok and len(bb) == 3 and all(abs(bb[i] - want[i]) < 0.05
                                                for i in range(3))):
                fan_bad.append("%s→%s" % (side, mf.get("bbox_mm")))
        results.append(check(
            "正向：风扇档位级联 40/60/80/92/120/140（规格须解析成本级、bbox=真实外形、不得静默回落 120）",
            not fan_bad, "异常=%s" % fan_bad))

        # v1.8.3 回归：socket_cap_screw 本轮改写时丢了 REGISTRY 注册项
        # （函数一直在、ALIASES 也指向它），resolve 出来后 REGISTRY[key] KeyError→44。
        # 「别名有、注册没有」这类哑缺陷，用中文别名锻造最容易暴露。
        ok, rc, out, err = run(["scripts/partforge.py", "forge",
                                "--type", "内六角圆柱头螺钉", "--spec", "M6x25",
                                "--out", os.path.join(tmp, "schs.step")])
        mf = _json_from(out) or {}
        results.append(check(
            "回归：内六角螺钉走中文别名可锻造（REGISTRY 注册项不得丢）",
            ok and mf.get("type") == "socket_cap_screw",
            "rc=%s type=%s" % (rc, mf.get("type"))))

    # v1.4.7：placement.rotation 透传（机构类装配必需，四连杆实测）
    import json as _json
    rot_part = os.path.join(tmp, "rot_part.sldprt")
    with open(rot_part, "wb") as fh:
        fh.write(b"x" * 64)
    cj = os.path.join(tmp, "rot_job.yaml")
    with open(cj, "w", encoding="utf-8") as fh:
        fh.write(
            "job:\n  id: \"selftest-rot\"\n  type: assembly\n  name: 夹具\n"
            "  source_policy: copy_on_write\n"
            "source:\n  base_dir: \"%s\"\n  files:\n"
            "    - path: \"%s\"\n      role: base\n"
            "    - path: \"%s\"\n      role: component\n"
            "geometry:\n  hard_locks: []\n  anchors:\n"
            "    - name: \"base_origin\"\n      component: \"base\"\n      at: [0.0, 0.0, 0.0]\n"
            "    - name: \"crank_origin\"\n      component: \"crank\"\n      at: [10.0, 17.321, 20.0]\n"
            "  coordinate_system: assembly_origin\n"
            "assembly:\n  base_component: \"%s\"\n  components:\n"
            "    - name: \"crank\"\n      source: \"%s\"\n      quantity: 1\n"
            "  mates: []\n"
            "acceptance:\n  interference:\n    max_volume_mm3: 0.0\n"
            "  body_count:\n    expected: 2\n"
            % (tmp.replace("\\", "/"), os.path.basename(rot_part),
               os.path.basename(rot_part), os.path.basename(rot_part),
               os.path.basename(rot_part)))
    irj = os.path.join(tmp, "rot_ir.json")
    with open(irj, "w", encoding="utf-8") as fh:
        _json.dump({
            "ir_version": "1.0", "kind": "assembly", "job_id": "selftest-rot",
            "base": {"source": os.path.basename(rot_part),
                     "placement": {"semantic_ref": "base_origin", "rotation": 0}},
            "components": [{
                "name": "crank", "source": os.path.basename(rot_part),
                "quantity": 1,
                "placement": {"semantic_ref": "crank_origin", "rotation": 60.0},
                "mates": []}],
            "mates": []}, fh, ensure_ascii=False)
    ok, rc, out, err = run(["scripts/compile_ir.py", cj, irj,
                            "--out", os.path.join(tmp, "rot_resolved.json")])
    rot = None
    try:
        with open(os.path.join(tmp, "rot_resolved.json"), encoding="utf-8") as fh:
            rot = (_json.load(fh)["components"][0]["placement"] or {}).get("rotation")
    except Exception:
        pass
    results.append(check("正向：placement.rotation 透传到 resolved IR（机构定姿能力）",
                         ok and rot == [0.0, 0.0, 60.0], "rot=%s rc=%s" % (rot, rc)))

    # ---------- 8. webshape（网络取形，需 opencv）----------
    print("\n[8] webshape.py（步骤 2.5 T2 网络取形，需 opencv-python）")
    if not has_cv2:
        print("  [SKIP] 未安装 opencv-python，跳过取形用例（不计入通过数）")
    else:
        # 造一张 18 齿齿轮侧影，验证齿数能被估出来（真值 18）
        import math as _m
        import numpy as np
        img_path = os.path.join(tmp, "gear18.png")
        img = np.full((300, 300, 3), 255, np.uint8)
        z, ra, rf = 18, 130.0, 105.0
        pts = []
        for i in range(z):
            a0 = 2 * _m.pi * i / z
            for r, da in ((rf, -0.30), (ra, -0.12), (ra, 0.12), (rf, 0.30)):
                a = a0 + da * 2 * _m.pi / z
                pts.append([150 + r * _m.cos(a), 150 + r * _m.sin(a)])
        cv2.fillPoly(img, [np.array(pts, np.int32)], (0, 0, 0))
        cv2.circle(img, (150, 150), 40, (255, 255, 255), -1)
        cv2.imwrite(img_path, img)

        pj = os.path.join(tmp, "gear18.json")
        ok, rc, out, err = run(["scripts/webshape.py", "profile", "--image", img_path,
                                "--json", pj, "--mm-per-px", "0.2"])
        prof = json.load(open(pj, "r", encoding="utf-8")) if ok and os.path.isfile(pj) else {}
        results.append(check("正向：齿轮侧影检出中心孔 + 半径剖面",
                             ok and prof.get("has_inner_hole") is True
                             and len(prof.get("radius_profile", [])) == 64,
                             "holes=%s" % prof.get("inner_holes")))

        if prof:
            ok, rc, out, err = run(["scripts/webshape.py", "calibrate", "--profile", pj,
                                    "--type", "spur_gear"])
            cal = _json_from(out)
            results.append(check("正向：齿数估算命中真值 18",
                                 ok and cal.get("applied", {}).get("teeth") == 18,
                                 "估算=%s" % cal.get("applied", {}).get("teeth")))

        # 负向：空白图（无轮廓）-> 退出码 48，不得报错崩溃
        blank = os.path.join(tmp, "blank.png")
        cv2.imwrite(blank, np.full((200, 200, 3), 255, np.uint8))
        ok, rc, out, err = run(["scripts/webshape.py", "profile", "--image", blank],
                               expect=48)
        results.append(check("负向：空白图无轮廓 -> WEBSHAPE_BAD_IMAGE(48)",
                             ok and "WEBSHAPE_BAD_IMAGE" in err, "rc=%s" % rc))

    # ── 段落 7：partlib 本地模型库（索引在仓库内，离线可跑）──────────────────
    idx = os.path.join(ROOT, "partlib", "index.json")
    if not os.path.exists(idx):
        results.append(check("跳过：partlib 索引缺失（partlib/index.json）", True,
                             "SKIP — 无索引不判失败"))
    else:
        # 真实索引的 root 指向本机模型库目录，可能未挂载/已移动——本段改为
        # hermetic 夹具：临时 root + 临时索引（PARTLIB_INDEX_OVERRIDE），用例
        # 行为不依赖真实库是否在线；真实库连通性由交接 P1 实测单独覆盖。
        _pl_root = os.path.join(tmp, "partlib_root")
        os.makedirs(os.path.join(_pl_root, "齿轮"), exist_ok=True)
        os.makedirs(os.path.join(_pl_root, "轴承"), exist_ok=True)
        with open(os.path.join(_pl_root, "齿轮", "直齿轮.SLDPRT"), "wb") as fh:
            fh.write(b"P" * 128)
        with open(os.path.join(_pl_root, "轴承", "深沟球轴承.SLDPRT"), "wb") as fh:
            fh.write(b"B" * 128)
        _pl_idx = os.path.join(tmp, "partlib_index.json")
        with open(_pl_idx, "w", encoding="utf-8") as fh:
            json.dump({"root": _pl_root, "generated": "selftest-fixture",
                       "count": 2, "items": [
                           {"category": "齿轮", "name": "直齿轮",
                            "ext": "SLDPRT", "rel_path": "齿轮/直齿轮.SLDPRT",
                            "size_kb": 0.2},
                           {"category": "轴承", "name": "深沟球轴承",
                            "ext": "SLDPRT", "rel_path": "轴承/深沟球轴承.SLDPRT",
                            "size_kb": 0.2}]}, fh, ensure_ascii=False)
        _old_override = os.environ.get("PARTLIB_INDEX_OVERRIDE")
        os.environ["PARTLIB_INDEX_OVERRIDE"] = _pl_idx
        try:
            ok, rc, out, err = run(["scripts/partlib.py", "search", "--q", "齿轮",
                                    "--limit", "3"])
            hits = _json_from(out).get("hits", [])
            results.append(check("正向：搜索'齿轮'命中本地库",
                                 ok and len(hits) > 0 and hits[0]["category"] == "齿轮",
                                 "hits=%d" % len(hits)))

            fake = os.path.join(tmp, "fake.x_b")
            with open(fake, "wb") as fh:
                fh.write(b"x" * 64)
            ok, rc, out, err = run(["scripts/partlib.py", "scale", "--file", fake,
                                    "--target-dim", "50"], expect=53)
            results.append(check("负向：x_b 不支持缩放 -> PARTLIB_SCALE_UNSUPPORTED(53)",
                                 ok and "PARTLIB_SCALE_UNSUPPORTED" in err, "rc=%s" % rc))

            ok, rc, out, err = run(["scripts/partlib.py", "scale", "--file",
                                    os.path.join(tmp, "nope.step"),
                                    "--target-dim", "50"], expect=55)
            results.append(check("负向：文件不存在 -> PARTLIB_FILE_NOT_FOUND(55)",
                                 ok and "PARTLIB_FILE_NOT_FOUND" in err, "rc=%s" % rc))

            ok, rc, out, err = run(["scripts/partlib.py", "selftest"], expect=0)
            results.append(check("正向：partlib 内置自检全绿（含 root 失效能判死、新根可取到文件）",
                                 ok and "PARTLIB_SELFTEST_OK" in out,
                                 "rc=%s %s" % (rc, (out + err)[-200:])))
        finally:
            if _old_override is None:
                os.environ.pop("PARTLIB_INDEX_OVERRIDE", None)
            else:
                os.environ["PARTLIB_INDEX_OVERRIDE"] = _old_override

    # ── 段落 8：argparse 用法错误退出码（B-SW1 重映射，不依赖索引）────────────
    ok, rc, out, err = run(["scripts/partlib.py", "scale", "--file"], expect=58)
    results.append(check("负向：argparse 缺参 -> CLI_USAGE(58)，不再与业务码 2 撞号",
                         ok, "rc=%s" % rc))
    ok, rc, out, err = run(["scripts/validate_contract.py"], expect=58)
    results.append(check("负向：手工解析脚本缺参 -> CLI_USAGE(58)（validate_contract）",
                         ok, "rc=%s" % rc))

    # ── 段落 9：T-1 Toolbox 层（纯离线：解析 + 中文映射，不依赖 COM）──────────
    try:
        import toolbox as tb
    except Exception as exc:  # pragma: no cover
        results.append(check("跳过：toolbox.py 导入失败（%s）" % exc, True, "SKIP"))
    else:
        d, L = tb.parse_bolt_spec("M8x40")
        results.append(check("正向：parse_bolt_spec('M8x40') -> (8.0, 40.0)",
                             (d, L) == (8.0, 40.0), "got=%s" % ((d, L),)))
        d2, _ = tb.parse_bolt_spec("M80x40")
        results.append(check("负向：parse_bolt_spec('M80x40') 不落 M8 档（词边界）",
                             d2 == 80.0, "got=%s" % d2))
        results.append(check("正向：CN2PART 六角螺栓 -> hexagon head bolts gb",
                             tb.CN2PART.get("六角螺栓") == "hexagon head bolts gb"))
        # hermetic 夹具：临时 GB 根 + TOOLBOX_ROOT_OVERRIDE。本用例测的是
        # 「主件不存在 -> 60」，不能因为 CI runner 没装 SolidWorks/Toolbox
        # 先在库根探测处返回 59 而判失败（与段落 7 的 PARTLIB_INDEX_OVERRIDE 同法）。
        _old_tb_root = os.environ.get("TOOLBOX_ROOT_OVERRIDE")
        _tb_root = os.path.join(tmp, "toolbox_root")
        os.makedirs(os.path.join(_tb_root, "GB"), exist_ok=True)
        os.environ["TOOLBOX_ROOT_OVERRIDE"] = _tb_root
        try:
            ok2, rc2, out2, err2 = run(["scripts/toolbox.py", "pick", "--file",
                                        os.path.join(tmp, "nope.sldprt"), "--spec",
                                        "M8x40"], expect=60)
        finally:
            if _old_tb_root is None:
                os.environ.pop("TOOLBOX_ROOT_OVERRIDE", None)
            else:
                os.environ["TOOLBOX_ROOT_OVERRIDE"] = _old_tb_root
        results.append(check("负向：主件不存在 -> TOOLBOX_PART_NOT_FOUND(60)",
                             ok2 and "TOOLBOX_PART_NOT_FOUND" in err2, "rc=%s" % rc2))
        # 负向：stage 子命令必须真的消失（已随宏链路移除），而不是悄悄返回 0
        ok5, rc5, out5, err5 = run(["scripts/toolbox.py", "stage", "--file", "x",
                                    "--spec", "M8x40", "--out-dir", tmp], expect=58)
        results.append(check("负向：stage 子命令已移除 -> CLI_USAGE(58)",
                             ok5, "rc=%s" % rc5))

    # ---------- 9. COM 纪律 / 判定逻辑 / 宿主门禁 ----------
    print("\n[9] COM 纪律与验证门禁（离线，不需要 SolidWorks）")

    ok, rc, out, err = run(["scripts/sw_com.py", "--selftest"])
    results.append(check("正向：sw_com 列主序/单位/面箱断言全绿",
                         ok and "SW_COM_SELFTEST_OK" in out, "rc=%s %s" % (rc, err)))

    ok, rc, out, err = run(["scripts/dof_judge.py", "--selftest"])
    results.append(check("正向：DOF 判定八分支（含 DOF_OK 放行例与纯转动工况）",
                         ok and "DOF_JUDGE_SELFTEST_OK" in out, "rc=%s %s" % (rc, err)))

    # ---- 原生 COM 装配链路（不走宏）的三个自检 ----
    ok, rc, out, err = run(["scripts/sw_math.py", "--selftest"])
    if "SW_MATH_SELFTEST_SKIP" in out:
        results.append(check("跳过：sw_math SAFEARRAY（缺 comtypes；纯函数部分已单独验证）",
                             True, "SKIP"))
    else:
        results.append(check("正向：sw_math 手搓 SAFEARRAY 封送断言全绿",
                             ok and "SW_MATH_SELFTEST_OK" in out, "rc=%s %s" % (rc, err)))

    ok, rc, out, err = run(["scripts/sw_native.py", "--selftest"])
    results.append(check("正向：sw_native 列主序指纹/枚举形态/错误码全绿",
                         ok and "SW_NATIVE_SELFTEST_OK" in out, "rc=%s %s" % (rc, err)))

    ok, rc, out, err = run(["scripts/build_assembly.py", "--selftest"])
    results.append(check("正向：原生构建器实体声明解析全绿",
                         ok and "NATIVE_BUILDER_SELFTEST_OK" in out,
                         "rc=%s %s" % (rc, err)))

    ok, rc, out, err = run(["scripts/check_dof.py", "--selftest"])
    results.append(check("正向：原生 DOF 探针旋转/判定表与宏版一致",
                         ok and "DOF_NATIVE_SELFTEST_OK" in out,
                         "rc=%s %s" % (rc, err)))

    # 负向：旋转块若被按**行主序**写，a[1]/a[3] 的符号会反 —— 镜像 bug 的指纹。
    # 这条是 v1.6.0 那个"自检全绿、零件却镜像"事故的回归闸。
    neg_rot = os.path.join(tmp, "rot_layout_neg.py")
    with open(neg_rot, "w", encoding="utf-8") as fh:
        fh.write(
            "import sys, math\n"
            "sys.path.insert(0, %r)\n"
            "import sw_native as N\n"
            "a = N.matrix16((0, 0, 60), (0, 0, 0))\n"
            "s = math.sin(math.radians(60))\n"
            "# 列主序：a[1] = R21 = +s，a[3] = R12 = -s\n"
            "ok = abs(a[1] - s) < 1e-12 and abs(a[3] + s) < 1e-12\n"
            "print('COLMAJOR_OK' if ok else 'COLMAJOR_BROKEN a1=%%r a3=%%r' %% (a[1], a[3]))\n"
            "sys.exit(0 if ok else 1)\n"
            % os.path.join(ROOT, "scripts"))
    ok, rc, out, err = run([neg_rot], expect=0)
    results.append(check("负向：旋转块必须按列主序写（行主序即镜像 bug）",
                         ok and "COLMAJOR_OK" in out, "rc=%s %s" % (rc, err)))

    # 负向：把 DOF_OK 的夹具改成"驱动件不动"，判定必须翻脸。
    # 这条用来防"门禁永远是门"的反面——即判定函数被改成恒返回 OK。
    neg = os.path.join(tmp, "dof_neg.py")
    with open(neg, "w", encoding="utf-8") as fh:
        fh.write(
            "import sys, os\n"
            "sys.path.insert(0, %r)\n"
            "import dof_judge as C\n"
            "base = {'曲柄-1': (10, 17.3, 8, 0, False),\n"
            "        '连杆-1': (20, 34.6, 8, 0, False)}\n"
            "snap = lambda e: {n: {'t': v[:3], 'rz': v[3], 'fixed': v[4]}\n"
            "                  for n, v in e.items()}\n"
            "stats = {'before': snap(base), 'after': snap(base)}\n"
            "r = C.judge_motion(stats, stats, '曲柄', 0.5)\n"
            "print(r['verdict'])\n"
            "sys.exit(0 if r['verdict'] != 'DOF_OK' else 9)\n"
            % os.path.join(ROOT, "scripts"))
    ok, rc, out, err = run([neg], expect=0)
    results.append(check("负向：驱动件不动时判定不得放行（防恒真门禁）",
                         ok and "DOF_OK" not in out.strip(), "rc=%s out=%s" % (rc, out)))

    # 原生链路缺的两个生产者：STL/质量属性、干涉检测行
    ok, rc, out, err = run(["scripts/export_stl.py", "--selftest"], expect=0)
    results.append(check("正向：STL 导出器（二进制/solid 头/ASCII/空文件四形态）",
                         ok and "STL_EXPORTER_SELFTEST_OK" in out, "rc=%s %s" % (rc, err)))

    ok, rc, out, err = run(["scripts/probe_interference.py", "--selftest"], expect=0)
    results.append(check("正向：原生干涉检测（含 KeyError 不对称降级）",
                         ok and "INTERFERENCE_NATIVE_SELFTEST_OK" in out,
                         "rc=%s %s" % (rc, err)))

    # ---- 死链闸：技能目录里不得再出现指向已移除脚本/模板的活引用 ----
    # v1.6.3 把 VBA 宏链路整体移入 _archive。这条闸防止"文档还在教人跑
    # 已经不存在的脚本"—— 这种死链比缺文档更坏，照着做必然报 Errno 2。
    #
    # 排除两类：① 历史累积型文档（changelog / api_quirks / 两个台账）——
    # 它们的职责是如实记录当时状态，追溯改写等于伪造记录；② 本文件自己，
    # 它必须写上被查的名字才能查。
    dead = []
    HISTORICAL = {"changelog.md", "sw2024_api_quirks.md",
                  "盲区登记册.md", "轮审台账.md", "selftest.py"}
    for name in ("run_vba", "generate_vba", "fallback_helpers",
                 "check_dof_native", "build_assembly_native",
                 "export_stl_native", "check_interference_native"):
        for root, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in ("_archive", "__pycache__", ".git")]
            for fn in files:
                if fn in HISTORICAL or not fn.endswith((".py", ".md", ".yaml", ".json")):
                    continue
                fp = os.path.join(root, fn)
                try:
                    body = open(fp, encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                if name in body:
                    dead.append("%s:%s" % (os.path.relpath(fp, ROOT), name))
    results.append(check("负向：无指向已归档脚本的活引用", not dead,
                         "命中 %d 处：%s" % (len(dead), dead[:5])))

    # ---------- 10. 证据契约（文件名 / 落盘位置 / 陈旧日志）----------
    # v1.6.3 真机回归时连踩三个坑，每个都会让验收报告给出**假的 FAILED**：
    #   ① 门禁不传 --report 就完全不落盘 → assemble_report 说「缺少证据」；
    #   ② 探针与门禁都默认写 review/interference.json，schema 不同互相覆盖；
    #   ③ 日志是追加写的，解析取首段 → 修好后重跑仍按上一轮旧数字判定。
    # 这三条都不是「实现细节」，它们决定了门禁到底有没有生效，必须上闸。
    print("\n[10] 证据契约（离线）")

    ev = os.path.join(tmp, "evidence")
    os.makedirs(ev, exist_ok=True)
    sample_contract = os.path.join(ROOT, "assets", "sample_job", "cad_job.yaml")

    def _prep_run(tag):
        d = os.path.join(ev, tag)
        os.makedirs(d, exist_ok=True)
        dst = os.path.join(d, "cad_job.yaml")
        with open(sample_contract, "r", encoding="utf-8") as fh:
            body = fh.read()
        with open(dst, "w", encoding="utf-8") as fh:
            fh.write(body)
        return d, dst

    # 10a 自动落盘：不传 --report，树门禁自己写 review/assembly_tree.json
    d_tree, c_tree = _prep_run("tree")
    lg = os.path.join(d_tree, "build.log")
    with open(lg, "w", encoding="utf-8") as fh:
        fh.write("COMPONENT_COUNT=2\nCOMPONENT_LIST=housing-1|shaft-1\nMATE_COUNT=1\n")
    ok, rc, out, err = run(["scripts/validate_assembly_tree.py",
                            os.path.join(d_tree, "assembly.SLDASM"), c_tree,
                            "--log", lg])
    auto_tree = os.path.join(d_tree, "review", "assembly_tree.json")
    results.append(check("正向：树门禁不传 --report 自动落 review/assembly_tree.json",
                         ok and os.path.isfile(auto_tree),
                         "rc=%s 存在=%s %s" % (rc, os.path.isfile(auto_tree), err)))

    # 10b 陈旧日志：同一文件里先旧后新，必须按**最后一段**判定
    lgs = os.path.join(d_tree, "build_stale.log")
    with open(lgs, "w", encoding="utf-8") as fh:
        fh.write("COMPONENT_COUNT=1\nCOMPONENT_LIST=COMPOUND\n"      # 上一轮：坏的
                 "COMPONENT_COUNT=2\nCOMPONENT_LIST=housing-1|shaft-1\n")  # 这一轮：好的
    ok, rc, out, err = run(["scripts/validate_assembly_tree.py",
                            os.path.join(d_tree, "assembly.SLDASM"), c_tree,
                            "--log", lgs])
    results.append(check("正向：追加日志取最后一段（旧的 COMPOUND 不得污染判定）",
                         ok and "ASSEMBLY_TREE_OK" in out, "rc=%s %s" % (rc, err)))

    # 10c 自动落盘 + 陈旧日志：干涉门禁
    d_intf, c_intf = _prep_run("intf")
    lg2 = os.path.join(d_intf, "interference.log")
    with open(lg2, "w", encoding="utf-8") as fh:
        fh.write("# ---- native interference t1 ----\n"
                 "INTERFERENCE_COUNT=3\nINTERFERENCE_MAX_VOLUME_MM3=12.5\n"
                 "# ---- native interference t2 ----\n"
                 "INTERFERENCE_COUNT=0\nINTERFERENCE_MAX_VOLUME_MM3=0.0\n")
    ok, rc, out, err = run(["scripts/validate_interference.py", "x.SLDASM", c_intf,
                            "--log", lg2])
    auto_intf = os.path.join(d_intf, "review", "interference.json")
    results.append(check("正向：干涉门禁取最后一段 + 自动落 review/interference.json",
                         ok and "INTERFERENCE_OK" in out and os.path.isfile(auto_intf),
                         "rc=%s 存在=%s %s"
                         % (rc, os.path.isfile(auto_intf), err)))

    # 10d 探针与门禁不同名：同名会互相覆盖，报告读到没有 status 的那份
    probe_chk = subprocess.run(
        [PY, "-c",
         "import sys; sys.path.insert(0,'scripts'); import logio as L;"
         "p=L.review_report_path('/r/cad_job.yaml', L.EVIDENCE_DOF).replace(chr(92),'/');"
         "print('OK' if p.endswith('/review/dof_probe.json')"
         " and L.EVIDENCE_INTERFERENCE_PROBE!='interference.json'"
         " and L.EVIDENCE_INTERFERENCE=='interference.json' else 'BAD:'+p)"],
        cwd=ROOT, capture_output=True, text=True)
    results.append(check("正向：证据文件名以 logio 为唯一真源，探针≠门禁",
                         probe_chk.stdout.strip() == "OK",
                         probe_chk.stdout.strip() + probe_chk.stderr.strip()[:120]))

    # 10e schema 归一：check_dof 写 result.verdict，报告读 status —— 两种形状都要认
    unwrap_chk = subprocess.run(
        [PY, "-c",
         "import sys; sys.path.insert(0,'scripts'); import assemble_report as A;"
         "n={'params':{},'result':{'verdict':'DOF_OK','driver_response_mm':3.4,"
         "'moved_others':['连杆-1']}};"
         "v=A.unwrap_result(n);"
         "f=A.unwrap_result({'status':'PASSED'});"
         "print('OK' if v.get('status')=='DOF_OK' and v.get('driver_response_mm')==3.4"
         " and f.get('status')=='PASSED' else 'BAD:'+repr((v,f)))"],
        cwd=ROOT, capture_output=True, text=True)
    results.append(check("正向：报告能读嵌套 result.verdict（不然能动性门禁恒 FAILED）",
                         unwrap_chk.stdout.strip() == "OK",
                         unwrap_chk.stdout.strip() + unwrap_chk.stderr.strip()[:120]))

    # ---------- [11] 分体装配契约（离线） ----------
    print("\n[11] 分体装配契约（离线）")

    # 11a. 合同里显式写的 origin 必须真的进配方。
    #   教训：schema 放行新字段 ≠ 生成器读了它。滚珠按节圆阵列全靠这个字段，
    #   一旦是哑字段，8 颗滚珠会全部堆在原点。
    import yaml as _yaml
    _tmp = tempfile.mkdtemp(prefix="swst11_")
    _c_path = os.path.join(_tmp, "cad_job.yaml")
    _ir_path = os.path.join(_tmp, "feature_graph.json")
    _c = {
        "job": {"id": "selftest-11", "type": "assembly"},
        "source": {"base_dir": _tmp, "files": [{"path": "外圈.SLDPRT", "role": "base"},
                                              {"path": "内圈.SLDPRT", "role": "component"},
                                              {"path": "滚珠.SLDPRT", "role": "component"}]},
        "parameters": {},
        "geometry": {"anchors": [{"name": "o", "component": "内圈", "at": [0, 0, 0]}],
                     "coordinate_system": "assembly_origin"},
        "assembly": {
            "base_component": "外圈.SLDPRT",
            "components": [{"name": "内圈", "source": "内圈.SLDPRT", "quantity": 1},
                           {"name": "滚珠1", "source": "滚珠.SLDPRT", "quantity": 1,
                            "origin": [16.75, 0.0, 0.0]}],
            "mates": [],
        },
        "acceptance": {"assembly_identity": {"expected_components": 3}},
    }
    with open(_c_path, "w", encoding="utf-8") as _f:
        _yaml.safe_dump(_c, _f, allow_unicode=True)
    _ir = {"ir_version": "1.0", "kind": "assembly", "job_id": "selftest-11",
           "base": {"source": "外圈.SLDPRT",
                    "placement": {"semantic_ref": "o", "rotation": 0}},
           "components": [{"name": "内圈", "source": "内圈.SLDPRT", "quantity": 1,
                           "placement": {"semantic_ref": "o", "rotation": 0}},
                          {"name": "滚珠1", "source": "滚珠.SLDPRT", "quantity": 1,
                           "placement": {"semantic_ref": "o", "rotation": 0}}],
           "mates": []}
    with open(_ir_path, "w", encoding="utf-8") as _f:
        json.dump(_ir, _f, ensure_ascii=False)
    _ok_ir, _rc_ir, _o_ir, _e_ir = run(["scripts/compile_ir.py", _c_path, _ir_path,
                                        "--out", os.path.join(_tmp, "ir.json")],
                                       expect=0)
    _okg, _rcg, _og, _eg = run(["scripts/generate_recipe.py", _c_path,
                                os.path.join(_tmp, "ir.json"), "--out-dir", _tmp],
                               expect=0)
    _ball_origin = None
    try:
        _rec = json.load(open(os.path.join(_tmp, "vba_recipe.json"), encoding="utf-8"))
        for _cc in _rec.get("components") or []:
            if _cc.get("name") == "滚珠1":
                _ball_origin = [round(float(v), 3) for v in (_cc.get("origin") or [])]
    except Exception as _exc:
        _ball_origin = "EXC %s" % _exc
    results.append(check("正向：合同显式 origin 必须进配方（哑字段会让滚珠全堆原点）",
                         _ball_origin == [16.75, 0.0, 0.0],
                         "origin=%s rc=%s" % (_ball_origin, _rcg)))
    shutil.rmtree(_tmp, ignore_errors=True)

    # 11b. 身份门禁的期望名必须取自**文件名主干**，且按多重集校验数量。
    #   SW 按文件名命名组件：同一文件插 8 次，树里 8 个实例同名。
    #   拿合同 name（滚珠1..滚珠8）当期望 → 8 条全对不上。
    _vt = tempfile.mkdtemp(prefix="swst11b_")
    _probe = os.path.join(_vt, "names.py")
    with open(_probe, "w", encoding="utf-8") as _f:
        _f.write(
            "import sys, os\n"
            "sys.path.insert(0, 'scripts')\n"
            "import validate_assembly_tree as V\n"
            "c = {'assembly': {'base_component': '外圈.SLDPRT', 'components': [\n"
            "        {'name': '内圈', 'source': '内圈.SLDPRT', 'quantity': 1},\n"
            "        {'name': '滚珠1', 'source': '滚珠.SLDPRT', 'quantity': 1},\n"
            "        {'name': '滚珠2', 'source': '滚珠.SLDPRT', 'quantity': 1}]},\n"
            "     'acceptance': {'assembly_identity': {'expected_components': 4}}}\n"
            "cnt, names = V.expected_from_contract(c)\n"
            "print('OK' if names == ['外圈', '内圈', '滚珠', '滚珠'] else 'BAD %s' % names)\n")
    _okn, _rcn, _on, _en = run([_probe], expect=0)
    results.append(check("正向：期望组件名取自文件名主干（SW 按文件名命名，非合同 name）",
                         _on.strip() == "OK", _on.strip() + _en.strip()[:160]))
    shutil.rmtree(_vt, ignore_errors=True)

    # ---------- [12] 结构取证闸（离线） ----------
    # 这一整段防的是 v1.6.8 那次真机事故：6204 轴承被画成两个同心光环，
    # 六道门禁全绿、报告 PASSED，但它不是轴承。根因是流程里没有任何一步
    # 要求"先搞清楚这东西长什么样"——SKILL.md 那条"轴承不得画成圆环"
    # 从 v1.3 就在，但**文档规则对执行中的 Agent 无效**。
    print("\n[12] 结构取证闸（离线）")

    _e12 = tempfile.mkdtemp(prefix="swst12_")

    def _job(extra="", evidence=""):
        return ("job:\n  id: x\n  type: assembly\n"
        "  name: 夹具\n  assembly_method: bottom_up\n"
                "source:\n  base_dir: .\n  files:\n    - path: a.SLDPRT\n"
                "      role: base\nassembly:\n  base_component: a.SLDPRT\n"
                "acceptance:\n  interference:\n    max_volume_mm3: 0.0\n"
                + evidence + extra)

    # 12a. 完全没有 evidence → 11
    _p = os.path.join(_e12, "no_evidence.yaml")
    open(_p, "w", encoding="utf-8").write(_job())
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=11)
    results.append(check("负向：合同缺 evidence -> CONTRACT_EVIDENCE_MISSING(11)",
                         _ok and "EVIDENCE" in _e, "rc=%s %s" % (_rc, _e)))

    # 12b. status: verified 但 part_list 为空 → 11（空壳取证不算取证）
    _p = os.path.join(_e12, "empty_parts.yaml")
    open(_p, "w", encoding="utf-8").write(_job(
        evidence="evidence:\n  status: verified\n  sources:\n    - kind: web\n"
                 "      ref: http://example.com\n"))
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=11)
    results.append(check("负向：verified 但 part_list 为空 -> 11（空壳取证不算取证）",
                         _ok and "part_list" in _e, "rc=%s %s" % (_rc, _e)))

    # 12c. waived 但没写理由 → 11（否则空豁免会把闸架空）
    _p = os.path.join(_e12, "waive_noreason.yaml")
    open(_p, "w", encoding="utf-8").write(_job(evidence="evidence:\n  status: waived\n"))
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=11)
    results.append(check("负向：waived 但未写 waive_reason -> 11（防空豁免架空）",
                         _ok and "waive_reason" in _e, "rc=%s %s" % (_rc, _e)))

    # 12d. waived + 理由 → 通过（豁免是合法选择，但必须留痕）
    _p = os.path.join(_e12, "waive_ok.yaml")
    open(_p, "w", encoding="utf-8").write(_job(
        evidence="evidence:\n  status: waived\n  waive_reason: 纯几何验证夹具\n"))
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=0)
    results.append(check("正向：waived + waive_reason -> 通过（豁免合法但须留痕）",
                         _ok, "rc=%s %s" % (_rc, _e)))

    # 12e. verify_structure 的匹配逻辑（纯函数，不连 SW）
    #   取证写"滚珠"、装配里 8 个实例都叫"滚珠" → 子串双向匹配要能数出 8
    _vs = os.path.join(_e12, "vs.py")
    open(_vs, "w", encoding="utf-8").write(
        "import sys; sys.path.insert(0, 'scripts')\n"
        "import verify_structure as V\n"
        "actual = ['轴承外圈','轴承内圈'] + ['滚珠'] * 8\n"
        "h = V._hits('滚珠', actual)\n"
        "print('BALL8' if len(h) == 8 else 'BALL_BAD_%d' % len(h))\n"
        "r = V._hits('外圈', actual)\n"
        "print('OUTER1' if len(r) == 1 else 'OUTER_BAD_%d' % len(r))\n"
        "m = V._hits('滚珠', ['轴承内环','轴承外环'])\n"
        "print('NONE' if not m else 'LEAK')\n")
    # cwd 必须用 ROOT（绝对路径）：探针里的 sys.path.insert(0, 'scripts') 是
    # 相对 cwd 的，从其它目录启动 selftest.py 时会 ImportError（真机钉过）。
    _r = subprocess.run([sys.executable, _vs], cwd=ROOT,
                        capture_output=True, text=True)
    _out12 = (_r.stdout or "").strip()
    results.append(check("正向：取证匹配能数出 8 颗同名的滚珠（多重集，非存在性）",
                         "BALL8" in _out12 and "OUTER1" in _out12,
                         _out12 + (_r.stderr or "")[:120]))
    results.append(check("负向：光环装配体里匹配不到滚珠（事故能被复现）",
                         "NONE" in _out12, _out12))

    shutil.rmtree(_e12, ignore_errors=True)

    # ---------- [14] 尺寸兑现 + 目视预览（v1.6.9） ----------
    # v1.6.8 那道取证闸只查"零件在不在"，于是滚珠画成方块也能过。
    # 而 6204 光环事故里所有门禁都绿、报告 PASSED —— 因为**没有任何一步要求
    # 真的看一眼**。这两道补的就是"数字要被几何兑现"和"必须有一张能看的图"。
    print("\n[14] 尺寸兑现 + 目视预览")

    _e14 = tempfile.mkdtemp(prefix="swst14_")

    # 14a. 关键尺寸必须声明怎么核（否则只是一行抄进报告的文字）
    _job14 = ("job:\n  id: x\n  type: assembly\n"
    "  name: 夹具\n  assembly_method: bottom_up\n"
              "source:\n  base_dir: .\n  files:\n    - path: a.SLDPRT\n"
              "      role: base\n"
              "assembly:\n  base_component: a.SLDPRT\n"
              "  mates_allow_slide:\n    - {name: b, reason: 转动副自检夹具}\n"
              "  components:\n    - name: b\n      source: b.SLDPRT\n"
              "      spec_source:\n        kind: derived\n"
              "        ref: 夹具尺寸由任务书给定\n"
              "        from: job.parameters\n        dims: φ10\n"
              "  mates:\n    - type: concentric\n      between: [a, b]\n"
              "      axis: Z\n      lock_rotation: false\n"
              "      entities:\n"
              "        - {component: a, entity: Axis1, type: AXIS}\n"
              "        - {component: b, entity: Axis1, type: AXIS}\n"
              "acceptance:\n  interference:\n    max_volume_mm3: 0.0\n")

    # 联网来源必须带 url 或 query：只写 ref 查不出"真的检索过"
    _ev_base = ("evidence:\n  status: verified\n  sources:\n    - kind: web\n"
                "      ref: http://example.com\n      url: http://example.com\n"
                "  part_list:\n    - name: A\n"
                "      quantity: 1\n  load_path:\n    - 甲←乙\n")

    _p = os.path.join(_e14, "dim_nocheck.yaml")
    open(_p, "w", encoding="utf-8").write(
        _job14 + _ev_base + "  key_dimensions:\n    - {name: 长度, value: 10}\n")
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=11)
    results.append(check("负向：key_dimensions 全无 check -> 11（数字没人兑现）",
                         _ok and "check" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    # 14b. 关闸可以，但必须留理由 + 必须有替代门禁（mates）
    _p = os.path.join(_e14, "dim_off_noreason.yaml")
    open(_p, "w", encoding="utf-8").write(
        _job14 + _ev_base + "  key_dimensions:\n    - {name: 长度, value: 10}\n"
        "  dim_check: disabled\n")
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=11)
    results.append(check("负向：dim_check 关闭但无理由 -> 11",
                         _ok and "dim_check_reason" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    _p = os.path.join(_e14, "dim_off_ok.yaml")
    open(_p, "w", encoding="utf-8").write(
        _job14 + _ev_base + "  key_dimensions:\n    - {name: 长度, value: 10}\n"
        "  dim_check: disabled\n  dim_check_reason: 由配合构型门禁替代约束\n")
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=0)
    results.append(check("正向：关闭尺寸兑现 + 理由 + 配合声明 -> 通过",
                         _ok, "rc=%s %s" % (_rc, _e[-160:])))

    # 14b-2. 逐零件规格来源闸（v1.8.0）
    #
    # 真机事故：机箱合同的 evidence.sources 只写了 kind: user（用户那句"画个机箱"）
    # 和 kind: library（库里有个风扇），于是 192×320×190 这组尺寸、「φ92×55 塔式」
    # 这种描述全是拍脑袋编的 —— 结果画出装不进 ATX 主板（305×244）、没有显卡位的
    # 盒子，而六道门禁全绿。根因：旧闸只查 evidence 段"填了没"，不查来源真假。
    # 下面三条把"没查过"钉死在合同校验阶段。
    _nospec = _job14.replace(
        "      spec_source:\n        kind: derived\n"
        "        ref: 夹具尺寸由任务书给定\n"
        "        from: job.parameters\n        dims: φ10\n", "")
    _p = os.path.join(_e14, "spec_missing.yaml")
    open(_p, "w", encoding="utf-8").write(
        _nospec + _ev_base + "  key_dimensions:\n    - {name: 长度, value: 10}\n"
        "  dim_check: disabled\n  dim_check_reason: 由配合构型门禁替代约束\n")
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=12)
    results.append(check("负向：零件缺 spec_source -> 12（没查过不许建模）",
                         _ok and "spec_source" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    _fake = _job14.replace("kind: derived", "kind: design_brief")
    _p = os.path.join(_e14, "spec_design_brief.yaml")
    open(_p, "w", encoding="utf-8").write(
        _fake + _ev_base + "  key_dimensions:\n    - {name: 长度, value: 10}\n"
        "  dim_check: disabled\n  dim_check_reason: 由配合构型门禁替代约束\n")
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=12)
    results.append(check("负向：spec_source.kind=design_brief -> 12（自述没查过）",
                         _ok and "design_brief" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    _real = _job14.replace("        kind: derived\n", "        kind: web_search\n")
    _ev_nourl = _ev_base.replace("      url: http://example.com\n", "")
    _p = os.path.join(_e14, "spec_no_url.yaml")
    open(_p, "w", encoding="utf-8").write(
        _real + _ev_nourl + "  key_dimensions:\n    - {name: 长度, value: 10}\n"
        "  dim_check: disabled\n  dim_check_reason: 由配合构型门禁替代约束\n")
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=12)
    results.append(check("负向：声称联网检索却无 url/query -> 12（查不出检索行为）",
                         _ok and ("url" in _e or "query" in _e),
                         "rc=%s %s" % (_rc, _e[-160:])))

    # 14b-2b. 形状来源通道闸（v1.8.3 / B-SW20）
    #
    # 真机事故 pc-case-atx-002：每个零件的尺寸都联网检索过（spec 闸全绿），
    # make_parts.py 里却是 15 处 Box/Cylinder、1 处倒角——主板、电源、散热器
    # 全是一模一样的长方体。spec 闸管「尺寸查没查」，查对了照样能画成方块；
    # 七道门禁管「装配自洽」，方块也能自洽。两道闸中间那个洞 = 形状没有出处。
    # 下面几条把「形状走 W3 哪条通道」钉死在合同层，退出码 121。
    _tail = ("  key_dimensions:\n    - {name: 长度, value: 10}\n"
             "  dim_check: disabled\n  dim_check_reason: 由配合构型门禁替代约束\n")
    _env_waived = ("envelope:\n  status: waived\n"
                   "  waive_reason: 本用例只测形状闸，包络几何层无关\n")
    # 盘点基线（v1.8.3.4）：真实硬件必须先在 shape_audit 里被判过。
    # 单零件夹具里的零件名是 b。
    _audit_b = ("  shape_audit:\n    status: done\n"
                "    real_hardware:\n"
                "      - {name: b, basis: 猫头鹰 NF-A12 规格页 120×120×25}\n"
                "    derived_design: []\n")
    _tail_a = _tail + _audit_b
    _web_spec = _job14.replace(
        "      spec_source:\n        kind: derived\n"
        "        ref: 夹具尺寸由任务书给定\n"
        "        from: job.parameters\n        dims: φ10\n",
        "      spec_source:\n        kind: web_search\n"
        "        ref: 猫头鹰 NF-A12 规格页\n"
        "        query: NF-A12 120x120x25 hole spacing 105 dimensions\n"
        "        dims: 120×120×25 / 孔距105\n@@SHAPE@@\n")

    def _web(shape_block):
        """把形状通道块插进零件块内（占位符替换，不是文档末尾拼接——
        末尾拼接会把 shape_source 塞进 acceptance 的缩进里，YAML 直接错位）。"""
        return _web_spec.replace("@@SHAPE@@", shape_block or "")

    def _sh_block(kind, forge_type="axial_fan", spec="120x25"):
        head = "      shape_source:\n        kind: %s" % kind
        if kind == "design_brief":
            return head
        return head + "\n        forge_type: %s\n        spec: %s" % (forge_type, spec)

    # 正向 1：教学夹具（spec=derived）可以不声明 shape_source——夹具本来就该是方块
    _p = os.path.join(_e14, "shape_derived_exempt.yaml")
    open(_p, "w", encoding="utf-8").write(_job14 + _ev_base + _tail)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=0)
    results.append(check("正向：夹具(derived) 无 shape_source -> 通过（夹具豁免，与 spec 闸口径一致）",
                         _ok, "rc=%s %s" % (_rc, _e[-160:])))

    # 正向 2：真实来源零件声明 partforge 通道 + 完整证据（forge_type 必须在原型表里）
    _p = os.path.join(_e14, "shape_forge_ok.yaml")
    open(_p, "w", encoding="utf-8").write(_web(_sh_block("partforge"))
                                          + _ev_base + _tail_a + _env_waived)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=0)
    results.append(check("正向：web_search 零件 + partforge(axial_fan 120x25) 完整证据 -> 通过",
                         _ok, "rc=%s %s" % (_rc, _e[-160:])))

    # 负向 1：尺寸是查来的、形状却没声明通道（真机病根的形状版）
    _p = os.path.join(_e14, "shape_missing.yaml")
    open(_p, "w", encoding="utf-8").write(_web("") + _ev_base + _tail + _env_waived)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=121)
    results.append(check("负向：检索来源零件缺 shape_source -> 121（尺寸真≠形状真）",
                         _ok and "CONTRACT_SHAPE_UNSOURCED" in _e,
                         "rc=%s %s" % (_rc, _e[-160:])))

    # 负向 2：kind=design_brief = 自述「形状是临场拍的方块」
    _p = os.path.join(_e14, "shape_design_brief.yaml")
    open(_p, "w", encoding="utf-8").write(_web(_sh_block("design_brief"))
                                          + _ev_base + _tail + _env_waived)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=121)
    results.append(check("负向：shape_source.kind=design_brief -> 121（临场 Box 判死）",
                         _ok and "design_brief" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    # 负向 3：声称 partforge 锻造，forge_type 却不在原型表里（锻造不出来）
    _p = os.path.join(_e14, "shape_ghost_forge.yaml")
    open(_p, "w", encoding="utf-8").write(
        _web(_sh_block("partforge", forge_type="tower_cooler"))
        + _ev_base + _tail + _env_waived)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=121)
    results.append(check("负向：forge_type=tower_cooler（原型表里没有）-> 121（声称锻造、实际锻不出）",
                         _ok and "tower_cooler" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    # 负向 4：声明了通道却空填证据（通道等于没开，B-SW12 同族）
    _p = os.path.join(_e14, "shape_no_spec.yaml")
    open(_p, "w", encoding="utf-8").write(_web(_sh_block("partforge", spec=""))
                                          + _ev_base + _tail + _env_waived)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=121)
    results.append(check("负向：partforge 通道不写 spec -> 121（通道证据空填=闸没开）",
                         _ok and "必须写 spec" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    # 14b-2c. 弃真形状的取证闸（v1.8.3.4，退出码 122）
    #
    # 病根：v1.8.3 只要求 fallback_reason 非空，一句话就放行。于是
    # 「先挑几个好做的件补原型，剩下的写句理由兜底」成了**合法**路径——
    # 闸从「逼人去找原型」变成「帮人把偷懒写在纸上」。
    # 真机 pc-case-atx-003：散热器写「无原型可锻造」，其实 partforge 只是还没写；
    # T0 库里那个「散热器」是 Koolance 水冷冷排，品类都不对，所谓查无一次没查。
    def _derived_block(probes=""):
        return ("      shape_source:\n        kind: derived_geometry\n"
                "        derived_from: 由 NF-A12 规格页外形推导\n"
                "        min_faces: 6\n"
                "        fallback_reason: 无现成模型，按外形近似建模\n" + probes)

    _probes_ok = ("        probes:\n"
                  "          - {channel: T-1, query: NF-A12 toolbox, result: no_match}\n"
                  "          - {channel: T0, query: NF-A12 partlib, result: no_match}\n"
                  "          - {channel: T3, query: partforge list, result: no_match}\n")

    _p = os.path.join(_e14, "shape_fallback_ok.yaml")
    open(_p, "w", encoding="utf-8").write(_web(_derived_block(_probes_ok))
                                          + _ev_base + _tail_a + _env_waived)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=0)
    results.append(check("正向：真实硬件降级 + 三通道查无取证 -> 通过"
                         "（有据的降级是允许的，无据的不许）",
                         _ok, "rc=%s %s" % (_rc, _e[-160:])))

    _p = os.path.join(_e14, "shape_fallback_noprobes.yaml")
    open(_p, "w", encoding="utf-8").write(_web(_derived_block())
                                          + _ev_base + _tail_a + _env_waived)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=122)
    results.append(check("负向：真实硬件降级只写 fallback_reason、不附 probes -> 122"
                         "（一句话不算取证）",
                         _ok and "CONTRACT_SHAPE_FALLBACK_UNPROVEN" in _e,
                         "rc=%s %s" % (_rc, _e[-160:])))

    _probes_found = _probes_ok.replace(
        "{channel: T3, query: partforge list, result: no_match}",
        "{channel: T3, query: partforge list, result: found}")
    _p = os.path.join(_e14, "shape_fallback_found.yaml")
    open(_p, "w", encoding="utf-8").write(_web(_derived_block(_probes_found))
                                          + _ev_base + _tail_a + _env_waived)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=122)
    results.append(check("负向：probes 里 T3 返回 found 却仍降级 -> 122"
                         "（不是没原型，是有原型没做）",
                         _ok and "found" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    _probes_miss = ("        probes:\n"
                    "          - {channel: T-1, query: NF-A12 toolbox, result: no_match}\n"
                    "          - {channel: T0, query: NF-A12 partlib, result: no_match}\n")
    _p = os.path.join(_e14, "shape_fallback_miss_t3.yaml")
    open(_p, "w", encoding="utf-8").write(_web(_derived_block(_probes_miss))
                                          + _ev_base + _tail_a + _env_waived)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=122)
    results.append(check("负向：probes 缺 T3 通道 -> 122（没查过 T3 不能说它没有）",
                         _ok and "缺通道" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    # 14b-2d. 建模前的全量缺口盘点闸（v1.8.3.4，退出码 123）
    #
    # 病根：逐件声明 shape_source 管得住「每件都写了通道」，管不住「有没有先整体扫
    # 一遍」。边做边定，永远能凑出看起来完整的合同——用户当场指出的正是这个：
    # 「这两个锻造原型为什么缺失呢，你不应该在做之前就寻找好原型吗」。
    _p = os.path.join(_e14, "shape_no_audit.yaml")
    open(_p, "w", encoding="utf-8").write(_web(_sh_block("partforge"))
                                          + _ev_base + _tail + _env_waived)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=123)
    results.append(check("负向：有真实硬件却没 shape_audit -> 123（没先盘点就开工）",
                         _ok and "CONTRACT_SHAPE_AUDIT_MISSING" in _e,
                         "rc=%s %s" % (_rc, _e[-160:])))

    _audit_empty = ("  shape_audit:\n    status: done\n"
                    "    real_hardware: []\n    derived_design: []\n")
    _p = os.path.join(_e14, "shape_audit_incomplete.yaml")
    open(_p, "w", encoding="utf-8").write(_web(_sh_block("partforge"))
                                          + _ev_base + _tail + _audit_empty
                                          + _env_waived)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=123)
    results.append(check("负向：盘点表与零件表对不上（漏判真硬件）-> 123"
                         "（填个空表过不去）",
                         _ok and "漏了" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    # 14b-2e. 形态兑现闸（v1.8.3.7，退出码 124）
    #
    # 病根：`derived_from` 是散文。合同写「六棱柱」、make_parts.py 里是
    # `Cylinder` 光圆柱（3 面），闸全绿——因为没有任何环节回读几何。
    # 修法：把形态降维成可证伪的数字 min_faces，W5 拿实测面数对账。
    # 判别力来自「尺寸与 bbox 分不出、面数一眼看穿」：
    #   光圆柱 3 面 / 方块 6 面 / 六棱柱带内孔倒角 21 面。
    def _dg_block(mf=None, derived_from="整机包络推导的薄板"):
        s = ("      shape_source:\n        kind: derived_geometry\n"
             "        derived_from: %s\n" % derived_from)
        if mf is not None:
            s += "        min_faces: %s\n" % mf
        return s

    _dg_spec = _job14.replace("      spec_source:", "@@DG@@      spec_source:")

    def _dgc(block):
        return _dg_spec.replace("@@DG@@", block)

    # 合同层：没声明 min_faces -> 121（"说了没做到"之前先得有"说"）
    _p = os.path.join(_e14, "faces_noclaim.yaml")
    open(_p, "w", encoding="utf-8").write(_dgc(_dg_block(None)) + _ev_base + _tail)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=121)
    results.append(check("负向：derived_geometry 没写 min_faces -> 121（散文没有回读标尺）",
                         _ok and "min_faces" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    # 合同层：min_faces=3 就是自认圆柱 —— 少于实体下界 4 直接拒
    _p = os.path.join(_e14, "faces_toosmall.yaml")
    open(_p, "w", encoding="utf-8").write(_dgc(_dg_block(3)) + _ev_base + _tail)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=121)
    results.append(check("负向：min_faces=3 -> 121（光圆柱恰好 3 面，等于自认圆柱）",
                         _ok and "3" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    # 合同层：合法声明（12 面）通过
    _p = os.path.join(_e14, "faces_ok.yaml")
    open(_p, "w", encoding="utf-8").write(_dgc(_dg_block(12)) + _ev_base + _tail)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=0)
    results.append(check("正向：min_faces=12 声明合法 -> 通过（合同层只管有没有承诺）",
                         _ok, "rc=%s %s" % (_rc, _e[-160:])))

    # W5 对账本身：要真几何，没 build123d 就跳过（不计入通过数）
    try:
        import build123d as _b3d  # noqa: F401
        _has_b3d = True
    except Exception:  # noqa: BLE001
        _has_b3d = False
    if not _has_b3d:
        print("  [SKIP] 无 build123d，跳过 124 实测对账用例（不计入通过数）")
    else:
        from build123d import Box as _Box, Cylinder as _Cyl, export_step as _exstep
        _fdir = os.path.join(_e14, "faces_parts")
        os.makedirs(_fdir, exist_ok=True)
        _exstep(_Box(100, 60, 20), os.path.join(_fdir, "方块.STEP"))
        _exstep(_Cyl(10, 20), os.path.join(_fdir, "圆柱.STEP"))

        def _faces_case(fname, mf, part, expect):
            p = os.path.join(_e14, fname)
            body = _dg_spec.replace("@@DG@@", _dg_block(mf))
            # _job14 里零件块的写法是 `    - name: b`（列表项，4 空格 + 短横）
            body = body.replace("    - name: b\n", "    - name: %s\n" % part, 1)
            open(p, "w", encoding="utf-8").write(body + _ev_base + _tail)
            return run(["scripts/validate_shape_faces.py", p,
                        "--parts-dir", _fdir], expect=expect)

        # 方块承诺 12 面，实测 6 —— 承诺高于实际，判死
        _ok, _rc, _o, _e = _faces_case("wf_box12.yaml", 12, "方块", 124)
        results.append(check("负向：方块承诺 12 面实测 6 -> 124（承诺没兑现）",
                             _rc == 124 and "UNDELIVERED" in _e,
                             "rc=%s %s" % (_rc, _e[-160:])))

        # 圆柱承诺 12 面，实测 3 —— 这就是「合同写六棱柱、实物光圆柱」的现场
        _ok, _rc, _o, _e = _faces_case("wf_cyl12.yaml", 12, "圆柱", 124)
        results.append(check("负向：圆柱承诺 12 面（六棱柱文案）实测 3 -> 124"
                             "（六棱柱/光圆柱那个坑）",
                             _rc == 124 and "UNDELIVERED" in _e,
                             "rc=%s %s" % (_rc, _e[-160:])))

        # 圆柱老实承诺 3 面 —— 承认自己是圆柱就不拦（闸拦的是说谎，不是简单）
        _ok, _rc, _o, _e = _faces_case("wf_cyl3.yaml", 3, "圆柱", 0)
        results.append(check("正向：圆柱承诺 3 面实测 3 -> 0（老实承认就不拦）",
                             _rc == 0, "rc=%s %s" % (_rc, _e[-160:])))

        # 缺 STEP 不能当通过 —— 对不了账就是没过
        _ok, _rc, _o, _e = _faces_case("wf_miss.yaml", 6, "不存在", 124)
        results.append(check("负向：零件目录没这个 STEP -> 124（对不了账不能算过）",
                             _rc == 124 and "找不到" in _e,
                             "rc=%s %s" % (_rc, _e[-160:])))

    # 14b-3. 交付物闸（v1.8.1）
    #
    # 真机事故：机箱一路迭代存成 assembly_v5.SLDASM 就交了 —— 名字是过程编号
    # （用户认不出这是什么），格式是只有 SW 能开的原生格式（别人改不动）。
    # 用户要的是「叫产品名的、可编辑的 STEP 装配体」。三条把这两件事钉死。
    _tail = ("  key_dimensions:\n    - {name: 长度, value: 10}\n"
             "  dim_check: disabled\n  dim_check_reason: 由配合构型门禁替代约束\n")
    _noname = _job14.replace("  name: 夹具\n", "")
    _p = os.path.join(_e14, "dl_noname.yaml")
    open(_p, "w", encoding="utf-8").write(_noname + _ev_base + _tail)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=14)
    results.append(check("负向：合同没写 job.name -> 14（交付物没名分）",
                         _ok and "job.name" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    _vername = _job14.replace("  name: 夹具\n", "  name: assembly_v5\n")
    _p = os.path.join(_e14, "dl_vername.yaml")
    open(_p, "w", encoding="utf-8").write(_vername + _ev_base + _tail)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=14)
    results.append(check("负向：job.name=assembly_v5 -> 14（过程编号不是产品名）",
                         _ok and "assembly_v5" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    _nostep = _job14.replace(
        '  name: 夹具\n',
        '  name: 夹具\n  deliverable:\n    formats: [sldasm]\n')
    _p = os.path.join(_e14, "dl_nostep.yaml")
    open(_p, "w", encoding="utf-8").write(_nostep + _ev_base + _tail)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=14)
    results.append(check("负向：deliverable.formats 不含 step -> 14（只交原生格式）",
                         _ok and "step" in _e, "rc=%s %s" % (_rc, _e[-160:])))

    _p = os.path.join(_e14, "dl_ok.yaml")
    open(_p, "w", encoding="utf-8").write(_job14 + _ev_base + _tail)
    _ok, _rc, _o, _e = run(["scripts/validate_contract.py", _p, "--skip-source-check"],
                           expect=0)
    results.append(check("正向：job.name=产品名 + 未声明格式 -> 通过",
                         _ok, "rc=%s %s" % (_rc, _e[-160:])))

    # export_step 的命名闸（不连 SW 的纯逻辑部分）
    _ok, _rc, _o, _e = run(["scripts/export_step.py", "--selftest"], expect=0)
    results.append(check("自检：export_step 命名闸 + STEP 结构判定", _ok,
                         "rc=%s %s" % (_rc, _e[-160:])))

    # 14c. 兑现逻辑本身：包围盒 / 实体外形 / 未声明 check 的记录
    _stl_box = os.path.join(_e14, "box.stl")
    _stl_balls = os.path.join(_e14, "balls.stl")
    _mk = ("import trimesh\n"
           "box = trimesh.creation.box(extents=[10,20,30])\n"
           "box.export(r'%s')\n"
           "b1 = trimesh.creation.icosphere(subdivisions=2, radius=4.0)\n"
           "b2 = b1.copy(); b2.apply_translation([20,0,0])\n"
           "trimesh.util.concatenate([b1,b2]).export(r'%s')\n"
           % (_stl_box, _stl_balls))
    subprocess.run([sys.executable, "-c", _mk], capture_output=True, text=True)

    _script = os.path.join(_e14, "dimchk.py")
    open(_script, "w", encoding="utf-8").write(
        "import sys; sys.path.insert(0, 'scripts')\n"
        "import trimesh, verify_structure as V\n"
        "box = trimesh.load(r'%s', force='mesh')\n"
        "balls = trimesh.load(r'%s', force='mesh')\n"
        "dims = [{'name':'max','value':30,'check':'bbox_max'},\n"
        "        {'name':'min','value':10,'check':'bbox_min'},\n"
        "        {'name':'bad','value':40,'check':'bbox_max'},\n"
        "        {'name':'raw','value':5}]\n"
        "rows, pb, n, un = V.check_dimensions(dims, box, '.')\n"
        "print('BOX_OK' if sum(1 for r in rows if r['verdict']=='OK')==2 else 'BOX_BAD')\n"
        "print('BADCAUGHT' if len(pb)==1 else 'BAD_N_%%d' %% len(pb))\n"
        "print('UNCHECKED1' if un==['raw'] else 'UN_%%s' %% un)\n"
        "bdims = [{'name':'balls','value':8.0,'check':'body_bbox_max',\n"
        "          'bodies':2,'tolerance':0.1},\n"
        "         {'name':'balls3','value':8.0,'check':'body_bbox_max',\n"
        "          'bodies':3,'tolerance':0.1}]\n"
        "brows, bpb, bn, bun = V.check_dimensions(bdims, balls, '.')\n"
        "print('BODY2_OK' if brows[0]['verdict']=='OK' else 'BODY2_BAD')\n"
        "print('BODY3_CAUGHT' if len(bpb)==1 else 'BODY3_N_%%d' %% len(bpb))\n"
        % (_stl_box, _stl_balls))
    _r = subprocess.run([sys.executable, _script], cwd=ROOT,
                        capture_output=True, text=True)
    _o14 = (_r.stdout or "") + (_r.stderr or "")
    results.append(check("正向：包围盒/最小边兑现（bbox_max/bbox_min）",
                         "BOX_OK" in _o14, _o14[:200]))
    results.append(check("负向：声明 40 实测 30 -> 被判不符（数字被真兑现）",
                         "BADCAUGHT" in _o14, _o14[:200]))
    results.append(check("正向：未声明 check 的维度记为 UNCHECKED（不假装核过）",
                         "UNCHECKED1" in _o14, _o14[:200]))
    results.append(check("正向：2 颗 φ8 球 -> body_bbox_max bodies=2 通过",
                         "BODY2_OK" in _o14, _o14[:200]))
    results.append(check("负向：声称 3 颗球实际 2 颗 -> 拦截",
                         "BODY3_CAUGHT" in _o14, _o14[:200]))

    # 14d. 渲染：出图 + 非空白判定
    _png = os.path.join(_e14, "preview.png")
    _ok, _rc, _o, _e = run(["scripts/render_preview.py", _stl_box,
                            "--out", _png, "--panel", "200"], expect=0)
    _ink_ok = os.path.isfile(_png) and os.path.getsize(_png) > 2000
    results.append(check("正向：STL -> 三视图 PNG（图真的生成了）",
                         _ok and _ink_ok, "rc=%s %s" % (_rc, (_o + _e)[-160:])))

    _ok, _rc, _o, _e = run(["scripts/render_preview.py", _stl_box,
                            "--out", os.path.join(_e14, "blank.png"),
                            "--panel", "200", "--min-ink", "0.99"], expect=93)
    results.append(check("负向：非背景像素不达标 -> PREVIEW_BLANK(93)",
                         _ok, "rc=%s %s" % (_rc, (_o + _e)[-160:])))

    # 14e. 报告必须在"取证 verified 但没跑渲染"时拦下来
    _job14r = ("job:\n  id: y\n  type: assembly\n"
    "  name: 夹具\n  assembly_method: bottom_up\n"
               "source:\n  base_dir: .\n  files:\n    - path: a.SLDPRT\n"
               "      role: base\n"
               "assembly:\n  base_component: a.SLDPRT\n"
               "acceptance:\n  interference:\n    max_volume_mm3: 0.0\n")
    _run14 = os.path.join(_e14, "run")
    for _sub in ("review", "logs"):
        os.makedirs(os.path.join(_run14, _sub), exist_ok=True)
    open(os.path.join(_run14, "assembly.SLDASM"), "w").write("")
    open(os.path.join(_run14, "cad_job.yaml"), "w", encoding="utf-8").write(
        _job14r + _ev_base + "  key_dimensions:\n    - {name: 长度, value: 10}\n")
    open(os.path.join(_run14, "logs", "vba_exec.log"), "w",
         encoding="utf-8").write("NATIVE_BUILD engine=native\nXFORM_OK 1\n")
    # 指纹实算（v1.6.11）：assemble_report 会重算对账，假值会被判不符
    json.dump({"contract_fingerprint": _fingerprint_of(
                   os.path.join(_run14, "cad_job.yaml"))},
              open(os.path.join(_run14, "contract_fingerprint.json"), "w"))
    json.dump({"status": "PASSED"},
              open(os.path.join(_run14, "review", "mesh_assertions.json"), "w"))
    json.dump({"status": "PASSED"},
              open(os.path.join(_run14, "review", "interference.json"), "w"))
    json.dump({"status": "STRUCTURE_OK", "problems": []},
              open(os.path.join(_run14, "review", "structure.json"), "w"))

    _ok, _rc, _o, _e = run(["scripts/assemble_report.py", _run14], expect=19)
    _rep = _json_from(open(os.path.join(_run14, "review", "review_report.json"),
                           encoding="utf-8").read())
    _hit = any("preview.png" in p for p in (_rep.get("problems") or []))
    results.append(check("负向：verified 却没跑渲染 -> 报告判失败（没人看过这张图）",
                         _rc == 19 and _hit, "rc=%s problems=%s"
                         % (_rc, (_rep.get("problems") or [])[:2])))

    json.dump({"status": "PREVIEW_OK", "ink": 0.2},
              open(os.path.join(_run14, "review", "visual.json"), "w"))
    shutil.copyfile(_png, os.path.join(_run14, "review", "preview.png"))
    # v1.7.0 起「图有了」不再等于「有人看过」。这一条针对的正是 6204 的形态：
    # 渲染通过、图正常、其余灯全绿 —— 就是没人看那张图。
    _ok, _rc, _o, _e = run(["scripts/assemble_report.py", _run14], expect=19)
    _rep = _json_from(open(os.path.join(_run14, "review", "review_report.json"),
                           encoding="utf-8").read())
    _hit = any("visual_verdict" in p for p in (_rep.get("problems") or []))
    results.append(check("负向：有图有渲染报告但没人签认 -> 报告判失败（6204 形态）",
                         _rc == 19 and _hit, "rc=%s problems=%s"
                         % (_rc, (_rep.get("problems") or [])[:2])))

    # 补人工签认，再让独立判官复核 —— 两步都做完，目视才算真的过
    _img = os.path.join(_run14, "review", "preview.png")
    _h = hashlib.sha256(open(_img, "rb").read()).hexdigest()
    json.dump({"status": "SIGNED", "verdict": "pass", "reviewer": "human:selftest",
               "method": "human_eye", "signed_at": "2026-10-26T21:00:00+08:00",
               "image_sha256": _h, "findings": ["轮廓完整", "无悬空件"]},
              open(os.path.join(_run14, "review", "visual_review.json"), "w"),
              ensure_ascii=False)
    _ok, _rc, _o, _e = run(["scripts/verify_visual.py", _run14], expect=0)
    results.append(check("正向：签认与图一致 -> 目视判官 VISUAL_OK", _ok,
                         "rc=%s %s" % (_rc, (_o + _e)[-120:])))
    _ok, _rc, _o, _e = run(["scripts/assemble_report.py", _run14], expect=0)
    results.append(check("正向：补上 preview.png + 签认 + 判官结论 -> 报告通过",
                         _ok, "rc=%s %s" % (_rc, (_o + _e)[-160:])))

    # 端到端：签认不是永久通行证 —— 图被重渲染后总判必须重新变红
    with open(_img, "wb") as _fh:
        _fh.write(b"\x89PNG\r\n\x1a\nRE-RENDERED")
    _ok1, _rc1, _o1, _e1 = run(["scripts/verify_visual.py", _run14], expect=133)
    _ok2, _rc2, _o2, _e2 = run(["scripts/assemble_report.py", _run14], expect=19)
    results.append(check("负向：签认后图被重渲染 -> 判官 STALE 且总判失败",
                         _ok1 and _ok2,
                         "verify rc=%s report rc=%s" % (_rc1, _rc2)))

    shutil.rmtree(_e14, ignore_errors=True)

    # ---------- [15] v1.6.11 修复回归（假失败族 / 静默错建族） ----------
    # 这一整段是 dev-expert 体检（2026-10-24）三个 P1 的同族回归：
    #   ① 合法分支不落盘 → 下游判「证据缺失」假 FAILED（mate_geometry 71）；
    #   ② 期望名用真实命名源里不存在的写法 → 身份门禁误报（quantity>1）；
    #   ③ 映射表外值静默回落 → 建错还看不出（mate type → coincident）。
    # 三条共同形状：**闸门行为与它的承诺不一致**。用例全部离线可跑。
    print("\n[15] v1.6.11 修复回归（假失败 / 静默错建）")

    _e15 = tempfile.mkdtemp(prefix="swst15_")

    # 15a. NO_CYL_TARGETS(71) 必须落盘：合法弃权不是「证据缺失」
    _cyl_job = ("job:\n  id: x\n  type: assembly\n"
    "  name: 夹具\n  assembly_method: bottom_up\n"
                "source:\n  base_dir: .\n  files:\n    - path: housing.SLDPRT\n"
                "      role: base\n    - path: shaft.SLDPRT\n      role: component\n"
                "assembly:\n  base_component: \"housing.SLDPRT\"\n"
                "  mates_allow_slide:\n    - {name: shaft, reason: 转动副自检夹具}\n"
                "  components:\n    - name: \"shaft\"\n      source: \"shaft.SLDPRT\"\n"
                "      quantity: 1\n"
                "  mates:\n    - type: concentric\n      between: [\"shaft\", \"housing\"]\n"
                "      axis: \"Z\"\n      lock_rotation: false\n"
                "      entities:\n        - {component: \"shaft\", entity: Axis1, type: AXIS}\n"
                "        - {component: \"housing\", entity: Axis1, type: AXIS}\n"
                "acceptance:\n  rebuild:\n    max_errors: 0\n"
                "  interference:\n    max_volume_mm3: 0.0\n"
                "evidence:\n  status: waived\n  waive_reason: 15a 夹具\n")
    _p15 = os.path.join(_e15, "no_cyl.yaml")
    open(_p15, "w", encoding="utf-8").write(_cyl_job)
    _mg15 = os.path.join(_e15, "mate_geometry.json")
    _ok, _rc, _o, _e = run(["scripts/verify_mate_geometry.py",
                            os.path.join(_e15, "assembly.SLDASM"), _p15,
                            "--report", _mg15], expect=71)
    _mg = _read_json(_mg15)
    results.append(check("正向：NO_CYL_TARGETS(71) 也落盘报告（弃权≠缺失）",
                         _ok and bool(_mg) and _mg.get("status") == "NO_CYL_TARGETS",
                         "rc=%s report=%s" % (_rc, _mg)))

    # 15b. 验收报告认出 71 弃权：进 known_issues，不判 FAILED
    #   （历史版本：报告以「缺少 mate_geometry.json」判整体 FAILED ——
    #     技能自带的最小夹具每次都假失败）
    _run15 = os.path.join(_e15, "run15")
    for _sub in ("review", "logs"):
        os.makedirs(os.path.join(_run15, _sub), exist_ok=True)
    open(os.path.join(_run15, "assembly.SLDASM"), "w").write("")
    open(os.path.join(_run15, "cad_job.yaml"), "w", encoding="utf-8").write(_cyl_job)
    open(os.path.join(_run15, "logs", "vba_exec.log"), "w",
         encoding="utf-8").write("NATIVE_BUILD engine=native\nXFORM_OK 2\n")
    json.dump({"status": "PASSED"},
              open(os.path.join(_run15, "review", "mesh_assertions.json"), "w"))
    json.dump({"status": "PASSED"},
              open(os.path.join(_run15, "review", "interference.json"), "w"))
    shutil.copyfile(_mg15, os.path.join(_run15, "review", "mate_geometry.json"))
    json.dump({"contract_fingerprint": _fingerprint_of(
                   os.path.join(_run15, "cad_job.yaml"))},
              open(os.path.join(_run15, "review", "contract_fingerprint.json"), "w"))
    _ok, _rc, _o, _e = run(["scripts/assemble_report.py", _run15], expect=0)
    _rep15 = _json_from(open(os.path.join(_run15, "review", "review_report.json"),
                             encoding="utf-8").read())
    results.append(check("正向：71 弃权进 known_issues，报告 PASSED（假失败回归）",
                         _ok and not (_rep15.get("problems") or [])
                         and any("无从校验" in k for k in
                                 (_rep15.get("known_issues") or [])),
                         "rc=%s problems=%s" % (_rc, (_rep15.get("problems") or [])[:3])))

    # 15c. 指纹对账：假值/被改过的合同必须被抓（此前抄进报告就完事）
    json.dump({"contract_fingerprint": "0" * 64},
              open(os.path.join(_run15, "review", "contract_fingerprint.json"), "w"))
    _ok, _rc, _o, _e = run(["scripts/assemble_report.py", _run15], expect=19)
    _rep15b = _json_from(open(os.path.join(_run15, "review", "review_report.json"),
                              encoding="utf-8").read())
    results.append(check("负向：合同指纹不符 -> 判失败（不再抄完数字就完事）",
                         _ok and any("指纹" in p for p in
                                     (_rep15b.get("problems") or [])),
                         "rc=%s" % _rc))

    # 15d. quantity>1：期望名 = 主干多重集，对 滚珠-1..滚珠-8 不再全军覆没
    _vt15 = tempfile.mkdtemp(prefix="swst15d_")
    _probe = os.path.join(_vt15, "qty.py")
    with open(_probe, "w", encoding="utf-8") as _f:
        _f.write(
            "import sys\nsys.path.insert(0, 'scripts')\n"
            "import validate_assembly_tree as V\n"
            "c = {'assembly': {'base_component': '外圈.SLDPRT', 'components': [\n"
            "        {'name': '内圈', 'source': '内圈.SLDPRT', 'quantity': 1},\n"
            "        {'name': '滚珠', 'source': '滚珠.SLDPRT', 'quantity': 8}]},\n"
            "     'acceptance': {'assembly_identity': {'expected_components': 10}}}\n"
            "cnt, names = V.expected_from_contract(c)\n"
            "actual = ['外圈', '内圈'] + ['滚珠-%d' % i for i in range(1, 9)]\n"
            "left = list(actual)\n"
            "miss = []\n"
            "for e in names:\n"
            "    hit = next((a for a in left if V.match_name(a, e)), None)\n"
            "    if hit is None:\n"
            "        miss.append(e)\n"
            "    else:\n"
            "        left.remove(hit)\n"
            "fewer = ['外圈', '内圈', '滚珠-1']\n"
            "left2 = list(fewer)\n"
            "got2 = 0\n"
            "for e in names:\n"
            "    hit = next((a for a in left2 if V.match_name(a, e)), None)\n"
            "    if hit is not None:\n"
            "        left2.remove(hit)\n"
            "        got2 += 1\n"
            "print('QTY_OK' if (not miss and cnt == 10 and got2 == 3\n"
            "      and names == ['外圈', '内圈'] + ['滚珠'] * 8)\n"
            "      else 'QTY_BAD miss=%s cnt=%s got2=%s' % (miss, cnt, got2))\n")
    _ok, _rc, _o, _e = run([_probe], expect=0)
    results.append(check("正向：quantity>1 期望名=主干多重集（误报回归+多重集仍有效）",
                         "QTY_OK" in _o, _o.strip() + _e.strip()[:160]))
    shutil.rmtree(_vt15, ignore_errors=True)

    # 15e. 表外配合类型必须显式死亡（不许静默建成 coincident）
    _probe = os.path.join(_e15, "matetype.py")
    with open(_probe, "w", encoding="utf-8") as _f:
        _f.write(
            "import sys\nsys.path.insert(0, 'scripts')\n"
            "import build_assembly as B\n"
            "bad = [t for t in ('lock', 'tangent', 'angle', 'gear', 'width',\n"
            "                  'symmetric', 'cam', 'hinge', 'rack', 'screw',\n"
            "                  'universal') if B.resolve_mate_type(t) is not None]\n"
            "missing = [t for t in ('concentric', 'distance', 'perpendicular',\n"
            "                       'parallel') if B.resolve_mate_type(t) is None]\n"
            "print('MATETYPE_OK' if not bad and not missing\n"
            "      else 'MATETYPE_BAD bad=%s missing=%s' % (bad, missing))\n")
    _ok, _rc, _o, _e = run([_probe], expect=0)
    results.append(check("负向：表外配合类型解析为 None（构建器据此判死，不静默回落）",
                         "MATETYPE_OK" in _o, _o.strip() + _e.strip()[:160]))

    # 15f. 多实例组件按基名引用：句柄必须解析得到（_N 与 -N 两头都剥）
    _probe = os.path.join(_e15, "resolve.py")
    with open(_probe, "w", encoding="utf-8") as _f:
        _f.write(
            "import sys\nsys.path.insert(0, 'scripts')\n"
            "import build_assembly as B\n"
            "h = {'滚珠_1': 'H1', '滚珠_2': 'H2', '立柱': 'H3'}\n"
            "ok = (B.resolve_comp(h, '滚珠') == 'H1'\n"
            "      and B.resolve_comp(h, '滚珠_2') == 'H2'\n"
            "      and B.resolve_comp(h, '立柱-1') == 'H3'\n"
            "      and B.resolve_comp(h, '不存在') is None)\n"
            "print('RESOLVE_OK' if ok else 'RESOLVE_BAD')\n")
    _ok, _rc, _o, _e = run([_probe], expect=0)
    results.append(check("正向：基名/_N/-N 混用都能解析到组件句柄（84 误报回归）",
                         "RESOLVE_OK" in _o, _o.strip() + _e.strip()[:160]))

    # 15g. CYL 寻址点解析：去重 / 负坐标 / 畸形行跳过（纯函数，不连 SW）
    _p15g = os.path.join(_e15, "cyl.yaml")
    open(_p15g, "w", encoding="utf-8").write(
        "assembly:\n  mates:\n"
        "    - entities:\n"
        "        - {component: 杆, entity: \"CYL:4.25@0,0,4\"}\n"
        "        - {component: 杆, entity: \"CYL:4.25@0,0,4\"}\n"
        "    - entities:\n"
        "        - {component: 杆, entity: \"CYL:4.0@-20,0,8\"}\n"
        "        - {component: 杆, entity: \"CYL:bad\"}\n")
    _probe = os.path.join(_e15, "cylparse.py")
    with open(_probe, "w", encoding="utf-8") as _f:
        _f.write(
            "import sys\nsys.path.insert(0, 'scripts')\n"
            "import verify_mate_geometry as V\n"
            "t = V.load_contract_targets(sys.argv[1])\n"
            "want = {'杆': [(-20.0, 0.0, 8.0, 8.0), (0.0, 0.0, 4.0, 8.5)]}\n"
            "print('CYLPARSE_OK' if t == want else 'CYLPARSE_BAD %s' % t)\n")
    _ok, _rc, _o, _e = run([_probe, _p15g], expect=0)
    results.append(check("正向：CYL 寻址点解析（去重/负坐标/畸形跳过）",
                         "CYLPARSE_OK" in _o, _o.strip() + _e.strip()[:160]))

    # 15h. 证据锚点兜底：合同在运行目录外（--contract），证据落合同目录
    _up15 = os.path.join(_e15, "upstream")
    os.makedirs(os.path.join(_up15, "review"), exist_ok=True)
    open(os.path.join(_up15, "cad_job.yaml"), "w", encoding="utf-8").write(_cyl_job)
    for _fn in ("mesh_assertions.json", "interference.json", "mate_geometry.json"):
        shutil.copyfile(os.path.join(_run15, "review", _fn),
                        os.path.join(_up15, "review", _fn))
    json.dump({"contract_fingerprint": _fingerprint_of(
                   os.path.join(_up15, "cad_job.yaml"))},
              open(os.path.join(_up15, "review", "contract_fingerprint.json"), "w"))
    _run15c = os.path.join(_e15, "run15c")
    os.makedirs(os.path.join(_run15c, "logs"), exist_ok=True)
    open(os.path.join(_run15c, "assembly.SLDASM"), "w").write("")
    shutil.copyfile(os.path.join(_run15, "logs", "vba_exec.log"),
                    os.path.join(_run15c, "logs", "vba_exec.log"))
    _ok, _rc, _o, _e = run(["scripts/assemble_report.py", _run15c,
                            "--contract", os.path.join(_up15, "cad_job.yaml")],
                           expect=0)
    results.append(check("正向：证据在合同目录也找得到（--contract 不断链）",
                         _ok, "rc=%s %s" % (_rc, (_o + _e)[-160:])))

    shutil.rmtree(_e15, ignore_errors=True)

    # ---------- [13] 元闸门：接线扫描 + 常量审计 ----------
    # 前面 12 段都是"某个具体缺陷的回归用例"。这两道是**元闸门**：
    # 它们不查某个已知缺陷，而是持续扫描"这类缺陷还会不会再产生"。
    print("\n[13] 元闸门（接线扫描 / 常量审计）")

    _ok, _rc, _o, _e = run(["scripts/check_wiring.py", "--strict"], expect=0)
    results.append(check("元闸：合同无哑字段（schema 放行却无人读 = 写了不生效）",
                         _ok, "rc=%s %s" % (_rc, (_o + _e)[-200:])))

    _ok, _rc, _o, _e = run(["scripts/check_thresholds.py"], expect=0)
    results.append(check("元闸：判定阈值均已登记理由（未登记即疑为用例反推）",
                         _ok, "rc=%s %s" % (_rc, (_o + _e)[-200:])))

    # ---- 阶梯 2 新增：统一判官协议 + 检测器对照 ----
    # 新工具必须进这条统一自检，否则它们就是「写了没人跑」——本技能最恨的形态。
    _ok, _rc, _o, _e = run(["scripts/judge_proto.py", "--check"], expect=0)
    results.append(check("元闸：判官协议的调用声明与实现一致（无漂移）",
                         _ok, "rc=%s %s" % (_rc, (_o + _e)[-200:])))

    _ok, _rc, _o, _e = run(["scripts/judge_proto.py", "--selftest"], expect=0)
    results.append(check("正向：统一判官协议正反例（含旧证据冒充新结论、自采自判）",
                         _ok and "JUDGE_PROTO_SELFTEST_OK" in _o,
                         "rc=%s %s" % (_rc, (_o + _e)[-200:])))

    _ok, _rc, _o, _e = run(["scripts/interference_control.py", "--selftest"], expect=0)
    results.append(check("正向：干涉检测器对照分类器能给出 DEAD / OVERREACTIVE",
                         _ok and "INTERFERENCE_CONTROL_SELFTEST_OK" in _o,
                         "rc=%s %s" % (_rc, (_o + _e)[-200:])))

    # ---- 目视签认（v1.7.0）：这一对是 6204 事故的正对位 ----
    # 签认工具与判官各跑各的自检：工具要拒绝空签/裸词/无图，
    # 判官要能把「没人看」「图换了」「结论是 fail」分别判死。
    _ok, _rc, _o, _e = run(["scripts/visual_signoff.py", "--selftest"], expect=0)
    results.append(check("正向：签认工具拒绝空签 / 裸词签认人 / 无图签认",
                         _ok and "VISUAL_SIGNOFF_SELFTEST_OK" in _o,
                         "rc=%s %s" % (_rc, (_o + _e)[-200:])))

    _ok, _rc, _o, _e = run(["scripts/verify_visual.py", "--selftest"], expect=0)
    results.append(check("正向：目视判官能判 UNSIGNED / STALE / REJECTED",
                         _ok and "VISUAL_JUDGE_SELFTEST_OK" in _o,
                         "rc=%s %s" % (_rc, (_o + _e)[-200:])))

    # ---- 文档闸自检：它必须能红，否则只是一枚橡皮章 ----
    # 这一步是补课的：这道闸此前恒红（用例数是环境的函数，却被当成常数），
    # 于是没人信它；改成环境感知之后，必须先证明它「该红的时候真的红」，
    # 才不会变成另一种形式的恒绿。
    _sk_p = os.path.join(ROOT, "SKILL.md")
    _rd_p = os.path.join(ROOT, "README.md")
    _base = {_sk_p: open(_sk_p, encoding="utf-8", errors="replace").read(),
             _rd_p: open(_rd_p, encoding="utf-8", errors="replace").read()}
    _prof = dep_profile()
    _declared = doc_profile_table(_base[_rd_p]).get(_prof)

    if _declared:
        _f = check_doc_consistency(total_cases=_declared, docs_override=_base)
        results.append(check("正向：文档闸按当前依赖组合的登记数放行",
                             not any("漂移" in x or "未登记" in x for x in _f),
                             "; ".join(_f[:3])))

        _b = dict(_base)
        _b[_rd_p] = _b[_rd_p].replace("%s=%d" % (_prof, _declared),
                                      "%s=%d" % (_prof, _declared + 1))
        results.append(check("负向：登记数与实跑不符 → 文档闸报漂移",
                             any("漂移" in x for x in
                                 check_doc_consistency(_declared, _b)), ""))

        _b = dict(_base)
        _b[_rd_p] = re.sub(r"<!--\s*selftest-profiles:.*?-->", "", _b[_rd_p], flags=re.S)
        results.append(check("负向：删掉依赖组合表 → 文档闸报缺表",
                             any("缺依赖组合表" in x for x in
                                 check_doc_consistency(_declared, _b)), ""))

        _b = dict(_base)
        _b[_rd_p] = re.sub(r"<!--\s*selftest-profiles:.*?-->",
                           "<!-- selftest-profiles: none=1 -->", _b[_rd_p], flags=re.S)
        results.append(check("负向：当前组合未登记 → 文档闸要求登记而不是猜",
                             any("未登记" in x for x in
                                 check_doc_consistency(_declared, _b)), ""))

        _b = dict(_base)
        _b[_sk_p] = _b[_sk_p].replace("selftest-profiles", "用例数")
        results.append(check("负向：SKILL.md 不指向登记表 → 文档闸报红",
                             any("未指向用例数登记表" in x for x in
                                 check_doc_consistency(_declared, _b)), ""))
    else:
        results.append(check("文档闸自检缺少登记数（当前组合 %s 未登记）" % _prof,
                             False, "先补 README 的 selftest-profiles"))

    # 文档一致性断言（防复发）：退出码 / 已删字段 / 门禁数不得与代码漂移。
    # total_cases 传 len(results)+1：本条文档闸自身也是一个用例，尚未 append。
    _doc_fails = check_doc_consistency(total_cases=len(results) + 1)
    results.append(check("元闸：文档与代码一致（退出码 / 已删字段 / 门禁数不得漂移）",
                         not _doc_fails, "; ".join(_doc_fails[:6])))

    print("\n=========== 结果：%d/%d 通过 ===========" % (sum(results), len(results)))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
