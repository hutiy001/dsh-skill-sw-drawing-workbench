# -*- coding: utf-8 -*-
"""不用宏，做干涉检查（原生 comtypes），产出与宏**同词汇**的日志行。

## 定位：这是"生产者"，不是"裁判"

`validate_interference.py` 是唯一裁判（退出码 16/17），它只读日志里的四行：

    INTERFERENCE_COUNT=<n>
    INTERFERENCE_MAX_VOLUME_MM3=<v|UNKNOWN>
    INTERFERENCE_TREAT_COINCIDENCE=<true|false>
    INTERFERENCE_VOLUME_SOURCE=<sw|unknown>

宏路径由 `interference_check.bas` 写这四行；宏引擎失效后这个数据源就断了，
`validate_interference.py` 必然报 17（结果缺失）。本脚本把这一环补回来，
**仍然只写日志**，不另立一套判定——一门手艺两个裁判，迟早互相打脸。

所以：**本脚本退出 0 只代表"检测跑完了、日志写了"，不代表"没有干涉"。**
有没有干涉，看 `validate_interference.py` 的退出码。

## 三条真机纪律

1. `IAssemblyDoc.InterferenceDetectionManager` 是 propget，comtypes 直接取属性即可。
2. **必须先设 `TreatCoincidenceAsInterference` 再调 `GetInterferences`**。
   本装配体有 8 条重合配合，重合面若被当成干涉，一次就报 8 处假阳性。
   默认值实测为 `False`，但不能靠默认——宏合约里写了就照合约设。
3. `GetInterferences()` 在 comtypes 下返回 `None`（变体数组没被封送回来），
   计数要单独调 `GetInterferenceCount()`。别用返回值长度判数量。

## 用法

    python scripts/probe_interference.py <装配体.SLDASM> [<合同.yaml>] \
           [--log <vba_exec.log>] [--report r.json]

退出码（90-99 号段）：
    0   检测跑完，日志已写（**不表示无干涉**）
    96  装配体打不开
    97  检测接口调用失败（没写日志行 → 下游会报 17，fail-closed）
"""

from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sw_native as N
from logio import EVIDENCE_INTERFERENCE_PROBE, review_report_path

EXIT_OK = 0
EXIT_OPEN_FAILED = 96
EXIT_DETECT_FAILED = 97

SW_DOC_ASSEMBLY = 2


def log(msg: str):
    print(str(msg), flush=True)


def contract_settings(contract_path):
    """从合同取 max_volume_mm3 / treat_coincidence_as_interference。"""
    out = {"max_volume_mm3": 0.0, "treat_coincidence": False, "loaded": False}
    if not contract_path or not os.path.isfile(contract_path):
        return out
    try:
        import yaml
    except ImportError:
        log("WARN pyyaml 未安装，合同设置跳过（按默认 0.0 / false）")
        return out
    try:
        with open(contract_path, encoding="utf-8") as fh:
            contract = yaml.safe_load(fh) or {}
    except Exception as exc:
        log("WARN 合同解析失败：%s" % str(exc)[:80])
        return out
    acc = (contract.get("acceptance") or {})
    inter = acc.get("interference") or {}
    if isinstance(inter.get("max_volume_mm3"), (int, float)):
        out["max_volume_mm3"] = float(inter["max_volume_mm3"])
    if isinstance(inter.get("treat_coincidence_as_interference"), bool):
        out["treat_coincidence"] = inter["treat_coincidence_as_interference"]
    out["loaded"] = True
    return out


def interference_volume_mm3(intf):
    """单个干涉的体积（mm³）。拿不到就返回 None —— 调用方必须按 UNKNOWN 处理。"""
    try:
        body = intf.GetInterferenceBody()
    except Exception:
        return None
    if body is None:
        return None
    for route in (lambda: body.GetMassProperties(1.0),
                  lambda: body.IMassProperties):
        try:
            mp = route()
        except Exception:
            continue
        if isinstance(mp, (list, tuple)) and len(mp) >= 4:
            try:
                return abs(float(mp[3])) * 1e9       # 索引 3 = 体积，单位 m³
            except (TypeError, ValueError):
                continue
    return None


def describe(intf):
    """尽量给出干涉涉及的组件名，拿不到就返回空列表。"""
    names = []
    try:
        comps = intf.Components
    except Exception:
        return names
    if not isinstance(comps, (list, tuple)):
        return names
    for c in comps:
        nm = N._prop(c, "Name2")
        if nm:
            names.append(str(nm))
    return names


def detect(mgr, treat_coincidence, log=log):
    """跑一次检测，返回 {count, max_volume_mm3, volume_source, pairs}。

    单独抽出来是为了能被**离线**测试——尤其是那个"有干涉反而抛 KeyError"
    的不对称行为，它必须被夹具钉住（见 selftest 第 [3] 组）。
    """
    out = {"count": None, "max_volume_mm3": None, "volume_source": "unknown",
           "pairs": [], "trigger_error": None}

    try:
        mgr.TreatCoincidenceAsInterference = bool(treat_coincidence)
        log("MANAGER treat_coincidence_set=%s" % bool(treat_coincidence))
    except Exception as exc:
        log("WARN 无法设置 TreatCoincidenceAsInterference：%s" % str(exc)[:80])

    # ★ `GetInterferences()` 是**触发器**：必须调它才会真正算。
    #   但它有一个恶心的不对称行为（2026-10-23 真机）：
    #     · 无干涉时 → 返回 None，安静；
    #     · 有干涉时 → 抛 `KeyError: 9`（comtypes 封送不了 VT_DISPATCH 变体数组）。
    #   所以"捕获异常"绝对不能当成"检测失败"：那等于**恰好在有干涉时报失败**，
    #   而没干涉时一切正常——一个只有好消息能通过的假门禁。
    #   正确做法：吞掉 KeyError，再单独问 GetInterferenceCount()。
    arr = None
    try:
        arr = mgr.GetInterferences()
    except KeyError:
        arr = None                      # 有干涉但明细拿不到：只丢明细，不丢计数
    except Exception as exc:
        out["trigger_error"] = str(exc)[:120]
        log("WARN GetInterferences 异常（降级为只报计数）：%s" % out["trigger_error"])

    out["count"] = int(mgr.GetInterferenceCount())

    if out["count"]:
        if isinstance(arr, (list, tuple)):
            vols = []
            for intf in arr:
                v = interference_volume_mm3(intf)
                nm = describe(intf)
                out["pairs"].append({"components": nm,
                                     "volume_mm3": None if v is None else round(v, 4)})
                if v is not None:
                    vols.append(v)
            if vols and len(vols) == len(arr):
                out["max_volume_mm3"], out["volume_source"] = max(vols), "sw"

        # ★ ExportResults 回退（2026-11-04）：
        #   comtypes 下 GetInterferences() 恒定抛 KeyError: 9（变体数组封送失败），
        #   明细和体积都拿不到，门禁只能得到 UNKNOWN → 一律判失败。
        #   但 InterferenceDetectionManager.ExportResults(path, True) 能正常导出
        #   CSV（UTF-16 编码）。这是唯一可用的体积来源。
        if not out["pairs"] or out["max_volume_mm3"] is None:
            try:
                import tempfile
                fd, tmp = tempfile.mkstemp(suffix=".csv")
                os.close(fd)
                try:
                    mgr.ExportResults(tmp, True)
                    raw = open(tmp, "rb").read()
                    txt = None
                    for enc in ("utf-16", "utf-16-le", "gbk", "utf-8"):
                        try:
                            t = raw.decode(enc)
                            if ("干涉" in t) or ("Interference" in t):
                                txt = t
                                break
                        except Exception:
                            continue
                    if txt:
                        vols = []
                        for line in txt.splitlines()[1:]:
                            parts = [q.strip() for q in line.split(",")]
                            if len(parts) < 4:
                                continue
                            try:
                                v = float(parts[1])
                            except Exception:
                                continue
                            vols.append(v)
                            out["pairs"].append({
                                "components": [parts[2], parts[3]],
                                "volume_mm3": round(v, 4)})
                        if vols:
                            out["max_volume_mm3"] = max(vols)
                            out["volume_source"] = "export"
                            log("VOLUME_FROM_EXPORT max=%.4f 条数=%d"
                                % (max(vols), len(vols)))
                finally:
                    try:
                        os.remove(tmp)
                    except Exception:
                        pass
            except Exception as exc:
                log("WARN ExportResults 回退失败：%s" % str(exc)[:120])

        log("INTERFERENCE_DETAIL pairs=%d 明细%s"
            % (out["count"], "可得" if out["pairs"] else "不可得（变体数组封送失败）"))
        for row in out["pairs"][:12]:
            log("  PAIR %s volume_mm3=%s"
                % ("+".join(row["components"]) or "?", row["volume_mm3"]))
    else:
        out["max_volume_mm3"], out["volume_source"] = 0.0, "sw"
    return out


def run(asm_path, contract_path, log_path, report_path) -> int:
    if not os.path.isfile(asm_path):
        log("FATAL INTERFERENCE_OPEN_FAILED 装配体不存在：%s" % asm_path)
        return EXIT_OPEN_FAILED

    try:
        sw, how = N.connect()
    except Exception as exc:
        log("FATAL INTERFERENCE_OPEN_FAILED 连不上 SW：%s" % exc)
        return EXIT_OPEN_FAILED
    log("CONNECTED how=%s" % how)

    try:
        sw.OpenDoc6(asm_path, SW_DOC_ASSEMBLY, 1, "", 0, 0)
    except Exception as exc:
        log("FATAL INTERFERENCE_OPEN_FAILED OpenDoc6: %s" % exc)
        return EXIT_OPEN_FAILED
    doc = sw.IActiveDoc2
    if doc is None or doc.GetType() != SW_DOC_ASSEMBLY:
        log("FATAL INTERFERENCE_OPEN_FAILED 打开后不是装配体（type=%s）"
            % (doc.GetType() if doc is not None else None))
        return EXIT_OPEN_FAILED

    asm = doc.QueryInterface(N.load_typelib().IAssemblyDoc)
    ncomp = len(N.components(asm, doc=doc))
    log("ASM_OPEN comps=%d title=%s" % (ncomp, N.doc_title(doc)))

    # ★ 必须先 resolve_lightweight（v1.6.11）：轻量化/压缩状态的组件不加载
    #   完整几何，InterferenceDetectionManager 对它**静默返回 0** —— 整条链
    #   永远"无干涉"，而装配明明可能是错的。check_dof 早有这么一句，探针
    #   原先没有；生产者漏了这一步，裁判读到的就是干净利落的 0。
    N.resolve_lightweight(doc)
    log("LIGHTWEIGHT_RESOLVED comps=%d" % ncomp)

    cfg = contract_settings(contract_path)
    log("CONTRACT max_volume_mm3=%s treat_coincidence=%s loaded=%s"
        % (cfg["max_volume_mm3"], cfg["treat_coincidence"], cfg["loaded"]))

    try:
        mgr = asm.InterferenceDetectionManager
    except Exception as exc:
        log("FATAL INTERFERENCE_DETECT_FAILED 取不到检测管理器：%s" % exc)
        return EXIT_DETECT_FAILED
    if mgr is None:
        log("FATAL INTERFERENCE_DETECT_FAILED 检测管理器为 None")
        return EXIT_DETECT_FAILED

    # ★ 顺序不能反：先设开关，再算（detect() 内部保证这个次序）。
    try:
        res = detect(mgr, cfg["treat_coincidence"])
    except Exception as exc:
        log("FATAL INTERFERENCE_DETECT_FAILED %s" % exc)
        try:
            mgr.Done()
        except Exception:
            pass
        return EXIT_DETECT_FAILED
    count = res["count"]
    max_vol = res["max_volume_mm3"]
    vol_source = res["volume_source"]
    pairs = res["pairs"]

    try:
        mgr.Done()      # 必须释放，否则下一次检测拿不到结果
    except Exception:
        pass

    # ---- 写日志行（与宏同词汇；append，不覆盖构建日志）----
    lines = [
        "INTERFERENCE_COUNT=%d" % count,
        "INTERFERENCE_MAX_VOLUME_MM3=%s"
        % ("UNKNOWN" if max_vol is None else "%.6f" % max_vol),
        "INTERFERENCE_TREAT_COINCIDENCE=%s"
        % ("true" if cfg["treat_coincidence"] else "false"),
        "INTERFERENCE_VOLUME_SOURCE=%s" % vol_source,
    ]
    if log_path:
        d = os.path.dirname(log_path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write("\n# ---- native interference %s ----\n"
                     % time.strftime("%Y-%m-%d %H:%M:%S"))
            for ln in lines:
                fh.write(ln + "\n")
        log("LOG_APPENDED %s" % log_path)
    for ln in lines:
        log(ln)

    if report_path:
        d = os.path.dirname(report_path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump({"assembly": asm_path, "components": ncomp,
                       "count": count, "max_volume_mm3": max_vol,
                       "volume_source": vol_source,
                       "treat_coincidence": cfg["treat_coincidence"],
                       "pairs": pairs}, fh, ensure_ascii=False, indent=2)
        log("REPORT %s" % report_path)

    # 注意：这里**不判失败**。有没有干涉由 validate_interference.py 判。
    if count == 0 and ncomp < 2:
        # 空真防护：组件数不足 2 时"零干涉"是什么都没比。多数情况下身份门禁
        # 会先拦下单组件装配，但这里留痕，别让降级路径悄悄吞掉诊断信息。
        log("WARN INTERFERENCE_VACUOUS comps=%d：组件数不足 2，零干涉是空真通过"
            % ncomp)
    log("INTERFERENCE_PRODUCED count=%d（判定权在 validate_interference.py）"
        % count)
    return EXIT_OK


def selftest() -> int:
    """离线验合同取值与"拿不到体积必须降级成 UNKNOWN"这两条。"""
    fails = []
    import tempfile

    def check(label, cond, extra=""):
        print(("  ✓ " if cond else "  ✗ ") + label + (("  " + extra) if extra else ""))
        if not cond:
            fails.append(label)

    tmp = tempfile.mkdtemp(prefix="intf_")

    # 1) 合同缺失 → 默认 max_volume=0.0 / treat_coincidence=False（fail-closed）
    cfg = contract_settings(None)
    check("无合同 → 默认 0.0/false",
          cfg["max_volume_mm3"] == 0.0 and cfg["treat_coincidence"] is False
          and cfg["loaded"] is False)

    # 2) 合同显式写 true/false 都要能读到
    try:
        import yaml  # noqa: F401
        c1 = os.path.join(tmp, "c1.yaml")
        with open(c1, "w", encoding="utf-8") as fh:
            fh.write("acceptance:\n  interference:\n"
                     "    max_volume_mm3: 0.0\n"
                     "    treat_coincidence_as_interference: true\n")
        cfg = contract_settings(c1)
        check("合同读 treat_coincidence=True",
              cfg["treat_coincidence"] is True and cfg["loaded"] is True,
              "got=%s" % cfg["treat_coincidence"])
    except ImportError:
        check("合同读 treat_coincidence=True", True, "SKIP 无 pyyaml")

    # 3) 体积拿不到 → None（调用方必须转 UNKNOWN，不能当 0）
    class _Bad:
        def GetInterferenceBody(self):
            raise RuntimeError("nope")

    class _NoneBody:
        def GetInterferenceBody(self):
            return None

    check("干涉体异常 → None", interference_volume_mm3(_Bad()) is None)
    check("干涉体为 None → None", interference_volume_mm3(_NoneBody()) is None)

    # 4) 组件名拿不到时必须返回空列表而不是抛异常
    class _NoComps:
        pass

    check("无 Components 属性 → []", describe(_NoComps()) == [])

    # 5) ★ 最重要的一条：**有干涉时 GetInterferences 会抛 KeyError**。
    #    如果 detect() 把这个异常当成"检测失败"，就会形成一个"只有没干涉才通过"
    #    的假门禁——真出问题时反而报错。必须仍然拿到 count。
    class _MgrWithInterference:
        def __init__(self):
            self.TreatCoincidenceAsInterference = True

        def GetInterferences(self):
            raise KeyError(9)          # 真机：comtypes 封送 VT_DISPATCH 数组失败

        def GetInterferenceCount(self):
            return 3

    quiet = {"log": lambda m: None}
    r = detect(_MgrWithInterference(), False, quiet["log"])
    check("GetInterferences 抛 KeyError 仍拿到 count=3",
          r["count"] == 3, "got=%s" % r["count"])
    check("明细不可得时体积降级 UNKNOWN（fail-closed）",
          r["max_volume_mm3"] is None and r["volume_source"] == "unknown",
          "vol=%s src=%s" % (r["max_volume_mm3"], r["volume_source"]))

    class _MgrClean:
        def __init__(self):
            self.TreatCoincidenceAsInterference = True

        def GetInterferences(self):
            return None

        def GetInterferenceCount(self):
            return 0

    r2 = detect(_MgrClean(), False, quiet["log"])
    check("无干涉 → count=0 且体积=0.0",
          r2["count"] == 0 and r2["max_volume_mm3"] == 0.0
          and r2["volume_source"] == "sw")

    class _MgrDead:
        def __init__(self):
            self.TreatCoincidenceAsInterference = True

        def GetInterferences(self):
            return None

        def GetInterferenceCount(self):
            raise RuntimeError("接口没了")

    try:
        detect(_MgrDead(), False, quiet["log"])
        dead_raised = False
    except Exception:
        dead_raised = True
    check("GetInterferenceCount 失败 → 抛异常（交上层判 97，不静默）", dead_raised)

    for name in os.listdir(tmp):
        try:
            os.remove(os.path.join(tmp, name))
        except OSError:
            pass
    try:
        os.rmdir(tmp)
    except OSError:
        pass

    if fails:
        print("INTERFERENCE_NATIVE_SELFTEST_FAILED %d 项" % len(fails))
        return 1
    print("INTERFERENCE_NATIVE_SELFTEST_OK")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    pos, log_path, report_path = [], None, None
    i = 0
    while i < len(argv):
        if argv[i] == "--log" and i + 1 < len(argv):
            log_path = argv[i + 1]
            i += 2
        elif argv[i] == "--report" and i + 1 < len(argv):
            report_path = argv[i + 1]
            i += 2
        else:
            pos.append(argv[i])
            i += 1
    if not pos:
        sys.stderr.write(__doc__ or "")
        return EXIT_OPEN_FAILED
    asm = pos[0]
    contract = pos[1] if len(pos) > 1 else None
    if log_path is None:
        log_path = os.path.join(os.path.dirname(os.path.abspath(asm)),
                                "logs", "vba_exec.log")
    if report_path is None and contract:
        # 探针只产「原始测量」（count / max_volume / pairs），没有 status 字段；
        # 判定归 validate_interference.py。两者分文件，否则同一路径互相覆盖，
        # assemble_report 读到探针那份就会报「干涉检查未通过: None」这种假失败。
        report_path = review_report_path(contract, EVIDENCE_INTERFERENCE_PROBE)
    return run(asm, contract, log_path, report_path)


if __name__ == "__main__":
    sys.exit(main())
