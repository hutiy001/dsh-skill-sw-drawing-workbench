# -*- coding: utf-8 -*-
"""SW MathTransform 的正确构造（亲手发 IDispatch::Invoke）。

## 为什么需要自己发 Invoke

`IMathUtility::CreateTransform` 在类型库里声明成 `[in] double* ArrayData`。
comtypes 会老老实实按 `LP_c_double` 封送，而 SOLIDWORKS 收到的是一个
**没有 VT_ARRAY 标记的裸指针**，它按 SAFEARRAY 去读，结果只读到第一个元素，
其余读到未初始化内存：

- `ICreateVector((c_double*3)(0.005, 0, 0))` → 向量 X 对、**Y/Z 是垃圾**
  （真机实测把组件甩到 2.1e+271 mm）；
- `ICreateTransform(c_double*16)` → 读回恒为单位矩阵，`SetTransformAndSolve2`
  返回 True 而组件纹丝不动；
- 传 Python list / VARIANT 都不行：comtypes 直接 `TypeError: expected LP_c_double`。

正确做法是让参数**以 VARIANT（VT_ARRAY | VT_R8）的形式**进去。comtypes 的
动态派发做不到（`CreateTransform` 被解析成属性），所以这里直接调
`IDispatch::Invoke`，自己组 DISPPARAMS —— 完全控制封送格式。

## 用法

    xf = sw_math.create_transform(sw, vals16)      # 16 元数组
    comp.SetTransformAndSolve2(xf)

纯函数部分（矩阵 → 16 元数组）可离线自检：

    python scripts/sw_math.py --selftest
"""

from __future__ import annotations

import ctypes
import math
import sys
from ctypes import POINTER, WINFUNCTYPE, byref, c_double, c_long, c_uint, c_ulong, c_ushort, c_void_p, c_wchar_p

# ---------------------------------------------------------------------------
# COM 基础结构
# ---------------------------------------------------------------------------
DISPATCH_METHOD = 1
DISPATCH_PROPERTYGET = 2
VT_R8 = 5
VT_DISPATCH = 9
VT_ARRAY = 0x2000


class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8)]


class VARIANTARG(ctypes.Structure):
    """24 字节（x64）：8 字节头 + 16 字节联合体。"""
    _fields_ = [("vt", c_ushort),
                ("r1", c_ushort),
                ("r2", c_ushort),
                ("r3", c_ushort),
                ("data", ctypes.c_ubyte * 16)]


class SAFEARRAYBOUND(ctypes.Structure):
    """SAFEARRAYBOUND：cElements 在前、lLbound 在后，顺序写反会导致空数组。"""
    _fields_ = [("cElements", ctypes.c_ulong),
                ("lLbound", ctypes.c_long)]


_OLEAUT = None


def _oleaut():
    """统一设置 oleaut32 的函数签名（不设 argtypes 会把指针截断成 int）。"""
    global _OLEAUT
    if _OLEAUT is not None:
        return _OLEAUT
    d = ctypes.WinDLL("oleaut32")
    d.SafeArrayCreate.restype = ctypes.c_void_p
    d.SafeArrayCreate.argtypes = [ctypes.c_ushort, ctypes.c_uint,
                                  POINTER(SAFEARRAYBOUND)]
    d.SafeArrayAccessData.restype = ctypes.HRESULT
    d.SafeArrayAccessData.argtypes = [ctypes.c_void_p, POINTER(ctypes.c_void_p)]
    d.SafeArrayUnaccessData.restype = ctypes.HRESULT
    d.SafeArrayUnaccessData.argtypes = [ctypes.c_void_p]
    d.SafeArrayDestroy.restype = ctypes.HRESULT
    d.SafeArrayDestroy.argtypes = [ctypes.c_void_p]
    _OLEAUT = d
    return d


class DISPPARAMS(ctypes.Structure):
    _fields_ = [("rgvarg", POINTER(VARIANTARG)),
                ("rgdispidNamedArgs", POINTER(c_long)),
                ("cArgs", c_uint),
                ("cNamedArgs", c_uint)]


def _vtbl(ptr):
    """取 IUnknown 指针的 vtable 数组。"""
    p = ctypes.cast(ptr, POINTER(POINTER(c_void_p)))
    return p[0]


def _iid_null():
    return GUID()


def _dispid(ptr, name: str) -> int:
    vt = _vtbl(ptr)
    # GetIDsOfNames(This, riid, rgszNames, cNames, lcid, rgDispId)
    # 注意 riid 必须显式传（IID_NULL），漏了会得到 DISP_E_UNKNOWNINTERFACE(0x80020001)。
    fn = WINFUNCTYPE(ctypes.HRESULT, c_void_p, POINTER(GUID), POINTER(c_wchar_p),
                     c_uint, c_ulong, POINTER(c_long))(vt[5])
    memid = c_long(0)
    names = (c_wchar_p * 1)(name)
    iid = _iid_null()
    hr = fn(ptr, byref(iid), names, 1, 0, byref(memid))
    if hr != 0:
        raise OSError("GetIDsOfNames(%r) 失败 hr=0x%08x" % (name, hr & 0xFFFFFFFF))
    if memid.value < 0:
        raise LookupError("方法不存在：%s" % name)
    return memid.value


def _invoke(ptr, memid: int, args, flags: int = DISPATCH_METHOD):
    """调 IDispatch::Invoke。args 是 VARIANTARG 列表（按 COM 逆序自动处理）。"""
    vt = _vtbl(ptr)
    # IDispatch::Invoke(This, dispIdMember, riid, lcid, wFlags,
    #                   pDispParams, pVarResult, pExcepInfo, puArgErr)
    # ★ lcid 不能漏：漏掉会让后面所有参数错位一格，直接段错误（本轮踩过）。
    fn = WINFUNCTYPE(ctypes.HRESULT, c_void_p, c_long, POINTER(GUID), c_ulong,
                     c_ushort, POINTER(DISPPARAMS), POINTER(VARIANTARG),
                     c_void_p, POINTER(c_uint))(vt[6])
    n = len(args)
    arr = (VARIANTARG * max(n, 1))()
    for i, a in enumerate(args):
        arr[i] = a
    dp = DISPPARAMS()
    # COM 要求参数**逆序**存放
    if n:
        buf = (VARIANTARG * n)()
        for i in range(n):
            buf[i] = args[n - 1 - i]
        dp.rgvarg = ctypes.cast(buf, POINTER(VARIANTARG))
    else:
        dp.rgvarg = ctypes.cast(arr, POINTER(VARIANTARG))
    dp.cArgs = n
    dp.cNamedArgs = 0
    res = VARIANTARG()
    puArgErr = c_uint(0)
    iid = _iid_null()
    hr = fn(ptr, memid, byref(iid), 0, flags, byref(dp), byref(res), None,
            byref(puArgErr))
    if hr != 0:
        raise OSError("Invoke 失败 hr=0x%08x argErr=%d" % (hr & 0xFFFFFFFF, puArgErr.value))
    return res


def _variant_safearray_double(values):
    """构造 VT_ARRAY|VT_R8 的 VARIANTARG（问题就在这里：必须是 R8 数组）。"""
    import comtypes.automation as A
    from comtypes.automation import _midlSAFEARRAY

    n = len(values)
    oleaut = _oleaut()
    bounds = SAFEARRAYBOUND(cElements=n, lLbound=0)
    psa = oleaut.SafeArrayCreate(VT_R8, 1, byref(bounds))
    if not psa:
        raise MemoryError("SafeArrayCreate 失败")

    pdata = ctypes.c_void_p()
    hr = oleaut.SafeArrayAccessData(ctypes.c_void_p(psa), byref(pdata))
    if hr != 0:
        raise MemoryError("SafeArrayAccessData 失败 hr=0x%08x" % (hr & 0xFFFFFFFF))
    ctypes.memmove(pdata, (c_double * n)(*[float(v) for v in values]), 8 * n)
    oleaut.SafeArrayUnaccessData(ctypes.c_void_p(psa))

    v = VARIANTARG()
    v.vt = VT_ARRAY | VT_R8
    ctypes.memmove(ctypes.byref(v, 8), ctypes.byref(ctypes.c_void_p(psa)), 8)
    return v


def _as_pointer(res: VARIANTARG, iface_pointer_type):
    """把 Invoke 返回的 VARIANT 转成接口指针。"""
    if res.vt != VT_DISPATCH:
        raise TypeError("返回类型不是 VT_DISPATCH，vt=%d" % res.vt)
    raw = ctypes.c_void_p()
    ctypes.memmove(ctypes.byref(raw), ctypes.byref(res, 8), 8)
    if not raw.value:
        raise TypeError("返回了空指针")
    return ctypes.cast(raw, iface_pointer_type)


# ---------------------------------------------------------------------------
# 纯函数：矩阵 → 16 元数组（可离线自检）
# ---------------------------------------------------------------------------
def rot_zyx_row(rx_deg, ry_deg, rz_deg):
    d2r = math.pi / 180.0
    cx, sx = math.cos(rx_deg * d2r), math.sin(rx_deg * d2r)
    cy, sy = math.cos(ry_deg * d2r), math.sin(ry_deg * d2r)
    cz, sz = math.cos(rz_deg * d2r), math.sin(rz_deg * d2r)
    return [
        [cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx],
        [sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx],
        [-sy, cy * sx, cy * cx],
    ]


def array16(rot_deg, t_mm):
    """(rx,ry,rz) 度 + (x,y,z) 毫米 → 16 元数组（0..8 旋转行主序 / 9..11 平移米）。"""
    rx, ry, rz = (list(rot_deg) + [0.0, 0.0, 0.0])[:3]
    a = [0.0] * 16
    r = rot_zyx_row(rx, ry, rz)
    for i in range(3):
        for j in range(3):
            a[i * 3 + j] = r[i][j]
    a[9] = float(t_mm[0]) / 1000.0
    a[10] = float(t_mm[1]) / 1000.0
    a[11] = float(t_mm[2]) / 1000.0
    a[12] = 1.0
    return a


# ---------------------------------------------------------------------------
# 真机接口
# ---------------------------------------------------------------------------
def create_transform(sw, vals16):
    """用正确的 VARIANT 封送调 CreateTransform，返回 IMathTransform。"""
    mu = sw.IGetMathUtility()
    disp = mu.QueryInterface(__import__("comtypes.automation",
                                         fromlist=["IDispatch"]).IDispatch)
    ptr = ctypes.cast(disp, c_void_p)
    v = _variant_safearray_double(vals16)
    memid = _dispid(ptr, "CreateTransform")
    res = _invoke(ptr, memid, [v])
    mod = None
    try:
        # 复用 sw_native 已按真实安装路径加载的类型库模块（本机在 D 盘），
        # 否则取不到 IMathTransform 时退化成 c_void_p，SetTransformAndSolve2 /
        # Transform2 会因接口指针类型不匹配而两条路线全失败。
        import sw_native
        mod = sw_native.load_typelib()
    except Exception:
        try:
            import comtypes.client
            mod = comtypes.client.GetModule(r"D:\Program Files\SOLIDWORKS\sldworks.tlb")
        except Exception:
            mod = None
    iface = mod.IMathTransform if mod is not None else c_void_p
    return _as_pointer(res, POINTER(iface))


def selftest() -> int:
    fails = []
    skipped = False

    def check(label, got, want, tol=1e-9):
        ok = abs(float(got) - float(want)) <= tol
        print(("  ✓ " if ok else "  ✗ ") + "%s  got=%s want=%s" % (label, got, want))
        if not ok:
            fails.append(label)

    print("[1] 16 元布局")
    a = array16((0, 0, 60), (10, 17.321, 8))
    check("a[9]=tx(m)", a[9], 0.010)
    check("a[10]=ty(m)", a[10], 0.017321, 1e-9)
    check("a[11]=tz(m)", a[11], 0.008)
    check("a[0]=cos60", a[0], 0.5)
    check("a[1]=-sin60", a[1], -math.sin(math.radians(60)))
    check("a[12]=1", a[12], 1.0)
    check("a[3] 未被平移污染", a[3], math.sin(math.radians(60)))

    print("[2] 与 VBA SetCompTransform 逐项一致（R=Rz·Ry·Rx）")
    r = rot_zyx_row(10, 20, 30)
    d2r = math.pi / 180.0
    cx, sx = math.cos(10 * d2r), math.sin(10 * d2r)
    cy, sy = math.cos(20 * d2r), math.sin(20 * d2r)
    cz, sz = math.cos(30 * d2r), math.sin(30 * d2r)
    check("r00", r[0][0], cz * cy)
    check("r01", r[0][1], cz * sy * sx - sz * cx)
    check("r02", r[0][2], cz * sy * cx + sz * sx)
    check("r10", r[1][0], sz * cy)
    check("r20", r[2][0], -sy)

    print("[3] SAFEARRAY(VT_R8) 封装")
    try:
        v = _variant_safearray_double([1.0, 2.0, 3.0])
        check("vt = VT_ARRAY|VT_R8", v.vt, VT_ARRAY | VT_R8)
        raw = ctypes.c_void_p()
        ctypes.memmove(ctypes.byref(raw), ctypes.byref(v, 8), 8)
        check("SAFEARRAY 指针非空", 1.0 if raw.value else 0.0, 1.0)
        # 回读校验：直接访问 SAFEARRAY 数据
        oleaut = _oleaut()
        pdata = ctypes.c_void_p()
        hr = oleaut.SafeArrayAccessData(ctypes.c_void_p(raw.value), ctypes.byref(pdata))
        check("AccessData hr", hr, 0)
        got = (c_double * 3).from_address(pdata.value)
        check("元素 0", got[0], 1.0)
        check("元素 2", got[2], 3.0)
        oleaut.SafeArrayUnaccessData(ctypes.c_void_p(raw.value))
        oleaut.SafeArrayDestroy(ctypes.c_void_p(raw.value))
    except Exception as exc:
        # 缺 comtypes 是**本机依赖缺口**，不是产品缺陷。原先这里一律计入失败，
        # 于是「换台机器没装 comtypes」就会被读成「SAFEARRAY 封送坏了」——
        # 一个假红把真问题埋在噪声里。只有在 comtypes 装好、封送仍然失败时，
        # 才是真失败。
        if isinstance(exc, ImportError) and "comtypes" in str(exc).lower():
            print("  [SKIP] 未安装 comtypes，跳过 SAFEARRAY 封送用例（不计入通过数）")
            skipped = True
        else:
            print("  ✗ SAFEARRAY 封装异常：%s" % exc)
            fails.append("safearray")

    print()
    if fails:
        print("SW_MATH_SELFTEST_FAILED %d 项" % len(fails))
        return 1
    if skipped:
        print("SW_MATH_SELFTEST_SKIP（缺 comtypes，纯函数部分已验证）")
        return 0
    print("SW_MATH_SELFTEST_OK")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    print(__doc__)
    sys.exit(0)
