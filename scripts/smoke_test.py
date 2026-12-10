r"""直连 AgentArts 工作流试运行（不依赖网页，验证配置与返回契约）。

用法（项目根目录，PowerShell）：
    $env:MEAL_PLAN_PROVIDER = "agentarts"
    $env:AGENTARTS_WORKFLOW_URL = "https://.../runtimes/xxx/invocations"
    $env:AGENTARTS_API_KEY = "..."
    .\.venv\Scripts\python.exe scripts\smoke_test.py

也可以用 agentarts.env.ps1：先执行 . .\agentarts.env.ps1 再运行本脚本。
退出码：0 成功，1 配置缺失，2 超时，3 调用/契约失败。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agentarts import TIMEOUT_SECONDS, AgentArtsError, AgentArtsPlanner  # noqa: E402

# 只用足量的主料和调味料做直连自检；完整的证据门控走 regress.py。
ITEMS = [
    {"id": "i1", "name": "鸡蛋", "qty": 3, "unit": "个", "state": "usable", "expiry": None},
    {"id": "i2", "name": "番茄", "qty": 2, "unit": "个", "state": "usable", "expiry": None},
    {"id": "i3", "name": "食用油", "qty": 20, "unit": "克", "state": "usable", "expiry": None},
    {"id": "i4", "name": "盐", "qty": 5, "unit": "克", "state": "usable", "expiry": None},
]


def main() -> int:
    debug = "--debug" in sys.argv
    try:
        planner = AgentArtsPlanner.from_env()
    except AgentArtsError as exc:
        print(f"[配置缺失] {exc}")
        print("先设置 AGENTARTS_WORKFLOW_URL 与 AGENTARTS_API_KEY（见 agentarts.env.example.ps1）")
        return 1

    usable = [it for it in ITEMS if it["state"] == "usable"]
    print(f"鉴权头: {planner._auth_header}（值已隐藏）")
    print(f"调用工作流……（单次最长约 {TIMEOUT_SECONDS} 秒）")

    if debug:
        # 只调一次：打印原始响应，验证包装结构，不重复消费模型额度
        case_json = planner._build_case_json(usable)
        query = planner._build_query_text(usable)
        data = planner._post(case_json, query)
        print("[debug] 原始响应（截断 4000 字符）:")
        print(json.dumps(data, ensure_ascii=False)[:4000])
        try:
            biz = planner._unwrap(data)
            print("[debug] 业务体识别成功，顶层字段:", list(biz)[:12])
            print("[debug] 主持人 events 条数:", len(biz.get("events") or []))
        except Exception as exc:  # noqa: BLE001 - 调试脚本展示原始问题
            print(f"[debug] 业务体识别失败: {exc}")
        return 0

    try:
        verdict, events = planner.plan(ITEMS)
    except TimeoutError:
        print(f"[超时] 工作流 {TIMEOUT_SECONDS} 秒内未返回。可重试；仍超时就在控制台用调试模式看哪一步慢。")
        return 2
    except AgentArtsError as exc:
        print(f"[调用失败] {exc}")
        print("排查顺序：工作流是否已发布 → 调用地址是否完整 → API Key 是否有效 → MaaS 模型额度")
        return 3

    print(f"状态    : {verdict['status']}")
    print(f"菜名    : {verdict.get('title')}")
    print(f"用时    : {verdict.get('duration_min')} 分钟 | 份数: {verdict.get('servings')}")
    print(f"用料    : {[(u['name'], u['qty'], u['unit']) for u in verdict.get('used_items', [])]}")
    print(f"步骤    : {[s['title'] for s in verdict.get('steps', [])]}")
    print(f"风险    : {verdict.get('risks', [])}")
    print("会诊发言:")
    if events:
        for ev in events:
            if ev.get("source") == "summary":
                print(f"  系统摘要: {ev['text']}")
                continue
            print(f"  第{ev['round']}轮 {ev['agent']}: {ev['text']}")
    else:
        print("  （工作流没有可展示的角色记录）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
