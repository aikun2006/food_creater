r"""直接调用 AgentArts 工作流（替代控制台通用示例，自动带齐必填变量）。

用法（项目根目录）：
    .\.venv\Scripts\python.exe scripts\call_workflow.py --url "https://.../invocations" --key "32位Key"

或先用环境变量：
    $env:AGENTARTS_WORKFLOW_URL = "..."
    $env:AGENTARTS_API_KEY = "..."
    .\.venv\Scripts\python.exe scripts\call_workflow.py

可选参数：
    --image https://...   传图片引用（image_refs）；默认空串（网页当前不做识别）
    --raw                 打印完整原始事件（调试用）

说明：开始节点通常要求 query、case_json、image_refs 三个全局变量都有值，
控制台示例只给 query，所以照抄会报 101501。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

ITEMS = [
    {"id": "i1", "name": "鸡蛋", "qty": 3, "unit": "个", "state": "usable"},
    {"id": "i2", "name": "番茄", "qty": 2, "unit": "个", "state": "usable"},
    {"id": "i3", "name": "隔夜米饭", "qty": 300, "unit": "克", "state": "usable"},
]


def build_payload(image: str) -> dict:
    usable = [it for it in ITEMS if it["state"] == "usable"]
    case_json = json.dumps(
        {"items": [{k: it[k] for k in ("id", "name", "qty", "unit")} for it in usable]},
        ensure_ascii=False,
    )
    query = "可用食材清单（编号/名称/数量/单位）：\n" + "\n".join(
        f"- id={it['id']} 名称={it['name']} 数量={it['qty']} 单位={it['unit']}"
        for it in usable
    )
    return {"inputs": {"query": query, "case_json": case_json, "image_refs": image}}


def parse_events(text: str):
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload in ("[DONE]", "null"):
            continue
        try:
            yield json.loads(payload)
        except ValueError:
            continue


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=os.environ.get("AGENTARTS_WORKFLOW_URL", ""))
    ap.add_argument("--key", default=os.environ.get("AGENTARTS_API_KEY", ""))
    ap.add_argument("--image", default="")
    ap.add_argument("--raw", action="store_true")
    args = ap.parse_args()

    if not args.url or not args.key:
        print("缺参数：--url 与 --key（或设置 AGENTARTS_WORKFLOW_URL / AGENTARTS_API_KEY）")
        return 1

    body = json.dumps(build_payload(args.image), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        args.url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + args.key,
            "x-hw-agentarts-session-id": os.urandom(16).hex(),
        },
    )
    print("调用工作流……（最长约 120 秒）")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code}: {exc.read()[:300]!r}")
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"调用失败 {type(exc).__name__}: {exc}")
        return 2

    if args.raw:
        print(raw[:4000])
        return 0

    error_msg = None
    final = None
    for ev in parse_events(raw):
        kind = ev.get("event")
        if kind == "error":
            data = ev.get("data") or {}
            error_msg = data.get("message") or data.get("error_msg") or f"code={data.get('code')}"
        elif kind == "workflow_finished":
            outs = (ev.get("data") or {}).get("outputs") or {}
            final = outs.get("responseContent") or outs.get("result_json")

    if error_msg:
        print("工作流报错：", error_msg[:300])
        return 3
    if not final:
        print("未拿到 workflow_finished.outputs.responseContent，请加 --raw 查看原始事件")
        return 3
    try:
        obj = json.loads(final)
    except ValueError:
        print("responseContent 不是 JSON：", final[:300])
        return 3

    print("\n=== 最终结果 ===")
    print(json.dumps(obj, ensure_ascii=False, indent=1)[:3000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
