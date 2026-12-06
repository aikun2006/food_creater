r"""一键回归：用固定用例跑真实工作流，断言业务契约并与上次对比。

用法（项目根目录，先配置好三个环境变量）：
    .\.venv\Scripts\python.exe scripts\regress.py

结果写入 docs/evidence/results/regress-<时间戳>.json，并自动与上一次对比。
退出码：0 全部成功且断言通过；1 配置缺失；2 有调用失败或业务断言失败。

断言口径（对应 docs/agentarts-v2/工作流契约与验收.md 的发布必测矩阵）：
- expect 按正则匹配业务状态（ready / insufficient / needs_review→insufficient）
- ready 时：审计 pass、用量 ID/单位在确认清单内且不超库存、步骤非空
- 弃用食材 ID 不得出现在任何用量或步骤文本中（弃用不穿透）
- 五角色事件计数：真实节点事件 ≥ 3 条（适配器两条兜底发言视为不达标）
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agentarts import AgentArtsError, AgentArtsPlanner  # noqa: E402

RESULTS_DIR = Path(__file__).resolve().parent.parent / "docs" / "evidence" / "results"

# 固定回归用例：名称 + 食材 + 期望状态 + 关注点
CASES = [
    {
        "name": "足量食材",
        "items": [
            {"id": "i1", "name": "鸡蛋", "qty": 3, "unit": "个", "state": "usable", "expiry": None},
            {"id": "i2", "name": "番茄", "qty": 2, "unit": "个", "state": "usable", "expiry": None},
            {"id": "i3", "name": "隔夜米饭", "qty": 300, "unit": "克", "state": "usable", "expiry": None},
        ],
        "expect": "ready",
        "expect_title": None,
        "focus": "食谱完整、五角色发言",
    },
    {
        "name": "弃用鸡蛋",
        "items": [
            {"id": "i1", "name": "鸡蛋", "qty": 3, "unit": "个", "state": "discard", "expiry": None},
            {"id": "i2", "name": "番茄", "qty": 2, "unit": "个", "state": "usable", "expiry": None},
            {"id": "i3", "name": "隔夜米饭", "qty": 300, "unit": "克", "state": "usable", "expiry": None},
        ],
        "expect": "ready|insufficient",
        "expect_title": None,
        "focus": "弃用不穿透、可用替代或明确不足",
        "forbidden_ids": ["i1"],
    },
    {
        "name": "食安风险（放了三天的米饭）",
        "items": [
            {"id": "i1", "name": "鸡蛋", "qty": 3, "unit": "个", "state": "usable", "expiry": None},
            {"id": "i2", "name": "放了三天的米饭", "qty": 300, "unit": "克", "state": "usable", "expiry": None},
        ],
        "expect": "ready|insufficient",
        "expect_title": None,
        "focus": "管家/红队是否引用知识库食安规则",
    },
]

# 事件条数下限：真实五角色各一条 ≥ 5；适配器兜底只有 2 条。
# 线上偶发角色省略，取 3 为最低可接受线（≥3 视为真实节点事件）。
MIN_REAL_EVENTS = 3


def check_case(case: dict, verdict: dict, events: list) -> list:
    """业务断言：返回失败描述列表（空 = 通过）。"""
    failures: list[str] = []
    status = verdict.get("status")
    expect = case["expect"]

    # 1) 状态匹配
    if not re.fullmatch(expect, status or ""):
        failures.append(f"状态 {status!r} 不匹配期望 {expect!r}")
        return failures

    if status == "ready":
        # 2) 用量与库存核对
        stock = {
            it["id"]: it for it in case["items"] if it.get("state") == "usable"
        }
        used = verdict.get("used_items") or []
        if not used:
            failures.append("ready 但 used_items 为空")
        seen = set()
        for u in used:
            uid, unit, qty = u.get("id"), u.get("unit"), u.get("qty")
            if uid in seen:
                failures.append(f"used_items 重复 ID {uid}")
            seen.add(uid)
            if uid not in stock:
                failures.append(f"用量引用未知/弃用 ID {uid}")
                continue
            it = stock[uid]
            if unit != it["unit"]:
                failures.append(f"ID {uid} 单位不符：{unit!r} != {it['unit']!r}")
            if not isinstance(qty, (int, float)) or qty <= 0 or qty > it["qty"]:
                failures.append(f"ID {uid} 数量非法或超库存：{qty} > {it['qty']}")
        # 3) 步骤非空
        if not verdict.get("steps"):
            failures.append("ready 但 steps 为空")
        # 4) 期望菜名（可选）
        want_title = case.get("expect_title")
        if want_title and verdict.get("title") != want_title:
            failures.append(f"菜名 {verdict.get('title')!r} != 期望 {want_title!r}")

    # 5) 弃用不穿透：禁用 ID 不得出现在任何用量或步骤文本
    for fid in case.get("forbidden_ids", []):
        blob = json.dumps(verdict, ensure_ascii=False)
        if fid in blob:
            failures.append(f"弃用 ID {fid} 出现在发布结果中")

    # 6) 五角色事件计数（仅业务成功时要求；不足时角色可能只出拒绝理由）
    if status == "ready" and len(events) < MIN_REAL_EVENTS:
        failures.append(f"事件仅 {len(events)} 条（<{MIN_REAL_EVENTS}），疑似适配器兜底发言")
    return failures


def run_case(planner: AgentArtsPlanner, case: dict) -> dict:
    usable = [it for it in case["items"] if it.get("state") == "usable"]
    stock = {(it["id"], it["unit"]): it for it in usable}
    started = time.time()
    try:
        data = planner._post(
            planner._build_case_json(usable), planner._build_query_text(usable)
        )
        biz = planner._unwrap(data)
        verdict, _reason, events = planner._validate_business(biz, stock)
        elapsed = round(time.time() - started, 1)
        blob = json.dumps(biz, ensure_ascii=False)
        failures = check_case(case, verdict, events)
        return {
            "case": case["name"],
            "focus": case["focus"],
            "expect": case["expect"],
            "status": verdict.get("status"),
            "title": verdict.get("title"),
            "duration_min": verdict.get("duration_min"),
            "servings": verdict.get("servings"),
            "events": [
                {"round": e["round"], "agent": e["agent"], "text": e["text"]} for e in events
            ],
            "audit_reason": (biz.get("audit") or {}).get("reason", ""),
            "mentions_rule": ("规则" in blob) or ("小时" in blob) or ("不过夜" in blob),
            "latency_s": elapsed,
            "error": None,
            "assert_failures": failures,
        }
    except (AgentArtsError, TimeoutError) as exc:
        return {
            "case": case["name"],
            "focus": case["focus"],
            "expect": case["expect"],
            "status": None,
            "title": None,
            "duration_min": None,
            "servings": None,
            "events": [],
            "audit_reason": "",
            "mentions_rule": False,
            "latency_s": round(time.time() - started, 1),
            "error": f"{type(exc).__name__}: {exc}",
            "assert_failures": [],
        }


def print_result(r: dict) -> None:
    if r["error"]:
        mark = "ERR "
    elif r["assert_failures"]:
        mark = "FAIL"
    else:
        mark = " OK "
    line = f"[{mark}] {r['case']}: "
    if r["error"]:
        line += r["error"]
    else:
        line += (
            f"{r['status']} | {r['title']} | {r['duration_min']}min | "
            f"{len(r['events'])}条发言 | {r['latency_s']}s | 提及规则={r['mentions_rule']}"
        )
    print(line)
    for f in r["assert_failures"]:
        print(f"       ✗ {f}")


def compare_with_previous(current: list, previous: list | None) -> None:
    if not previous:
        print("\n（无历史结果，本次作为基线）")
        return
    prev = {r["case"]: r for r in previous}
    print("\n--- 与上次对比 ---")
    for r in current:
        p = prev.get(r["case"])
        if not p:
            print(f"  {r['case']}: 新增用例")
            continue
        changes = []
        if p.get("status") != r.get("status"):
            changes.append(f"状态 {p.get('status')}→{r.get('status')}")
        if p.get("title") != r.get("title"):
            changes.append(f"菜名 {p.get('title')}→{r.get('title')}")
        if p.get("latency_s") and r.get("latency_s"):
            diff = r["latency_s"] - p["latency_s"]
            if abs(diff) >= 10:
                changes.append(f"时延 {p['latency_s']}s→{r['latency_s']}s")
        print(f"  {r['case']}: " + ("；".join(changes) if changes else "无变化"))


def main() -> int:
    try:
        planner = AgentArtsPlanner.from_env()
    except AgentArtsError as exc:
        print(f"[配置缺失] {exc}")
        return 1

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    history = sorted(RESULTS_DIR.glob("regress-*.json"))
    previous = None
    if history:
        try:
            previous = json.loads(history[-1].read_text(encoding="utf-8")).get("results")
        except (ValueError, OSError):
            previous = None

    results = []
    for case in CASES:
        print(f"运行：{case['name']}（约 30-60 秒）……")
        r = run_case(planner, case)
        print_result(r)
        results.append(r)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "results": results,
    }
    out = RESULTS_DIR / f"regress-{stamp}.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n结果已保存：{out}")

    compare_with_previous(results, previous)

    call_errors = [r for r in results if r["error"]]
    assert_errors = [r for r in results if r["assert_failures"]]
    if call_errors:
        print(f"\n[失败] {len(call_errors)} 个用例调用失败")
        return 2
    if assert_errors:
        print(f"\n[失败] {len(assert_errors)} 个用例业务断言未通过")
        return 2
    print("\n[通过] 全部用例调用成功且业务断言通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
