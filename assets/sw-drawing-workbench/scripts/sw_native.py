# -*- coding: utf-8 -*-
"""SW2024 原生 COM 装配层 —— 完全不经过 VBA 宏引擎。

## 为什么需要它

2026-10-23 真机实测：本机 SW 的宏引擎整段失效——任意 `.swb`（含 6 行对照宏、
含此前原封跑通过的宏）`RunMacro` 恒返回 False、`RunMacro2` 的 err=0、宏日志
一行不写；与此同时 COM 查询一切正常。**宏引擎坏了，API 没坏。**

所以装配链路可以绕开 VBA，直接调 `IAssemblyDoc`。本模块就是那一层。

## 设计约束（每条都对应一次真机事故，改之前先读 api_quirks §22）

1. **只用 comtypes**，不混 pywin32：两边接口指针互不兼容。
2. **变换必须走 `sw_math.create_transform`**：comtypes 把 `CreateTransform` 的
   `double*` 按裸指针封送，SW 只读到第一个元素，其余读未初始化内存
   （组件被甩到 2.1e+271 mm）。详见 sw_math.py 头注释。
3. **枚举组件只能走特征树**（`components()`）：`IGetComponents(True, i)` 在
   comtypes 下**忽略下标**，连取 1..8 全返同一个组件，继续取下标还会把服务端
   打崩（0x800706BE）；`GetComponents()` 抛 `KeyError: 9`。特征树里每个组件是
   一个 "Reference" 特征，`GetSpecificFeature2()` 直出 `IComponent2`。
   已知名字时 `GetComponentByName()` 更直接。
4. **插入组件前必须先把零件打开**（`OpenDoc6`），并且**装配体必须是活动文档**。
   否则 `AddComponent5` 静默返回 None、组件数不变、文档数也不变——两个客户端
   表现一致，是 SW 的行为。旧 VBA 宏里的"回退 2"说的就是这件事。
5. **绝不调用 `CloseAllDocuments`**：COM 拉起的实例在最后一个文档关闭时自毁。
6. **位姿核对一律用 `GetTotalTransform`**，不看自己刚写进 `Transform2` 的值。
7. `GetSuppression2()` 的枚举（`swconst.tlb` 实测）：
   `1=Lightweight`、`2=FullyResolved`、`4=FullyLightweight`。
   **2 不是轻化**（v1.5.1 之前记反了）。
8. **几何枚举的三个坑**（`_bodies` / `_faces` / `cyl_radius_mm`，api_quirks §22）：
   - `GetBodies2(0, False)` 抛 `KeyError: 9`，只能 `EnumBodies3(0, False)`；
     且 `IEnumBodies2.Next(1)` 返回 **list `[<IBody2>, <fetched>]`**。
   - `ISurface.IsCylinder` / `IsPlane` 是**方法不是属性**，必须 `sf.IsCylinder()`；
     写成 `bool(sf.IsCylinder)` 会让每个面都"是圆柱面"。
   - `IGetBox()` 要 body 入参、只返回 1 个 float；面包围盒走 `GetBox()`。
9. **选中数必须查 `doc.SelectionManager.GetSelectedObjectCount2(-1)`**：
   `IModelDoc2` 上没有这个方法（AttributeError）。
10. `swAddMateError_NoError = 1`，**不是 0**；配合失败时先按 `swconst.tlb` 的
    真实枚举读（`mate_err_name()`），别把 1 当"选错实体"。

## 用法

    sw = sw_native.connect()
    doc, asm = sw_native.new_assembly(sw)
    comp, route = sw_native.add_component(sw, asm, doc, part_path)
    sw_native.set_placement(sw, comp, sw_native.matrix16((0, 0, 60), (10, 17.321, 8)), asm)

离线自检（不连 SW）：

    python scripts/sw_native.py --selftest
"""

from __future__ import annotations

import math
import os
import subprocess
import sys

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
SW_DOC_ASSEMBLY = 2

MATE_COINCIDENT = 0
MATE_CONCENTRIC = 1
MATE_DISTANCE = 5
MATE_PERPENDICULAR = 2
MATE_PARALLEL = 4

MATE_ALIGN_ALIGNED = 0
MATE_ALIGN_ANTI_ALIGNED = 1
MATE_ALIGN_CLOSEST = 2

SAVE_AS_CURRENT_VERSION = 0
SAVE_AS_OPTIONS_SILENT = 1

# swComponentSuppressionState_e（swconst.tlb 实测）
COMP_LIGHTWEIGHT = 1
COMP_FULLY_RESOLVED = 2
COMP_FULLY_LIGHTWEIGHT = 4

TEMPLATE_CANDIDATES = [
    r"C:\ProgramData\SOLIDWORKS\SOLIDWORKS 2024\templates\gb_assembly.asmdot",
    r"C:\ProgramData\SolidWorks\SOLIDWORKS 2024\templates\gb_assembly.asmdot",
    r"C:\ProgramData\SOLIDWORKS\SOLIDWORKS 2024\templates\assembly.asmdot",
    r"C:\ProgramData\SolidWorks\SOLIDWORKS 2024\templates\assembly.asmdot",
]

TLB_CANDIDATES = [
    r"F:\SW\SOLIDWORKS\sldworks.tlb",
    r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\sldworks.tlb",
]


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------
def array_to_matrix(a16):
    """16 元数组 → (3x3 行主序旋转矩阵, 平移米)。

    ★★ 数组里的 9 个旋转元素是**列主序**：`a[0..2]` 是矩阵的第一**列**
    `(R11, R21, R31)`，不是第一行。这条被真机反复钉死，详见 api_quirks §24：

      · 写成行主序 → `CreateTransform` 施加的是**转置**旋转；
      · 而 `GetTotalTransform().ArrayData` 又把同一个转置读回来，所以
        「写进去 == 读出来」，自检全绿、位姿核对 0.000mm 偏差，
        唯独零件在空间里其实是镜像的姿态；
      · 表现：配合把零件搬到与孔位无关的奇怪位置，装配体整体呈镜像，
        能动性探针全灭。

    宏模板 `dof_probe.bas` 里的 `r11 = a(0): r21 = a(1)` 就是列主序读法。
    """
    R = [[float(a16[j * 3 + i]) for j in range(3)] for i in range(3)]
    t = (float(a16[9]), float(a16[10]), float(a16[11]))
    return R, t


def matrix_to_array(R, t_m, scale: float = 1.0):
    """(3x3 行主序, 平移米) → 16 元数组（旋转块按列主序写）。"""
    a = [0.0] * 16
    for i in range(3):
        for j in range(3):
            a[j * 3 + i] = float(R[i][j])
    a[9] = float(t_m[0])
    a[10] = float(t_m[1])
    a[11] = float(t_m[2])
    a[12] = float(scale)
    return a


def rot_zyx_row(rx_deg, ry_deg, rz_deg):
    """欧拉角 Z-Y-X 内旋（度）→ 3x3 行主序旋转矩阵（数学意义上的 R）。"""
    d2r = math.pi / 180.0
    cx, sx = math.cos(rx_deg * d2r), math.sin(rx_deg * d2r)
    cy, sy = math.cos(ry_deg * d2r), math.sin(ry_deg * d2r)
    cz, sz = math.cos(rz_deg * d2r), math.sin(rz_deg * d2r)
    return [
        [cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx],
        [sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx],
        [-sy, cy * sx, cy * cx],
    ]


def matrix16(rot_deg, t_mm) -> list:
    """(rx,ry,rz) 度 + (x,y,z) 毫米 → 16 元变换数组。

    旋转块按**列主序**序列化（见 array_to_matrix 的说明）。平移单位米，a[12]=缩放。
    """
    rx, ry, rz = (list(rot_deg) + [0.0, 0.0, 0.0])[:3]
    R = rot_zyx_row(rx, ry, rz)
    return matrix_to_array(R, (float(t_mm[0]) / 1000.0,
                               float(t_mm[1]) / 1000.0,
                               float(t_mm[2]) / 1000.0))


def translation_mm(a, base: int = 9):
    return (float(a[base]) * 1000.0, float(a[base + 1]) * 1000.0,
            float(a[base + 2]) * 1000.0)


def to_world_mm(a, p_m):
    """零件坐标点（米）→ 世界坐标（毫米）。手算，不用 MathPoint.MultiplyTransform。"""
    R, t = array_to_matrix(a)
    x, y, z = p_m
    return (
        (R[0][0] * x + R[0][1] * y + R[0][2] * z + t[0]) * 1000.0,
        (R[1][0] * x + R[1][1] * y + R[1][2] * z + t[1]) * 1000.0,
        (R[2][0] * x + R[2][1] * y + R[2][2] * z + t[2]) * 1000.0,
    )


def to_part_mm(a, w_mm):
    """世界坐标点（毫米）→ 零件坐标（米）。旋转矩阵正交，逆即转置。

    ★ 配合期免疫位置漂移的关键：配方里的 `CYL:r@x,y,z` 是**插入时刻**的
    世界坐标。配合一旦开始，先前加的配合会把后面的组件拖走，静态世界坐标就
    过期了。所以在插入后立刻把它换算成零件坐标存下来，配合时再用**当前**
    位姿算回世界坐标——组件怎么动都追得上。
    """
    R, t = array_to_matrix(a)
    d = [float(w_mm[k]) / 1000.0 - t[k] for k in range(3)]
    return tuple(
        sum(R[k][i] * d[k] for k in range(3)) for i in range(3)
    )


def rot_z_deg(a) -> float:
    """从变换数组取绕 Z 的角度（度）。列主序：R11=a[0]、R21=a[1]。"""
    R, _ = array_to_matrix(a)
    return math.degrees(math.atan2(R[1][0], R[0][0]))


def dist3(p, q) -> float:
    return math.sqrt(sum((float(p[i]) - float(q[i])) ** 2 for i in range(3)))


def _finite(p) -> bool:
    """GetTotalTransform 偶尔返回脏值（NaN/1e271），必须先过滤再算距离。"""
    try:
        return all(math.isfinite(float(v)) and abs(float(v)) < 1e9 for v in p)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 连接
# ---------------------------------------------------------------------------
_MOD = None


def find_typelib() -> str:
    """发现当前安装的 SolidWorks 类型库。

    优先级：SW_TLB 显式覆盖 → 已知候选路径 → 注册表发现的
    SLDWORKS.exe 所在目录。注册表发现逻辑与 probe_host 共用
    registry_sw_path()，避免 probe 能找到 EXE、连接器却找不到 TLB。
    """
    candidates = []
    env = os.environ.get("SW_TLB")
    if env and env.strip():
        candidates.append(os.path.expandvars(os.path.expanduser(env.strip())))
    candidates.extend(TLB_CANDIDATES)

    # registry_sw_path 定义在本模块后部；运行时调用时已完成模块加载。
    try:
        folder = registry_sw_path()
    except Exception:
        folder = ""
    if folder:
        candidates.append(os.path.join(folder, "sldworks.tlb"))

    seen = set()
    for candidate in candidates:
        if not candidate:
            continue
        path = os.path.abspath(os.path.expandvars(os.path.expanduser(str(candidate))))
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        if os.path.isfile(path):
            return path
    return ""

def load_typelib():
    """加载 SolidWorks 类型库，并在首次导入失败时修复 comtypes 编码缓存。

    comtypes 首次生成包装文件时会在写盘后立即 import。若生成文件头声明
    mbcs、实际字节却是 UTF-8，SyntaxError 会在 GetModule 内部先发生；
    因此必须同时覆盖「导入前检查已有缓存」和「首次生成后失败再修复重试」。
    """
    global _MOD
    if _MOD is not None:
        return _MOD

    import comtypes.client
    tlb = find_typelib()
    if not tlb:
        configured = os.environ.get("SW_TLB", "").strip()
        hint = ("；SW_TLB 指向的文件不存在：%s" % configured) if configured else ""
        raise RuntimeError("找不到 sldworks.tlb%s（可用 SW_TLB 环境变量指定）" % hint)

    # 修复上次运行遗留的包装缓存；无法安全解码时 fail closed。
    _repair_typelib_encoding()
    try:
        module = comtypes.client.GetModule(tlb)
    except (SyntaxError, UnicodeDecodeError) as first_error:
        repaired = _repair_typelib_encoding()
        if not repaired:
            raise RuntimeError(
                "加载 SolidWorks 类型库失败，且未找到可安全修复的 mbcs 包装文件：%s"
                % first_error
            ) from first_error
        try:
            module = comtypes.client.GetModule(tlb)
        except Exception as retry_error:
            raise RuntimeError(
                "修复 comtypes 类型库缓存后重试仍失败：%s" % retry_error
            ) from retry_error

    _MOD = module
    return _MOD

def _decode_typelib_source(raw: bytes) -> str:
    """Strictly decode a generated typelib wrapper without lossy replacement."""
    errors = []
    for encoding in ("utf-8-sig", "mbcs"):
        try:
            return raw.decode(encoding, "strict")
        except (UnicodeDecodeError, LookupError) as exc:
            errors.append("%s: %s" % (encoding, exc))
    raise UnicodeError("UTF-8/mbcs 均无法解码类型库包装文件：" + " | ".join(errors))


def _repair_typelib_encoding():
    """安全修复 comtypes 生成的 SolidWorks 类型库包装文件编码。

    仅处理 SolidWorks typelib LIBID 对应的 _83A33D31*.py 文件，且仅在
    文件头明确声明 mbcs 时处理。先严格尝试 UTF-8（含 BOM），再尝试
    Windows mbcs；不使用 errors='replace'，避免静默破坏中文标识符或注释。
    写入采用同目录临时文件 + os.replace，确保中断时原文件仍完整。
    返回成功修复的文件路径列表；遇到无法安全解码/写入时抛出异常。
    """
    import glob
    import re
    import tempfile

    try:
        import comtypes
        gen_dir = os.path.join(os.path.dirname(comtypes.__file__), "gen")
    except Exception:
        return []
    if not os.path.isdir(gen_dir):
        return []

    repaired = []
    for path in glob.glob(os.path.join(gen_dir, "_83A33D31*.py")):
        with open(path, "rb") as handle:
            raw = handle.read()
        head = raw[:256].decode("ascii", "ignore")
        if not re.search(r"coding[:=]\s*mbcs", head, flags=re.IGNORECASE):
            continue

        decoded = _decode_typelib_source(raw)

        lines = decoded.splitlines(keepends=True)
        changed = False
        for index in range(min(2, len(lines))):
            updated, count = re.subn(
                r"coding[:=]\s*mbcs", "coding: utf-8", lines[index],
                count=1, flags=re.IGNORECASE,
            )
            if count:
                lines[index] = updated
                changed = True
                break
        if not changed:
            continue

        payload = "".join(lines).encode("utf-8")
        temp_path = None
        try:
            fd, temp_path = tempfile.mkstemp(
                prefix="._sw_typelib_", suffix=".tmp", dir=gen_dir
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(temp_path, os.stat(path).st_mode)
            except OSError:
                pass
            os.replace(temp_path, path)
            temp_path = None
            repaired.append(path)
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
    return repaired

def running_sldworks_pids(strict=False) -> list:
    """返回当前正在运行的 SLDWORKS.exe 进程 PID 列表（best-effort，失败返回 []）。

    仅用系统自带的 tasklist，不依赖 psutil/pywin32，避免给 COM 连接增加新依赖。
    """
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe", "/FO", "CSV", "/NH"],
            stderr=subprocess.DEVNULL, text=True, errors="replace")
    except Exception:
        if strict:
            raise
        return []
    pids = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip().strip('"') for p in line.split('","')]
        if len(parts) < 2 or parts[0].lower() != "sldworks.exe":
            continue
        try:
            pids.append(int(parts[1]))
        except ValueError:
            continue
    return sorted(pids)


def connect(visible=None, target_pid=None):
    """Bind only SW2024. Never infer ownership from unrelated processes."""
    import comtypes.client
    SW = load_typelib()
    if visible is None:
        env = os.environ.get("SW_VISIBLE")
        if env is None or not env.strip():
            visible = True          # v1.21.1：默认可见（前台），用户要看建模过程
        else:
            visible = env.strip().lower() in ("1", "true", "yes", "on")
    before = running_sldworks_pids(strict=True)
    if target_pid is None and len(before) > 1:
        raise RuntimeError("Multiple SW sessions; specify target_pid")
    try:
        sw = comtypes.client.GetActiveObject("SldWorks.Application",
                                             interface=SW.ISldWorks)
        how = "attach"
    except OSError as exc:
        # Busy/disconnected servers must not trigger a second activation.
        code = getattr(exc, "hresult", None) or getattr(exc, "winerror", None)
        if code != -2147221021:
            raise
        if target_pid is not None:
            raise RuntimeError("Requested SW session unavailable") from exc
        sw = comtypes.client.CreateObject("SldWorks.Application.32",
                                          interface=SW.ISldWorks)
        how = "create"
    pid = int(sw.GetProcessID())
    if pid <= 0 or str(sw.RevisionNumber()).split(".")[0] != "32":
        raise RuntimeError("Expected a live SW2024 session")
    if target_pid is not None and pid != int(target_pid):
        raise RuntimeError("SW PID mismatch")
    if how == "create":
        if pid not in running_sldworks_pids():
            raise RuntimeError("Cannot confirm SW PID")
        if pid in before:
            how = "attach"
    if how == "create":
        try:
            sw.Visible = bool(visible)
        except Exception:
            pass
    elif visible:
        try:
            sw.Visible = True
        except Exception:
            pass
    return sw, how


# ---------------------------------------------------------------------------
# 文档
# ---------------------------------------------------------------------------
def pick_template() -> str:
    env = os.environ.get("SW_ASM_TEMPLATE")
    if env and os.path.isfile(env):
        return env
    for p in TEMPLATE_CANDIDATES:
        if os.path.isfile(p):
            return p
    try:
        sw, _ = connect(visible=False)
        t = sw.GetUserPreferenceStringValue(196)  # swDefaultTemplateAssembly
        if t and os.path.isfile(str(t)):
            return str(t)
    except Exception:
        pass
    return ""


def doc_title(doc) -> str:
    try:
        return str(doc.GetTitle())
    except Exception:
        return ""


def doc_path(doc) -> str:
    try:
        return str(doc.GetPathName())
    except Exception:
        return ""


def new_assembly(sw, template: str | None = None):
    """新建装配体，返回 (doc, asm)。

    `INewDocument` 的返回值在 comtypes 下映射不过来（恒 None），所以不看返回值，
    改用 `IActiveDoc2` + `GetType()==2` 确认。新建后**显式激活**，否则后续
    `AddComponent5` 会作用在别的文档上而静默失败。
    """
    SW = load_typelib()
    tmpl = template or pick_template()
    if not tmpl or not os.path.isfile(tmpl):
        raise RuntimeError("装配体模板不存在：%r" % tmpl)

    before = documents(sw)
    created = sw.INewDocument(tmpl, 0, 0, 0)
    doc = sw.IActiveDoc2
    if (not doc or doc.GetType() != SW_DOC_ASSEMBLY or doc.GetPathName()
            or not doc_title(doc) or any(same_doc(doc, old) for old in before)):
        raise RuntimeError("No new unsaved assembly")
    if created and not same_doc(created, doc):
        raise RuntimeError("New document differs from active document")
    added = [d for d in documents(sw)
             if not any(same_doc(d, old) for old in before)]
    if len(added) != 1 or not same_doc(added[0], doc):
        raise RuntimeError("Ambiguous new assembly")
    require_active(sw, doc)
    asm = doc.QueryInterface(SW.IAssemblyDoc)
    return doc, asm


def dispatch_2024():
    """Late-bound adapter for STEP import and part-library operations."""
    import win32com.client
    if len(running_sldworks_pids(strict=True)) > 1:
        raise RuntimeError("Ambiguous SW session")
    sw = win32com.client.Dispatch("SldWorks.Application.32")
    if (not str(sw.RevisionNumber).startswith("32.")
            or int(sw.GetProcessID) not in running_sldworks_pids(strict=True)):
        raise RuntimeError("Invalid SW2024 session")
    return sw


def dispatch_snapshot(sw):
    docs = tuple(sw.GetDocuments or ())
    if len(docs) != sw.GetDocumentCount:
        raise RuntimeError("Incomplete dispatch snapshot")
    return docs


def dispatch_identity(doc):
    import pythoncom
    return doc._oleobj_.QueryInterface(pythoncom.IID_IUnknown)


def dispatch_owned(sw, doc, before):
    if doc is None:
        return False
    key = dispatch_identity(doc)
    if any(dispatch_identity(d) == key for d in before):
        return False
    title = doc.GetTitle
    matches = [d for d in dispatch_snapshot(sw) if d.GetTitle == title]
    return bool(title and len(matches) == 1 and dispatch_identity(matches[0]) == key)


def dispatch_close(sw, doc, before):
    if not dispatch_owned(sw, doc, before):
        raise RuntimeError("Refusing to close unowned SW document")
    sw.CloseDoc(doc.GetTitle)


def same_doc(a, b):
    if not a or not b:
        return False
    if a is b:
        return True
    import comtypes
    return a.QueryInterface(comtypes.IUnknown) == b.QueryInterface(comtypes.IUnknown)


def documents(sw):
    count = sw.GetDocumentCount()
    if not isinstance(count, int) or count < 0:
        raise RuntimeError("Missing SW document count")
    result = []
    doc = sw.IGetFirstDocument2() if count else None
    while doc:
        if len(result) >= count:
            raise RuntimeError("Unstable SW document list")
        result.append(doc)
        doc = doc.IGetNext()
    if count != len(result) or sw.GetDocumentCount() != count:
        raise RuntimeError("Incomplete SW document list")
    return result


def path_key(path):
    return os.path.normcase(os.path.realpath(path)) if path else ""


def require_active(sw, doc):
    title = doc_title(doc)
    if not title or not activate_doc(sw, title) or not same_doc(sw.IActiveDoc2, doc):
        raise RuntimeError("Active document mismatch")


def guard_output(sw, path, owner=None):
    for other in documents(sw):
        if path_key(other.GetPathName()) == path_key(path) and not same_doc(other, owner):
            raise RuntimeError("Output already open in SolidWorks")


def close_owned(sw, doc, path, before):
    """Close by title only after confirming the exact live object and its path."""
    title = doc_title(doc)
    if (not title or not path or path_key(doc.GetPathName()) != path_key(path)
            or any(same_doc(doc, old) for old in before)):
        raise RuntimeError("Refusing to close an unowned document")
    matches = [d for d in documents(sw) if doc_title(d).casefold() == title.casefold()]
    if len(matches) != 1 or not same_doc(matches[0], doc):
        raise RuntimeError("Ambiguous close target")
    sw.CloseDoc(title)
    guard_output(sw, path)


def open_checked(sw, path, kind, log=None):
    path = os.path.abspath(path)
    result = sw.OpenDoc6(path, kind, 1, "", 0, 0)
    if not isinstance(result, (tuple, list)) or len(result) != 3:
        raise RuntimeError("Invalid OpenDoc6 response")
    errors, warnings, doc = result
    if warnings and log:
        log("OpenDoc6 warnings=%s" % warnings)
    if (errors or not doc or doc.GetType() != kind
            or path_key(doc.GetPathName()) != path_key(path)):
        raise RuntimeError("OpenDoc6 identity/error check failed: %s/%s" %
                           (errors, warnings))
    return doc


def preload_part(sw, path: str):
    try:
        open_checked(sw, path, 1)
        return True, ""
    except Exception as exc:
        return False, str(exc)


def activate_doc(sw, title: str) -> bool:
    for call in (lambda: sw.IActivateDoc3(title, False, 0),
                 lambda: sw.ActivateDoc3(title, False, 0, 0)):
        try:
            call()
            break
        except Exception:
            continue
    return doc_title(sw.IActiveDoc2) == title


# ---------------------------------------------------------------------------
# 组件
# ---------------------------------------------------------------------------
def _as_model(asm):
    """IAssemblyDoc → IModelDoc2（同一个 COM 对象，用于走特征树）。"""
    if asm is None:
        return None
    if hasattr(asm, "FirstFeature"):
        return asm
    try:
        return asm.QueryInterface(load_typelib().IModelDoc2)
    except Exception:
        return None


def _prop(obj, name):
    """取属性，兼容 [propget] 被 comtypes 暴露成方法的情况。"""
    try:
        v = getattr(obj, name)
    except Exception:
        return None
    try:
        return v() if callable(v) else v
    except Exception:
        return None


def _walk_features(doc, limit: int = 600):
    """遍历 FeatureManager 树 → [(type_name, feature, specific)]。"""
    out = []
    f = _prop(doc, "FirstFeature")
    n = 0
    while f is not None and n < limit:
        n += 1
        out.append((_prop(f, "GetTypeName2"), f, _prop(f, "GetSpecificFeature2")))
        f = _prop(f, "GetNextFeature")
    return out


def components(asm, doc=None):
    """枚举顶层组件。

    ★ `IGetComponents(True, i)` 在 comtypes 下**完全忽略下标**：连续取 1..8
    全部返回同一个组件（实测依次拿到 '曲柄-1' / '销轴_C-1'），继续取下标还会
    把服务端打崩（0x800706BE）。`GetComponents()` 抛 `KeyError: 9`。
    两者都不可用，所以走特征树：

        每个组件在 FeatureManager 里是一个 "Reference" 特征，
        `IFeature.GetSpecificFeature2()` 直接给出 IComponent2。

    真机验证：8 个组件全部正确识别，且顺序与插入顺序一致。
    兜底路径为「已知名字 → GetComponentByName」，最后才退回坏掉的枚举（按
    `Name2` 去重，至少不会重复计数）。
    """
    model = doc if doc is not None else _as_model(asm)
    out, seen = [], set()
    if model is not None:
        for tname, _feat, specific in _walk_features(model):
            if tname != "Reference" or specific is None:
                continue
            name = _prop(specific, "Name2")
            if not name:
                continue
            name = str(name)
            if name in seen:
                continue
            seen.add(name)
            out.append(specific)
    if out:
        return out

    try:
        n = int(asm.GetComponentCount(True))
    except Exception:
        n = 0
    for i in range(1, n + 1):
        try:
            c = asm.IGetComponents(True, i)
        except Exception:
            break
        if c is None:
            continue
        name = str(_prop(c, "Name2") or "")
        if name and name not in seen:
            seen.add(name)
            out.append(c)
    return out


def component_by_name(asm, name: str):
    """按名字取组件（精确枚举的可靠替代）。拿不到返回 None。"""
    try:
        c = asm.GetComponentByName(str(name))
    except Exception:
        return None
    return c


def selected_count(doc) -> int:
    """当前选中数。

    ★ `IModelDoc2` 上**没有** `GetSelectedObjectCount2` / `GetSelectedObjectCount`
    （comtypes 下 AttributeError），必须走 `doc.SelectionManager`。
    """
    for path in (lambda: doc.SelectionManager.GetSelectedObjectCount2(-1),
                 lambda: doc.SelectionManager.GetSelectedObjectCount()):
        try:
            return int(path())
        except Exception:
            continue
    return -1


def comp_base(name: str) -> str:
    s = str(name or "")
    if "-" in s:
        head, _, tail = s.rpartition("-")
        if tail.isdigit():
            return head
    return s


def find_comps(asm, base: str):
    out = []
    for c in components(asm):
        try:
            n = str(c.Name2)
        except Exception:
            continue
        if n == base or n.startswith(base + "-"):
            out.append(c)
    return out


def comp_total(comp):
    try:
        t = comp.GetTotalTransform(False)
    except Exception:
        return None
    if t is None:
        return None
    try:
        return [float(v) for v in t.ArrayData]
    except Exception:
        return None


def comp_pos_mm(comp):
    a = comp_total(comp)
    return translation_mm(a) if a else None


def comp_xform_arr(comp):
    """组件总变换 16 元数组（列主序，与 matrix16/array_to_matrix 同约定）。

    仅比对平移会漏掉「位置对、姿态镜像」的转置 bug（列主序↔行主序错位：
    写进去==读回来，自检全绿但空间里是镜像姿态）。旋转核对需要完整的
    GetTotalTransform，只能从这里取。
    """
    try:
        t = comp.GetTotalTransform()
        if t is None:
            return None
        ad = t.ArrayData
        if not ad or len(ad) < 16:
            return None
        return [float(v) for v in ad[:16]]
    except Exception:
        return None


def rot_angle_deg(R_exp, R_act):
    """两旋转矩阵夹角的角度（度）。用于判断姿态是否镜像/转置/翻面。

    R = R_exp^T · R_act，主对角线和 tr = 1 + 2·cosθ → θ = arccos((tr-1)/2)。
    """
    import math
    R = [[sum(R_exp[k][i] * R_act[k][j] for k in range(3)) for j in range(3)]
         for i in range(3)]
    tr = R[0][0] + R[1][1] + R[2][2]
    c = max(-1.0, min(1.0, (tr - 1.0) / 2.0))
    return math.degrees(math.acos(c))


def add_component(sw, asm, doc, path: str, config: str = "", log=None, label=""):
    """插入组件，带三级回退。返回 (comp, route)。

    A 直接插（零件已在会话里且装配体是活动文档时才成功）；
    B `OpenDoc6` 打开零件 → 切回装配体 → 重试（真机主用路径）；
    C `AddComponent4` 旧签名兜底。

    ★ **路径必须是反斜杠**。`AddComponent5` 收到 `C:/cad/source/x.SLDPRT`
      时静默返回 None，不抛异常、不给错误码；换成 `C:\\cad\\source\\x.SLDPRT`
      立刻成功（2026-10-23 受控实验，同一进程同一文档，唯一变量是分隔符）。
      配方里的路径本来是反斜杠，所以一直没暴露；一旦有人手写正斜杠或路径来自
      POSIX 侧，就会得到"插入三级回退全失败"而看不出原因。
    """
    import time
    path = os.path.normpath(str(path))      # on Windows: / → \
    cfg = config or ""

    def _try():
        try:
            return asm.AddComponent5(path, 0, "", False, cfg, 0.0, 0.0, 0.0)
        except Exception:
            return None

    require_active(sw, doc)
    comp = _try()
    if comp is not None:
        return comp, "direct"

    ok, why = preload_part(sw, path)
    if log:
        log("COMPONENT_PRELOAD: %s ok=%s %s" % (label or path, ok, why))
    require_active(sw, doc)

    if not ok:
        return None, "failed"
    for i in range(5):
        require_active(sw, doc)
        comp = _try()
        if comp is not None:
            return comp, "preload"
        time.sleep(0.7)
    require_active(sw, doc)

    try:
        comp = asm.AddComponent4(path, cfg, 0.0, 0.0, 0.0)
    except Exception:
        comp = None
    if comp is not None:
        return comp, "AddComponent4"
    return None, "failed"


def make_transform(sw, arr16):
    """16 元数组 → IMathTransform（走 sw_math 的手工 Invoke）。"""
    import sw_math
    return sw_math.create_transform(sw, arr16)


def set_placement(sw, comp, arr16, asm=None, frame_tol_mm: float = 0.5,
                  rot_tol_deg: float = 1.0, log=None):
    """摆位并用 GetTotalTransform 独立核对，返回 (ok, detail)。

    核对分两层：
      * 平移：读回与期望原点偏差（防「整体被搬到别处」）；
      * 旋转：读回旋转矩阵与期望夹角（防「位置对、姿态镜像」的转置 bug）。
    仅比对平移会漏掉第二种——这正是 api_quirks §24 反复钉死的列主序↔行主序
    错位：写进去==读回来，自检全绿，但零件在空间里是镜像姿态。旋转失配时
    通过 `log` 回调发 `XFORM_MISMATCH`，让 assemble_report 的位置门禁判失败。
    """
    xf = make_transform(sw, arr16)
    if xf is None:
        return False, "CreateTransform 返回 None"

    if asm is not None:
        try:
            # ★ IsFixed 是 propget（comtypes 下是属性，不是方法）。
            #   旧代码写 comp.IsFixed() 会抛 'bool' object is not callable，
            #   被 except 吞掉 → 基座永远不能先 Unfix → SetTransform 对它无效
            #   → 基座始终停在恒等变换（真机 2026-11-03 实测：a[0:9] 恒为
            #   单位阵，无论 origin/rotation 写什么）。必须走 _prop。
            if _prop(comp, "IsFixed"):
                comp.Select4(False, None, False)
                asm.UnfixComponent()
        except Exception:
            pass

    route = ""
    last = ""
    for name, fn in (("SetTransformAndSolve2",
                      lambda: comp.SetTransformAndSolve2(xf)),
                     ("Transform2", lambda: setattr(comp, "Transform2", xf))):
        try:
            fn()
            route = name
            break
        except Exception as exc:
            last = "%s: %s" % (name, exc)
    if not route:
        return False, "两条设置路线都失败（%s）" % last

    got = comp_pos_mm(comp)
    if got is None or not _finite(got):
        return False, "设置了位姿但读回值不可用（route=%s, got=%s）" % (route, got)
    want = translation_mm(arr16)
    d = dist3(got, want)
    if d > frame_tol_mm:
        return False, ("位姿未落位（route=%s）：读回 %s mm，期望 %s mm，差 %.2fmm"
                       % (route, [round(v, 2) for v in got],
                          [round(v, 2) for v in want], d))

    # 旋转核对：仅比对平移会漏掉「位置对、姿态镜像」的转置 bug
    # （列主序↔行主序错位，写进去==读出来，自检全绿但空间里是镜像姿态）。
    R_exp, _ = array_to_matrix(arr16)
    arr_got = comp_xform_arr(comp)
    if arr_got is not None:
        R_got, _ = array_to_matrix(arr_got)
        ang = rot_angle_deg(R_exp, R_got)
        if ang > rot_tol_deg:
            msg = ("位姿旋转不符（route=%s）：读回旋转偏差 %.2f°>%.2f°；"
                   "根因通常是变换数组列/行主序错位（写或读成了转置）"
                   % (route, ang, rot_tol_deg))
            if log is not None:
                try:
                    log("XFORM_MISMATCH name=%s %s"
                        % (getattr(comp, "Name2", ""), msg))
                except Exception:
                    pass
            return False, msg
    return True, "route=%s 偏差 %.3fmm" % (route, d)


def set_fixed_comp(asm, doc, comp, want_fixed: bool):
    """按句柄设置/解除固定。句柄来自插入返回值，不靠枚举。

    `IsFixed` 同样是 propget：()` 会抛 TypeError 并被吞成 None，
    于是 cur != want_fixed 恒为真、每次都在反复 Fix/Unfix（副作用是
    选中的组件被改来改去）。一律走 _prop。
    """
    if comp is None:
        return False, None
    c = comp
    cur = _prop(c, "IsFixed")
    if cur is None:
        cur = None
    else:
        cur = bool(cur)
    if cur != want_fixed:
        try:
            doc.ClearSelection2(True)
            c.Select4(False, None, False)
            if want_fixed:
                asm.FixComponent()
            else:
                asm.UnfixComponent()
            doc.ClearSelection2(True)
        except Exception:
            pass
    v = _prop(c, "IsFixed")
    return True, (bool(v) if v is not None else None)


# ---------------------------------------------------------------------------
# 几何寻址
# ---------------------------------------------------------------------------
def _dyn(x):
    from comtypes.client.dynamic import Dispatch
    return Dispatch(x)


def _first(v):
    """comtypes 把多 out 参数折成 list/tuple，单个 out 参数则直返。统一取首个实体。"""
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        return v[0] if v else None
    return v


def _bodies(part):
    """枚举实体。**只有 EnumBodies3 这条路在 comtypes 下可用。**

    `GetBodies2(0, False)` 抛 `KeyError: 9`（与 `GetComponents` 同源的 SAFEARRAY
    返回转换缺陷）；`GetBodies2(0)` 报缺 `BVisibleOnly`（签名是两个入参）。
    而 `IEnumBodies2.Next(1)` 返回的是 **list `[<IBody2>, <fetched>]`**——
    旧代码按 tuple 判断，把整个 list 当 body 返回，于是"枚举出 64 个体"全是假的，
    `_faces` 在 list 上取属性失败 → 一个面都没有 → 配合全部 `best=None`。
    """
    out = []
    try:
        enum = part.EnumBodies3(0, False)  # 0 = swAllBodies
    except Exception:
        enum = None
    if enum is not None:
        for _ in range(256):
            try:
                got = enum.Next(1)
            except Exception:
                break
            body = _first(got)
            if body is None:
                break
            if isinstance(got, (list, tuple)) and len(got) > 1:
                try:
                    if int(got[1]) <= 0:
                        break
                except Exception:
                    pass
            if not hasattr(body, "IGetFirstFace"):
                break
            out.append(body)
    if out:
        return out

    # 兜底：别的客户端（pywin32）下 GetBodies2 可能是好的
    for args in ((0, False), (1, False)):
        try:
            v = part.GetBodies2(*args)
        except Exception:
            continue
        if v:
            return [_first(x) for x in v] if isinstance(v, (list, tuple)) else [v]
    return []


def _faces(body, limit: int = 400):
    """遍历 body 的所有面。`IGetFirstFace` / `IGetNextFace` 是原生接口，优先。"""
    try:
        f = body.IGetFirstFace()
    except Exception:
        try:
            f = body.GetFirstFace()
        except Exception:
            return
    n = 0
    while f is not None and n < limit:
        n += 1
        yield f
        try:
            f = f.IGetNextFace()
        except Exception:
            try:
                f = f.GetNextFace()
            except Exception:
                return


def _surface(face):
    try:
        return face.IGetSurface()
    except Exception:
        try:
            return face.GetSurface()
        except Exception:
            return None


def _as_bool(v):
    """`ISurface.IsCylinder` 在 comtypes 下是**方法**，不是属性。

    旧代码写 `bool(sf.IsCylinder)` → 绑定方法恒为真 → 每个面都被当成圆柱面，
    再对平面调 `CylinderParams` 拿到 denormal 垃圾（3.1e-317）。必须调用。
    """
    try:
        return bool(v() if callable(v) else v)
    except Exception:
        return False


def is_cylinder(surface) -> bool:
    try:
        return _as_bool(surface.IsCylinder)
    except Exception:
        return False


def is_plane(surface) -> bool:
    try:
        return _as_bool(surface.IsPlane)
    except Exception:
        return False


def _face_box(face):
    """面包围盒（米）。必须走 `GetBox()`。

    `IGetBox()` 的签名带 `[in] IBody2*`，实际只返回 1 个 float；`GetBox()` 才给
    完整的 6 元 (xmin,ymin,zmin,xmax,ymax,zmax)。
    """
    for name in ("GetBox", "IGetBox"):
        try:
            b = getattr(face, name)()
        except Exception:
            continue
        try:
            vals = [float(v) for v in b]
        except Exception:
            continue
        if len(vals) >= 6:
            return vals[:6]
    return None


def cyl_radius_mm(surface):
    """圆柱面半径（毫米）。CylinderParams 的 7 元是 (圆心xyz, 轴向xyz, 半径)。

    下限 0.01mm 是硬要求：对非圆柱面调 CylinderParams 会返回 denormal 垃圾
    （实测 `5.4e-315`），它 finite 且为正，只判 `<= 0` 拦不住。
    """
    try:
        p = surface.CylinderParams
        vals = [float(v) for v in p]
    except Exception:
        return None
    if len(vals) < 7:
        return None
    r = abs(vals[6]) * 1000.0
    if not math.isfinite(r) or r < 0.01 or r > 1e4:
        return None
    return r


def _part_doc(comp):
    """取组件底层的零件文档（用于枚举实体/面）。

    ★ `GetModelDoc2` 在 comtypes 动态分派下是 **propget（属性）**，
      加括号会抛 `'_Dispatch' object is not callable`。真机实测（2026-11-03）：
      基座（固定件）因此拿到 None → 枚举 0 个实体 → 所有涉及基座的配合
      `best=None` 静默失败，而其他 3 条正常，看起来像"基座几何有问题"。
      必须按属性读，方法形态只作兜底。
    同一类陷阱见 api_quirks §14（`IComponent2.IsFixed`）。
    """
    p = getattr(comp, "GetModelDoc2", None)
    if callable(p):
        try:
            p = p()
        except Exception:
            p = None
    if p is None:
        try:
            p = comp.GetModelDoc2
        except Exception:
            p = None
    if p is None:
        return None
    try:
        return p.QueryInterface(load_typelib().IPartDoc)
    except Exception:
        return p

    if p is None:
        return None
    try:
        return p.QueryInterface(load_typelib().IPartDoc)
    except Exception:
        return p


AXES = ("X", "Y", "Z")


def _axis_to_world(a, part_idx: int) -> str:
    """零件坐标基向量 → 世界坐标主方向 'X'/'Y'/'Z'。

    `ArrayData` 是**列主序**（a[0..2] = 第一列 R11,R21,R31），按行主序读就是
    转置 = 逆旋转，姿态会镜像。这里按列主序取 R 再乘零件基向量。
    """
    e = [0.0, 0.0, 0.0]
    e[part_idx] = 1.0
    R = ((a[0], a[3], a[6]), (a[1], a[4], a[7]), (a[2], a[5], a[8]))
    w = [abs(sum(R[i][j] * e[j] for j in range(3))) for i in range(3)]
    return AXES[w.index(max(w))]


def cyl_axis(surface):
    """圆柱轴线主方向（**零件**坐标）→ 'X'/'Y'/'Z'，拿不到返回 None。

    CylinderParams 7 元 = (圆心xyz, 轴向xyz, 半径)：轴向单位向量绝对值最大的
    分量即主方向。旧代码只取半径、不看轴向，于是 `CYL:r@x,y,z` 隐含"竖直孔"，
    立式机箱的水平轴特征（PCIe 槽位、后置风扇、水平铜柱）全部无法寻址。
    """
    try:
        vals = [float(v) for v in surface.CylinderParams]
    except Exception:
        return None
    if len(vals) < 7:
        return None
    ax = [abs(vals[3]), abs(vals[4]), abs(vals[5])]
    if not all(math.isfinite(v) for v in ax):
        return None
    if max(ax) <= 1e-12:
        return None
    return AXES[ax.index(max(ax))]


def _plane_normal_idx(box6) -> int:
    """平面面法向（**零件**坐标）：包围盒最薄的那个方向。

    不读 `PlaneParams` —— 它的分量顺序（root point 在前还是 normal 在前）在
    不同客户端下不一致；包围盒退化方向对任意平面面都成立且无歧义。
    """
    d = (box6[3] - box6[0], box6[4] - box6[1], box6[5] - box6[2])
    return d.index(min(d))


def cylinders(comp, hole_r_mm: float, r_tol_mm: float = 0.6, face_limit: int = 400,
              axis: str | None = None):
    """半径匹配的圆柱面 → [(face, r_mm, world_pt_mm)]。

    定位点用**面包围盒中心**：CylinderParams 的 origin 与轴线起点对不上
    （偏差 ~1m 量级），真机因此 8 条 concentric 全部落空（api_quirks §13）。

    `axis` 传 'X'/'Y'/'Z' 时只保留**世界坐标**下该轴向的圆柱面。
    """
    out = []
    a = comp_total(comp)
    if not a:
        return out
    part = _part_doc(comp)
    if part is None:
        return out
    want = (axis or "").upper() or None
    for body in _bodies(part):
        for f in _faces(body, face_limit):
            sf = _surface(f)
            if sf is None or not is_cylinder(sf):
                continue
            r_mm = cyl_radius_mm(sf)
            if r_mm is None or abs(r_mm - hole_r_mm) > r_tol_mm:
                continue
            pa = cyl_axis(sf)
            if want is not None:
                if pa is None or _axis_to_world(a, AXES.index(pa)) != want:
                    continue
            b = _face_box(f)
            if not b:
                continue
            centre = ((b[0] + b[3]) / 2.0, (b[1] + b[4]) / 2.0, (b[2] + b[5]) / 2.0)
            out.append((f, r_mm, to_world_mm(a, centre)))
    return out


def planes(comp, face_limit: int = 400, axis: str | None = None):
    """平面面 → [(face, world_centre_mm, world_axis)]。

    `axis` 传 'X'/'Y'/'Z' 时只保留**世界坐标**下法向为该轴的平面
    （侧板/前后板这类竖直面此前根本选不中，只能选水平面）。
    """
    out = []
    a = comp_total(comp)
    if not a:
        return out
    part = _part_doc(comp)
    if part is None:
        return out
    want = (axis or "").upper() or None
    for body in _bodies(part):
        for f in _faces(body, face_limit):
            sf = _surface(f)
            if sf is None or not is_plane(sf):
                continue
            b = _face_box(f)
            if not b:
                continue
            wa = _axis_to_world(a, _plane_normal_idx(b))
            if want is not None and wa != want:
                continue
            centre = ((b[0] + b[3]) / 2.0, (b[1] + b[4]) / 2.0, (b[2] + b[5]) / 2.0)
            out.append((f, to_world_mm(a, centre), wa))
    return out


def select_entity(asm, comp, face) -> bool:
    ent = None
    for call in (lambda: comp.IGetCorrespondingEntity(face),
                 lambda: comp.GetCorrespondingEntity(face)):
        try:
            ent = call()
        except Exception:
            continue
        if ent is not None:
            break
    if ent is None:
        ent = face
    for args in ((True, None, False), (True, None), (True,)):
        try:
            ent.Select4(*args)
            return True
        except Exception:
            continue
    return False


def pick_cyl_near_comp(asm, comp, hole_r_mm: float, world_mm,
                       tol_mm: float = 12.0, r_tol_mm: float = 0.6,
                       axis: str | None = None):
    """按半径 + 世界坐标就近选圆柱面，只查给定的组件句柄。

    组件句柄一律由调用方保存（插入时就有），**不要靠枚举反查**：
    `IGetComponents` 在真机上对每个下标都返回同一个末项，枚举出来的名单是错的。

    `axis` 传 'X'/'Y'/'Z' 时只在**该轴向**的圆柱面里选（默认 None = 不限轴，
    兼容旧合同里隐含竖直孔的 `CYL:r@x,y,z`）。
    """
    best = (None, None, 1e30)
    allc = []
    for face, r, w in cylinders(comp, hole_r_mm, r_tol_mm, axis=axis):
        d = dist3(w, world_mm)
        allc.append((round(d, 3), round(r, 3), [round(v, 3) for v in w]))
        if d < best[2]:
            best = (comp, face, d)
    if best[1] is None:
        return False, None, allc
    if best[2] > tol_mm:
        return False, best[2], allc
    if not select_entity(asm, comp, best[1]):
        return False, best[2], allc
    return True, best[2], allc


def pick_plane_at_comp(asm, comp, axis: str, value_mm: float, tol_mm: float = 0.5):
    """按**指定轴向**的定位值选平面：`PLANEX:-105` / `PLANEY:430` / `PLANEZ:450`。

    旧 `pick_plane_at_z_comp` 只认 z，立式机箱的竖直板（侧板/前后板）无处寻址。
    """
    idx = AXES.index((axis or "Z").upper())
    best = (None, 1e30)
    for face, w, wa in planes(comp, axis=axis):
        d = abs(w[idx] - value_mm)
        if d < best[1]:
            best = (face, d)
    if best[0] is None or best[1] > tol_mm:
        return False, (best[1] if best[1] < 1e29 else None)
    return select_entity(asm, comp, best[0]), best[1]


def pick_plane_at_z_comp(asm, comp, z_mm: float, tol_mm: float = 0.5):
    """向后兼容：`PLANEZ` 的旧入口。"""
    return pick_plane_at_comp(asm, comp, "Z", z_mm, tol_mm=tol_mm)


def pick_cyl_near(asm, base: str, hole_r_mm: float, world_mm,
                  tol_mm: float = 12.0, r_tol_mm: float = 0.6,
                  axis: str | None = None):
    best = (None, None, 1e30)
    allc = []
    for c in find_comps(asm, base):
        for face, r, w in cylinders(c, hole_r_mm, r_tol_mm, axis=axis):
            d = dist3(w, world_mm)
            allc.append((round(d, 3), round(r, 3), [round(v, 3) for v in w]))
            if d < best[2]:
                best = (c, face, d)
    if best[1] is None:
        return False, None, allc
    if best[2] > tol_mm:
        return False, best[2], allc
    if not select_entity(asm, best[0], best[1]):
        return False, best[2], allc
    return True, best[2], allc


def pick_plane_at_z(asm, base: str, z_mm: float, tol_mm: float = 0.5):
    best = (None, None, 1e30)
    for c in find_comps(asm, base):
        for face, w in planes(c):
            d = abs(w[2] - z_mm)
            if d < best[2]:
                best = (c, face, d)
    if best[1] is None or best[2] > tol_mm:
        return False, (best[2] if best[2] < 1e29 else None)
    return select_entity(asm, best[0], best[1]), best[2]


# ---------------------------------------------------------------------------
# 配合 / 保存
# ---------------------------------------------------------------------------
def add_mate(asm, mate_type: int, align: int = MATE_ALIGN_CLOSEST,
             dist_m: float = 0.0, lock_rotation: bool = False):
    """加配合，返回 (mate, err)。

    comtypes 把 `[out] long ErrorStatus` 提到返回元组第 0 位，所以
    `res = (ErrorStatus, IMate2)`——解包顺序千万别写反。

    ★ `swAddMateError_NoError = 1`，**不是 0**（swconst.tlb 实测）：
        0=ErrorUknown 1=NoError 2=IncorrectMateType 3=IncorrectAlignment
        4=IncorrectSelections 5=OverDefinedAssembly 6=IncorrectGearRatios
    真机加成功的那条配合返回 `err=1`，曾被误读成"选错实体"。
    """
    try:
        res = asm.AddMate5(mate_type, align, False,
                           float(dist_m), 0.0, 0.0,
                           0.0, 0.0,
                           0.0, 0.0, 0.0,
                           False, bool(lock_rotation), 0)
    except Exception as exc:
        return None, "EXC %s" % exc
    if isinstance(res, tuple):
        return (res[1] if len(res) > 1 else None), (res[0] if res else None)
    return res, None


MATE_ERR_NO_ERROR = 1
MATE_ERR_NAMES = {
    0: "ErrorUknown", 1: "NoError", 2: "IncorrectMateType",
    3: "IncorrectAlignment", 4: "IncorrectSelections",
    5: "OverDefinedAssembly", 6: "IncorrectGearRatios",
}


def mate_err_name(err) -> str:
    try:
        return MATE_ERR_NAMES.get(int(err), "err=%s" % err)
    except Exception:
        return "err=%s" % err


def _same_path(a: str, b: str) -> bool:
    try:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
    except Exception:
        return False


def is_dirty(doc) -> bool:
    """文档是否有未保存修改。

    ⚠ **别拿它当保存门禁**：真机实测 `GetSaveFlag` 打开后即为 True，改了组件
    反而可能是 False，与"有没有落地"无关。保存成功与否一律用**文件签名**
    （size + mtime_ns）核对，见 `save_as`。
    """
    v = _prop(doc, "GetSaveFlag")
    if v is None:
        return False
    return bool(v)


def _file_sig(path):
    """文件指纹 (size, mtime_ns)。不存在返回 None。"""
    try:
        st = os.stat(path)
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _park_existing(path):
    """把已存在的目标文件改名挪开，返回 (ok, note)。

    ★ `SaveAs3` / `Save3` **无法覆盖已存在的文件**（真机受控实验）：
        全新路径  → ret=0，文件生成
        已存在路径 → ret=1(Errors)，文件零变化
        同路径 Save3 → Errors=1，一直失败
      所以覆盖前必须先把旧文件挪走。用 `os.replace` 改名而不是 `os.remove`
      删除——受限环境会拦删除（SAFE_DELETE_FAIL_CLOSED），改名不受影响。
    """
    if not os.path.isfile(path):
        return True, "absent"
    bak = path + ".prev"
    try:
        os.replace(path, bak)      # Windows 上 os.replace 覆盖同名目标
        return True, "parked->%s" % os.path.basename(bak)
    except OSError as exc:
        return False, "无法挪开旧文件：%s" % exc


def checked_save(path, routes):
    """Try alternative APIs only when no output was written. Roll back failures."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    import uuid
    backup = path + "." + uuid.uuid4().hex + ".prev" if os.path.isfile(path) else None
    if backup:
        os.replace(path, backup)
    success = False
    try:
        for name, call in routes:
            try:
                ret = call()
            except Exception:
                if os.path.exists(path):
                    return False
                continue
            if name == "Extension.SaveAs":
                valid = (isinstance(ret, (list, tuple)) and len(ret) == 3
                         and ret[0] == 0 and bool(ret[2]))
            else:
                valid = type(ret) is int and ret == 0
            sig = _file_sig(path)
            if sig:
                success = valid and sig[0] > 0
                return success
        return False
    finally:
        if not success:
            if backup:
                os.replace(backup, path)
            elif os.path.isfile(path):
                os.remove(path)
        elif backup and not os.path.exists(path + ".prev"):
            os.replace(backup, path + ".prev")


def save_as(doc, path: str) -> bool:
    # Save3 has no target path and could write back into the source document.
    return checked_save(path, [
        ("SaveAs3", lambda: doc.SaveAs3(path, SAVE_AS_CURRENT_VERSION,
                                        SAVE_AS_OPTIONS_SILENT)),
        ("SaveAs2", lambda: doc.SaveAs2(path, SAVE_AS_CURRENT_VERSION, False, True)),
    ])


def rebuild(doc):
    for call in (lambda: doc.ForceRebuild3(False), lambda: doc.EditRebuild3()):
        try:
            return call()
        except Exception:
            continue
    return None


def resolve_lightweight(doc):
    try:
        return bool(doc.ResolveAllLightWeightComponents(True))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 离线自检
# ---------------------------------------------------------------------------
def registry_sw_path() -> str:
    """从注册表找 SW 安装目录。

    优先级：
      1. Setup 键（标准安装）
      2. SldWorks.Application ProgID -> CLSID -> LocalServer32（非 C 盘/自定义路径
         安装，如装在 F:\\SW 时 Setup 键不存在，只有 CLSID 注册）
    """
    try:
        import winreg
    except Exception:
        return ""

    def _read_default(sub):
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, sub)
        except Exception:
            return ""
        try:
            val, _ = winreg.QueryValueEx(key, "")
            return val or ""
        except Exception:
            return ""
        finally:
            try:
                winreg.CloseKey(key)
            except Exception:
                pass

    for sub in (r"SOFTWARE\SolidWorks\Setup",
                r"SOFTWARE\WOW6432Node\SolidWorks\Setup"):
        for value_name in ("SolidWorks Folder", "SolidWorks Installation Path"):
            try:
                key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, sub)
            except Exception:
                continue
            try:
                val, _ = winreg.QueryValueEx(key, value_name)
            except Exception:
                continue
            finally:
                try:
                    winreg.CloseKey(key)
                except Exception:
                    pass
            if val:
                return val

    clsid = _read_default(r"SOFTWARE\Classes\SldWorks.Application\CLSID")
    if not clsid:
        clsid = _read_default(r"SOFTWARE\Classes\WOW6432Node\SldWorks.Application\CLSID")
    if clsid:
        for clsub in (r"SOFTWARE\Classes\CLSID\%s\LocalServer32" % clsid,
                      r"SOFTWARE\Classes\WOW6432Node\CLSID\%s\LocalServer32" % clsid):
            exe = _read_default(clsub)
            if exe:
                exe = exe.strip().strip('"').split(",")[0]
                folder = os.path.dirname(exe)
                if folder and os.path.isdir(folder):
                    return folder
    return ""


def probe_host() -> tuple:
    """返回 (ok: bool, detail: str) —— 宿主可执行性与 COM 实例状态。

    ★ 不要把 `com=yes` 当成"SW 能用"。旧实现的这个口令只表示
      "import win32com 成功"——它永远为真，于是宏引擎已经死了它还报 OK。
      现在只报告三件可核对的事实：
        exe= 注册表里的 SLDWORKS.exe 是否真的存在
        rot= 是否有**已运行**的 SW 实例挂在 ROT 上（GetActiveObject）
        rev= 真连上去读到的版本号
    ok 的判据是 exe 在 + pywin32 在；rot/rev 只作诊断——
    SW 没启动时 rot=no 属正常，构建时会自动拉起。
    """
    folder = registry_sw_path()
    exe = ""
    if folder:
        cand = os.path.join(folder, "SLDWORKS.exe")
        exe = cand if os.path.isfile(cand) else ""

    try:
        import win32com.client  # noqa: F401
        have_pywin32 = True
    except Exception:
        have_pywin32 = False

    try:
        import comtypes  # noqa: F401
        have_comtypes = True
    except Exception:
        have_comtypes = False

    rot, rev = "no", "n/a"
    if have_pywin32:
        try:
            import win32com.client as _wc
            _sw = _wc.GetActiveObject("SldWorks.Application")
            rot = "yes"
            rev = str(_sw.RevisionNumber)
        except Exception:
            rot = "no"

    ok = bool(exe) and (have_pywin32 or have_comtypes)
    detail = ("exe=%s pywin32=%s comtypes=%s rot=%s rev=%s"
              % (exe or "N/A", "yes" if have_pywin32 else "no",
                 "yes" if have_comtypes else "no", rot, rev))
    return ok, detail


def selftest() -> int:
    fails = []

    def check(label, got, want, tol=0.01):
        ok = (abs(float(got) - float(want)) <= tol)
        print(("  ✓ " if ok else "  ✗ ") + label + "  got=%s want=%s" % (got, want))
        if not ok:
            fails.append(label)

    def check_bool(label, cond, extra=""):
        print(("  ✓ " if cond else "  ✗ ") + label + (("  " + extra) if extra else ""))
        if not cond:
            fails.append(label)

    print("[1] 布局：平移必须在 9..11，旋转块必须列主序")
    a = matrix16((0, 0, 60), (10, 17.321, 8))
    check("a[9]=tx", a[9], 0.010, 1e-9)
    check("a[10]=ty", a[10], 0.017321, 1e-9)
    check("a[11]=tz", a[11], 0.008, 1e-9)
    # 列主序：a[0..2] 是第一列 (R11,R21,R31)
    check("a[0]=R11=cos60", a[0], math.cos(math.radians(60)), 1e-9)
    check("a[1]=R21=sin60", a[1], math.sin(math.radians(60)), 1e-9)
    # 行主序会把它写成 -sin60 —— 这正是镜像 bug 的指纹
    check("a[3]=R12=-sin60", a[3], -math.sin(math.radians(60)), 1e-9)
    check("a[12]=1", a[12], 1.0)
    check("a[7] 未被污染", a[7], 0.0, 1e-12)
    R, t = array_to_matrix(a)
    check("array_to_matrix 还原 R11", R[0][0], math.cos(math.radians(60)), 1e-9)
    check("array_to_matrix 还原 R21", R[1][0], math.sin(math.radians(60)), 1e-9)
    check("round-trip matrix_to_array", matrix_to_array(R, t)[1], a[1], 1e-12)

    print("[2] 世界坐标映射（真机基准：曲柄 Rz+60°, t=(10,17.321,8)）")
    check("A 端孔 X", to_world_mm(a, (-0.020, 0, 0))[0], 0.0, 0.01)
    check("A 端孔 Y", to_world_mm(a, (-0.020, 0, 0))[1], 0.0, 0.01)
    check("A 端孔 Z", to_world_mm(a, (-0.020, 0, 0))[2], 8.0, 0.01)
    bx, by, _ = to_world_mm(a, (0.020, 0, 0))
    check("B 端孔 X", bx, 20.0, 0.01)
    check("B 端孔 Y", by, 34.641, 0.02)

    print("[3] 组件名前缀")
    check("曲柄-1 → 曲柄", 1.0 if comp_base("曲柄-1") == "曲柄" else 0.0, 1.0)
    check("销轴_A-2 → 销轴_A", 1.0 if comp_base("销轴_A-2") == "销轴_A" else 0.0, 1.0)

    print("[4] 脏值过滤（GetTotalTransform 偶发 NaN/1e271）")
    check("正常值通过", 1.0 if _finite((1.0, 2.0, 3.0)) else 0.0, 1.0)
    check("1e271 被拒", 0.0 if _finite((0.0, 0.0, 2.1e271)) else 1.0, 1.0)
    check("NaN 被拒", 0.0 if _finite((0.0, float("nan"), 0.0)) else 1.0, 1.0)

    print("[5] 抑制状态枚举（swconst.tlb 实测：2=FullyResolved，不是轻化）")
    check("COMP_LIGHTWEIGHT", COMP_LIGHTWEIGHT, 1)
    check("COMP_FULLY_RESOLVED", COMP_FULLY_RESOLVED, 2)
    check("COMP_FULLY_LIGHTWEIGHT", COMP_FULLY_LIGHTWEIGHT, 4)

    print("[6] comtypes 返回形态适配（EnumBodies2.Next 给 list / IsCylinder 是方法）")

    class _Body:
        pass

    body = _Body()
    check("_first([body,1]) 取 body", 1.0 if _first([body, 1]) is body else 0.0, 1.0)
    check("_first(None) 取 None", 1.0 if _first(None) is None else 0.0, 1.0)
    check("_first(body) 取 body", 1.0 if _first(body) is body else 0.0, 1.0)

    class _Surf:
        def IsCylinder(self):
            return True

        def IsPlane(self):
            return False

    s = _Surf()
    check("_as_bool 调方法（写属性会恒真）",
          1.0 if _as_bool(s.IsCylinder) else 0.0, 1.0)
    check("_as_bool 拒绝非圆柱面", 0.0 if _as_bool(s.IsPlane) else 1.0, 1.0)
    check("_as_bool 普通布尔照常", 1.0 if _as_bool(True) else 0.0, 1.0)

    print("[7] 半径提取（非圆柱面的 denormal 垃圾必须拦住）")

    class _Cyl:
        CylinderParams = (0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.004)

    class _Junk:
        CylinderParams = (0.0, 0.0, 3.1e-317, 0.0, 0.0, 0.0, 5.4e-315)

    check("正常圆柱 r=4mm", cyl_radius_mm(_Cyl()) or -1.0, 4.0, 1e-6)
    check("denormal 被拒", 1.0 if cyl_radius_mm(_Junk()) is None else 0.0, 1.0)
    check("取不到参数被拒", 1.0 if cyl_radius_mm(object()) is None else 0.0, 1.0)

    print("[8] AddMate5 错误码（swconst.tlb：NoError=1，不是 0）")
    check("MATE_ERR_NO_ERROR", MATE_ERR_NO_ERROR, 1)
    check("mate_err_name(1)=NoError",
          1.0 if mate_err_name(1) == "NoError" else 0.0, 1.0)
    check("mate_err_name(4)=IncorrectSelections",
          1.0 if mate_err_name(4) == "IncorrectSelections" else 0.0, 1.0)

    print("[9] 零件坐标锚定（配合期免疫漂移：to_part_mm 必须是 to_world_mm 的逆）")
    src = (-0.020, 0.005, 0.001)
    back = to_part_mm(a, to_world_mm(a, src))
    for i, axis in enumerate("xyz"):
        check("往返 %s" % axis, back[i], src[i], 1e-12)

    print()
    print("[10] AddComponent5 的路径分隔符必须归一成反斜杠")
    # 真机受控实验：同一进程同一文档，正斜杠 → 返回 None（无异常、无错误码），
    # 反斜杠 → 立刻成功。这条闸保证调用方给什么分隔符都不会踩到静默失败。
    seen = []

    class _FakeAsm:
        def AddComponent5(self, path, *rest):
            seen.append(path)
            return object()

    class _DocStub:
        def __init__(self, title):
            self._t = title

        def GetTitle(self):
            return self._t

    class _FakeSW:
        def __init__(self):
            self.IActiveDoc2 = _DocStub("asm")

        def IActivateDoc3(self, *a):
            return True

        def ActivateDoc3(self, *a):
            return True

    fake_sw = _FakeSW()
    comp, route = add_component(fake_sw, _FakeAsm(), fake_sw.IActiveDoc2,
                                "C:/cad/source/曲柄.SLDPRT")
    check_bool("正斜杠被归一", bool(seen) and "\\" in seen[0] and "/" not in seen[0],
               "path=%r" % (seen[0] if seen else None))
    check_bool("插入成功且走 direct 路线",
               comp is not None and route == "direct", "route=%s" % route)

    print()
    if fails:
        print("SW_NATIVE_SELFTEST_FAILED %d 项" % len(fails))
        return 1
    print("SW_NATIVE_SELFTEST_OK")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if "--typelib-check" in sys.argv:
        try:
            _tlb = find_typelib()
            if not _tlb:
                raise RuntimeError("找不到 sldworks.tlb")
            _mod = load_typelib()
            print("SW_TYPELIB_OK path=%s interface=%s" %
                  (_tlb, "yes" if getattr(_mod, "ISldWorks", None) else "no"))
            sys.exit(0)
        except Exception as _exc:
            print("SW_TYPELIB_FAILED %s: %s" %
                  (type(_exc).__name__, _exc))
            sys.exit(2)
    if "--probe" in sys.argv:
        _ok, _detail = probe_host()
        print("%s %s" % ("SW_HOST_OK" if _ok else "SW_HOST_NOT_FOUND", _detail))
        sys.exit(0 if _ok else 1)
    print(__doc__)
    sys.exit(0)
