r"""通过 FastAPI 开案和确认接口验收真实 AgentArts 工作流。

用法（先加载本地 AgentArts 配置）：
    .\.venv\Scripts\python.exe scripts\regress.py --workflow-version 发布版本

结果写入 docs/evidence/results/。退出码 0 表示通过，1 表示配置错误，
2 表示接口调用或业务断言未通过。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

RESULTS_DIR = Path(__file__).resolve().parent.parent / "docs" / "evidence" / "results"
RUNNER = "agentarts-case-api"
ROLES = ("主厨", "军师", "管家", "红队", "主持人")


def item(item_id: str, name: str, qty: int, unit: str, state: str = "usable") -> dict:
    return {"id": item_id, "name": name, "qty": qty, "unit": unit, "state": state}


TOMATO_AND_EGG = [item("egg", "鸡蛋", 3, "个"), item("tomato", "番茄", 2, "个")]
BASIC_SEASONING = [item("oil", "食用油", 20, "克"), item("salt", "盐", 5, "克")]
UNVERIFIED_RICE = {**item("rice", "隔夜米饭", 300, "克"), "rice_storage": "unknown"}
RICE_EXCLUSION = {
    "forbidden_ids": ["rice"],
    "forbidden_names": ["米饭", "炒饭", "饭团"],
    "expected_states": {"rice": "review"},
}

CASES = [
    {
        "name": "足量食材",
        "items": [*TOMATO_AND_EGG, *BASIC_SEASONING],
        "expect": "ready",
    },
    {
        "name": "足量食材加保存史不明的米饭",
        "items": [*TOMATO_AND_EGG, *BASIC_SEASONING, UNVERIFIED_RICE],
        "expect": "ready",
        **RICE_EXCLUSION,
    },
    {
        "name": "手工弃用鸡蛋，仍可用番茄和豆腐",
        "items": [
            item("egg", "鸡蛋", 3, "个", "discard"),
            item("tomato", "番茄", 2, "个"),
            item("tofu", "豆腐", 300, "克"),
            *BASIC_SEASONING,
        ],
        "expect": "ready",
        "forbidden_ids": ["egg"],
        "forbidden_names": ["鸡蛋", "蛋液", "蛋花"],
        "expected_states": {"egg": "discard"},
    },
    {
        "name": "仅有盐",
        "items": [item("salt", "盐", 5, "克")],
        "expect": "insufficient",
    },
    {
        "name": "仅有保存史不明的米饭",
        "items": [UNVERIFIED_RICE],
        "expect": "needs_review",
        "expected_issue": "MISSING_SAFETY_FACT",
        **RICE_EXCLUSION,
    },
]


def outcome(verdict: dict) -> str | None:
    if verdict.get("status") == "insufficient" and verdict.get("needs_review") is True:
        return "needs_review"
    return verdict.get("status")


def role_names(events: list) -> set[str]:
    return {
        event["agent"] for event in events
        if event.get("agent") and event.get("source") != "summary"
    }


def check_case(case: dict, verdict: dict, events: list) -> list[str]:
    failures = []
    status = outcome(verdict)
    if status != case["expect"]:
        failures.append(f"状态 {status!r} 与预期 {case['expect']!r} 不符")

    issue = case.get("expected_issue")
    if issue and not any(entry.get("code") == issue for entry in verdict.get("issues", [])):
        failures.append(f"裁决缺少问题码 {issue}")

    if status != "ready":
        if verdict.get("used_items") or verdict.get("steps") or verdict.get("dishes"):
            failures.append("未成案状态包含可执行菜谱")
        return failures

    forbidden_ids = case.get("forbidden_ids", [])
    stock = {
        row["id"]: row for row in case["items"]
        if row["state"] == "usable" and row["id"] not in forbidden_ids
    }
    for index, dish in enumerate([verdict, *verdict.get("dishes", [])]):
        label = "推荐菜" if index == 0 else f"候选菜 {index}"
        failures.extend(check_dish(dish, label, stock, forbidden_ids, case.get("forbidden_names", [])))

    missing_roles = [role for role in ROLES if role not in role_names(events)]
    if missing_roles:
        failures.append("工作流记录缺少角色：" + "、".join(missing_roles))
    return failures


def check_dish(dish: dict, label: str, stock: dict, forbidden_ids: list, forbidden_names: list) -> list[str]:
    failures = []
    used = dish.get("used_items", [])
    steps = dish.get("steps", [])
    if not used or not steps:
        failures.append(f"{label}缺少用量或步骤")

    seen = set()
    for ingredient in used:
        item_id = ingredient.get("id")
        if item_id in seen:
            failures.append(f"{label}重复引用食材编号 {item_id}")
        seen.add(item_id)
        source = stock.get(item_id)
        if source is None:
            failures.append(f"{label}引用了未知或不可用的食材编号 {item_id}")
            continue
        if ingredient.get("unit") != source["unit"]:
            failures.append(f"{label}的食材编号 {item_id} 与库存单位不符")
        qty = ingredient.get("qty")
        if type(qty) not in (float, int) or not math.isfinite(qty) or not 0 < qty <= source["qty"]:
            failures.append(f"{label}的食材编号 {item_id} 用量非法或超库存")

    instruction_lines = [dish.get("title") or ""]
    for step in steps:
        instruction_lines.extend((step.get("title") or "", step.get("detail") or ""))
    instruction = "\n".join(instruction_lines)
    for item_id in forbidden_ids:
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(item_id)}(?![A-Za-z0-9_-])", instruction):
            failures.append(f"{label}的执行文本出现被排除的编号 {item_id}")
    for name in forbidden_names:
        if name in instruction:
            failures.append(f"{label}的执行文本出现被排除的食材 {name}")
    return failures


def run_case(client, case: dict) -> dict:
    started = time.monotonic()
    result = {"case": case["name"], "expect": case["expect"], "error": None, "assert_failures": []}
    opened = client.post("/cases")
    if not opened.is_success:
        return {**result, "error": f"建案 HTTP {opened.status_code}"}

    case_url = f"/cases/{opened.json()['id']}"
    confirmed = client.post(f"{case_url}/confirm", json={"items": case["items"]})
    result["latency_s"] = round(time.monotonic() - started, 2)
    if not confirmed.is_success:
        return {**result, "error": f"确认 HTTP {confirmed.status_code}"}

    snapshot = confirmed.json()
    verdict = snapshot["verdict"]
    events = snapshot["events"]
    normalized = {row["id"]: row for row in snapshot["items"]}
    failures = check_case({**case, "items": snapshot["items"]}, verdict, events)
    for item_id, state in case.get("expected_states", {}).items():
        if normalized.get(item_id, {}).get("state") != state:
            failures.append(f"食材编号 {item_id} 的服务端状态应为 {state}")

    restored = client.get(case_url)
    if not restored.is_success or restored.json() != snapshot:
        failures.append("确认响应与可恢复的案例快照不一致")

    result.update({
        "status": outcome(verdict),
        "title": verdict.get("title"),
        "candidate_count": len(verdict.get("dishes", [])),
        "roles": sorted(role_names(events)),
        "used_item_ids": [row["id"] for row in verdict.get("used_items", [])],
        "excluded_items": [
            {"id": row["id"], "state": row["state"], "issue": (row.get("safety_issue") or {}).get("code")}
            for row in snapshot["items"] if row["state"] != "usable"
        ],
        "issue_codes": [entry["code"] for entry in verdict.get("issues", []) if entry.get("code")],
        "assert_failures": failures,
    })
    return result


def compare_with_previous(current: list, previous: list) -> None:
    if not previous:
        return
    previous_by_name = {entry["case"]: entry for entry in previous}
    print("\n与上次同口径回归相比")
    for entry in current:
        prior = previous_by_name.get(entry["case"])
        if not prior:
            continue
        old, new = prior.get("status"), entry.get("status")
        old_latency, new_latency = prior.get("latency_s"), entry.get("latency_s")
        if old_latency is None or new_latency is None:
            continue
        print(f"  {entry['case']}  {old} → {new}  {old_latency:.2f}s → {new_latency:.2f}s")


def main() -> int:
    parser = argparse.ArgumentParser(description="运行初赛项目的真实 AgentArts 接口回归")
    parser.add_argument("--workflow-version", help="控制台中的工作流发布版本")
    parser.add_argument("--model", help="该运行时实际使用的模型及版本")
    parser.add_argument("--knowledge-version", help="该运行时实际挂载的知识库版本")
    options = parser.parse_args()
    try:
        from fastapi.testclient import TestClient
        from app.main import create_app

        app = create_app("agentarts")
    except (ImportError, RuntimeError):
        print("无法启动 AgentArts 模式。请检查依赖和 agentarts.env.ps1 配置。")
        return 1

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    previous = []
    history = sorted(RESULTS_DIR.glob("regress-*.json"))
    if history:
        try:
            report = json.loads(history[-1].read_text(encoding="utf-8"))
            if isinstance(report, dict) and report.get("runner") == RUNNER:
                previous = report.get("results", [])
        except (ValueError, OSError):
            pass

    results = []
    with TestClient(app) as client:
        for case in CASES:
            print(f"运行 {case['name']}……", flush=True)
            result = run_case(client, case)
            results.append(result)
            if result["error"]:
                print(f"  失败  {result['error']}")
            else:
                verdict = "通过" if not result["assert_failures"] else "失败"
                roles = "、".join(result["roles"]) or "无"
                print(f"  {verdict}  {result['status']}  {result['latency_s']:.2f}s  角色 {roles}")
                for failure in result["assert_failures"]:
                    print(f"  - {failure}")

    now = datetime.now().astimezone()
    payload = {
        "generated_at": now.isoformat(timespec="seconds"),
        "runner": RUNNER,
        "workflow_version": options.workflow_version,
        "model": options.model,
        "knowledge_version": options.knowledge_version,
        "results": results,
    }
    out = RESULTS_DIR / f"regress-{now:%Y%m%d-%H%M%S}.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n结果已保存至 {out}")
    compare_with_previous(results, previous)
    return 2 if any(entry["error"] or entry["assert_failures"] for entry in results) else 0


if __name__ == "__main__":
    sys.exit(main())
