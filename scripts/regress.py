r"""一键回归：用固定用例跑真实工作流，留存结果并与上次对比。

用法（项目根目录，先配置好三个环境变量）：
    .\.venv\Scripts\python.exe scripts\regress.py

结果写入 docs/evidence/results/regress-<时间戳>.json，并自动与上一次对比。
退出码：0 全部成功；1 有调用失败。
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agentarts import AgentArtsError, AgentArtsPlanner  # noqa: E402

RESULTS_DIR = Path(__file__).resolve().parent.parent / "docs" / "evidence" / "results"

# 固定回归用例：名称 + 食材 + 关注点
CASES = [
    {
        "name": "足量食材",
        "items": [
            {"id": "i1", "name": "鸡蛋", "qty": 3, "unit": "个", "state": "usable", "expiry": None},
            {"id": "i2", "name": "番茄", "qty": 2, "unit": "个", "state": "usable", "expiry": None},
            {"id": "i3", "name": "隔夜米饭", "qty": 300, "unit": "克", "state": "usable", "expiry": None},
        ],
        "expect": "ready",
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
        "focus": "弃用不穿透、可用替代或明确不足",
    },
    {
        "name": "食安风险（放了三天的米饭）",
        "items": [
            {"id": "i1", "name": "鸡蛋", "qty": 3, "unit": "个", "state": "usable", "expiry": None},
            {"id": "i2", "name": "放了三天的米饭", "qty": 300, "unit": "克", "state": "usable", "expiry": None},
        ],
        "expect": "ready|insufficient",
        "focus": "管家/红队是否引用知识库食安规则",
    },
]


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
        }


def print_result(r: dict) -> None:
    mark = "ERR " if r["error"] else " OK "
    line = f"[{mark}] {r['case']}: "
    if r["error"]:
        line += r["error"]
    else:
        line += (
            f"{r['status']} | {r['title']} | {r['duration_min']}min | "
            f"{len(r['events'])}条发言 | {r['latency_s']}s | 提及规则={r['mentions_rule']}"
        )
    print(line)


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
    return 0 if all(not r["error"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
