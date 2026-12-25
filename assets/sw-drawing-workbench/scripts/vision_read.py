#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""vision_read.py — 本地 mmproj 视觉读图（v1.16.0，2026-11-04）

## 为什么有这个脚本

学 `E:\专利\配件\SOLIDWORKS三维配件` 时，我只查了 `modlens doctor`，
看到「no vision provider」就下结论「198 张图片看不了」。
**用户提醒：本地模型本来就配了视觉模块。**

查配置发现（**2026-12-01 更新：模型名不再硬编码**——请求时向
  `/v1/models` 现查实际加载的模型，实际加载哪个用哪个；以
  `llama-local-autopilot` 技能的 config.json 为本地模型唯一真源）。

这是「本机优先」原则的典型遗漏——不该绕过本机能力去装云端。
详见 references/local_vision.md。

用法:
    python vision_read.py <image> [--model llama] [--prompt "..."]
                          [--max-tokens N] [--selftest]

退出码:
    0  成功
    2  输入错误（图不存在/参数错）
    160 视觉调用失败
    161 视觉能力不可用（模型没加载 / 没有 mmproj）
"""
import base64
import json
import os
import sys
import urllib.request

EXIT_OK = 0
EXIT_INPUT = 2
EXIT_CALL_FAILED = 160
EXIT_UNAVAILABLE = 161

PORTS = {"llama": 8080}


def _loaded_model_id(port: int, timeout: int = 5) -> str:
    """向 /v1/models 现查本端口实际加载的模型 id（不硬编码任何模型名）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open("http://127.0.0.1:%d/v1/models" % port,
                         timeout=timeout) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
        ids = [m.get("id") for m in body.get("data", []) if m.get("id")]
        return ids[0] if ids else ""
    except Exception:
        return ""

DEFAULT_PROMPT = (
    "这是工程图纸或三维模型渲染图。请详细描述你看到的内容："
    "零件形状、结构特征、尺寸标注（如有）、装配关系、比例关系。"
    "只描述你能确认的事实，不确定的说明不确定。"
)


def _b64(path: str) -> str:
    with open(path, "rb") as fh:
        return base64.b64encode(fh.read()).decode("ascii")


def _probe(port: int, timeout: int = 5) -> bool:
    """本地服务是否加载了模型。必须绕代理。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open("http://127.0.0.1:%d/v1/models" % port,
                         timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
        return '"error"' not in body and ('"models"' in body or '"id"' in body)
    except Exception:
        return False


def read_image(path: str, model: str = "llama", prompt: str = DEFAULT_PROMPT,
               max_tokens: int = 900, timeout: int = 300) -> dict:
    port = PORTS.get(model, 8080)
    mid = _loaded_model_id(port)
    if not mid:
        return {"ok": False, "model": model,
                "error": "端口 %d 上没有已加载的模型" % port,
                "hint": "先跑 `sw_model_router.py use --model %s` 加载模型" % model}
    ext = os.path.splitext(path)[1].lower()
    mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".png": "image/png", ".webp": "image/webp"}.get(ext, "image/jpeg")

    body = {
        "model": mid,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url",
                 "image_url": {"url": "data:%s;base64,%s" % (mime, _b64(path))}},
            ],
        }],
        "max_tokens": max_tokens,
        "temperature": 0.2,
    }
    req = urllib.request.Request(
        "http://127.0.0.1:%d/v1/chat/completions" % port,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        msg = data["choices"][0]["message"]["content"]
        return {"ok": True, "model": model, "content": msg,
                "usage": data.get("usage")}
    except Exception as exc:
        return {"ok": False, "model": model,
                "error": "%s: %s" % (type(exc).__name__, str(exc)[:160]),
                "hint": "先跑 `sw_model_router.py use --model %s` 加载模型" % model}


def selftest() -> int:
    """自检：验证视觉链路。

    ★ 设计要点：本自检**不需要真图片**也要能跑。
      分三段：
        1) 视觉模块信息（配置层：仅提示，以 llama-local-autopilot 技能配置为准）
        2) 服务是否在跑（连接层）
        3) 若有图，端到端读一次（链路层）
      任一层不可用时**明确报 SKIP 而非 FAIL** ——
      因为「模型没加载」不等于「这道闸坏了」。
    """
    ok = True
    print("本地视觉能力自检")

    # 1) mmproj 文件：仅信息性提示（具体视觉模块以 llama-local-autopilot 技能配置为准）
    print("  ℹ️  本地视觉模块情况以 llama-local-autopilot 技能配置为准（不再硬编码路径）")

    # 2) 服务
    live = [m for m in PORTS if _probe(PORTS[m])]
    if live:
        print("  ✅ 在线服务：%s" % ", ".join(live))
    else:
        print("  ⏭ 没有本地模型在跑（先 use --model llama）")

    # 3) 端到端（只有在线且有图时才跑）
    if live and len(sys.argv) > 2:
        img = sys.argv[-1]
        if os.path.isfile(img):
            r = read_image(img, live[0], "这张图里是什么？30字以内。",
                           max_tokens=200)
            if r.get("ok") and r.get("content"):
                print("  ✅ 端到端读图成功：%s" % r["content"][:50])
            else:
                print("  ❌ 端到端读图失败：%s" % r.get("error", "")[:80])
                ok = False
        else:
            print("  ⏭ 未给图片，跳过端到端")

    print("VISION_SELFTEST_%s" % ("OK" if ok else "FAILED"))
    return EXIT_OK if ok else 1


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    if not argv:
        sys.stderr.write(__doc__ or "")
        return EXIT_INPUT

    path = argv[0]
    model = "llama"
    prompt = DEFAULT_PROMPT
    max_tokens = 900
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--model" and i + 1 < len(argv):
            model = argv[i + 1]; i += 2
        elif a == "--prompt" and i + 1 < len(argv):
            prompt = argv[i + 1]; i += 2
        elif a == "--max-tokens" and i + 1 < len(argv):
            try:
                max_tokens = int(argv[i + 1])
            except ValueError:
                return EXIT_INPUT
            i += 2
        else:
            i += 1

    if not os.path.isfile(path):
        sys.stderr.write("图片不存在: %s\n" % path)
        return EXIT_INPUT
    if model not in PORTS:
        sys.stderr.write("未知模型: %s（可选 %s）\n" % (model, list(PORTS)))
        return EXIT_INPUT
    if not _probe(PORTS[model]):
        sys.stderr.write("ERROR 视觉能力不可用：%s 服务未加载模型。\n"
                         "  先跑 `sw_model_router.py use --model %s`\n"
                         % (model, model))
        return EXIT_UNAVAILABLE

    r = read_image(path, model, prompt, max_tokens)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    return EXIT_OK if r.get("ok") else EXIT_CALL_FAILED


if __name__ == "__main__":
    sys.exit(main())
