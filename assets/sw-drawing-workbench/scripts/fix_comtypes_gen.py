# -*- coding: utf-8 -*-
"""修复 comtypes 在中文 Windows 上生成类型库的编码缺陷。

病根：comtypes 的 GetModule 生成 .py 时，文件头写 `# -*- coding: mbcs -*-`，
但 SolidWorks 类型库里的类型/成员名含 mbcs(GBK) 无法编码的字符，
于是生成出来的 8 MB 文件自身 import 就炸：
  SyntaxError: 'mbcs' codec can't decode bytes ... 

这不是缓存脏了，重新生成还是同样坏——必须生成后立刻改写文件头。
本脚本做三件事：
  1) 定位 comtypes gen 目录
  2) 把编码声明行从 mbcs 改成 utf-8（文件本体是 mbcs 字节，需先按 mbcs 解码再以 utf-8 重写）
  3) 编译校验，失败则报告
"""
import os
import sys
import glob


def gen_dir():
    import comtypes
    return os.path.join(os.path.dirname(comtypes.__file__), "gen")


def fix_one(path):
    """把单文件的编码声明改成 utf-8，并转码内容。返回 (ok, msg)。"""
    with open(path, "rb") as f:
        raw = f.read()

    # 已经是 utf-8 且能编译，直接过
    try:
        raw.decode("utf-8")
        head = raw[:120].decode("utf-8", "replace")
        if "coding: utf-8" in head or "coding: utf8" in head:
            return True, "already utf-8"
    except UnicodeDecodeError:
        pass

    # 按 mbcs 解码；失败的字节用替换符（类型库名里的怪字符不影响接口可用性）
    try:
        text = raw.decode("mbcs", "replace")
    except Exception as e:
        return False, "mbcs decode failed: %s" % e

    text = text.replace("coding: mbcs", "coding: utf-8", 1)

    with open(path, "wb") as f:
        f.write(text.encode("utf-8"))
    return True, "rewritten as utf-8"


def compile_check(path):
    import py_compile
    try:
        py_compile.compile(path, doraise=True)
        return True, "compile OK"
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, str(e)[:300])


def main():
    d = gen_dir()
    print("gen dir:", d)
    targets = glob.glob(os.path.join(d, "_83A33D31*.py"))
    if not targets:
        print("没有找到 SolidWorks 类型库模块（首次导入时会自动生成）")
        return 0

    ok_all = True
    for p in targets:
        print("\n->", os.path.basename(p), os.path.getsize(p), "bytes")
        ok, msg = fix_one(p)
        print("   fix:", ok, msg)
        if not ok:
            ok_all = False
            continue
        ok2, msg2 = compile_check(p)
        print("   check:", ok2, msg2)
        ok_all = ok_all and ok2
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
