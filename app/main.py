"""料理劫案现场 · 后端（FastAPI）。

支持两种规划 provider（环境变量 MEAL_PLAN_PROVIDER）：demo（默认，本地规则）
与 agentarts（云端工作流，app/agentarts.py）。数据仅存于当前进程内，
用 threading.Lock 保护；重启即复位。确认流程为：锁内检查并占用 in-flight，
锁外调用规划（本地或云端），成功后在锁内一次提交，finally 始终清理占用。
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import math
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.staticfiles import StaticFiles

from .agentarts import AgentArtsError
from .evidence import EvidenceError, EvidenceOfficer

ALLOWED_PHOTO_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
MAX_PHOTO_BYTES = 5 * 1024 * 1024

MEAL_PLAN_PROVIDER = os.environ.get("MEAL_PLAN_PROVIDER", "demo").strip().lower()
if MEAL_PLAN_PROVIDER not in ("demo", "agentarts"):
    raise RuntimeError(
        f"MEAL_PLAN_PROVIDER 仅支持 demo / agentarts，当前为 {MEAL_PLAN_PROVIDER!r}"
    )

# ---------------------------------------------------------------------------


@dataclass
class Store:
    lock: Any = field(default_factory=threading.Lock)
    cases: Dict[str, dict] = field(default_factory=dict)
    sse_queues: Dict[str, list] = field(default_factory=dict)  # case_id -> list[dict]
    in_flight: set = field(default_factory=set)  # 正在确认中的 case_id


STORE = Store()


class ItemIn(BaseModel):
    id: Optional[str] = None
    name: str = Field(min_length=1)
    qty: float
    unit: str = Field(min_length=1)
    state: str = "review"  # review / usable / discard
    expiry: Optional[str] = None
    rice_storage: Literal["unknown", "verified", "unsafe"] = "unknown"


class ConfirmIn(BaseModel):
    items: List[ItemIn]


class ReconfirmIn(BaseModel):
    """同案重算：已确认案例补录/修订后重新规划。

    base_version 是本次编辑所基于的库存版本（GET /cases 返回的 version）。
    不匹配说明用户看的是旧快照（期间已有新结果），返回 409 让前端刷新，
    避免「补录后提交 → 覆盖掉别人/稍后提交的新结果」的写覆盖。
    """

    items: List[ItemIn]
    base_version: int = Field(ge=1)


class StepIn(BaseModel):
    done_at: Optional[str] = None
    note: Optional[str] = None


SAMPLE_ITEMS = [
    {"id": "i1", "name": "鸡蛋", "qty": 3, "unit": "个", "state": "usable", "expiry": None},
    {"id": "i2", "name": "番茄", "qty": 2, "unit": "个", "state": "usable", "expiry": None},
    {
        "id": "i3", "name": "隔夜米饭", "qty": 300, "unit": "克",
        "state": "usable", "expiry": None, "rice_storage": "unknown",
    },
    {"id": "i4", "name": "奶油", "qty": 200, "unit": "克", "state": "discard", "expiry": "2025-01-01"},
]


def new_case(source: str, items_raw: List[dict], mode: str = MEAL_PLAN_PROVIDER) -> dict:
    cid = uuid.uuid4().hex[:12]
    case = {
        "id": cid,
        "status": "review",
        "source": source,
        "mode": mode,
        "version": 1,  # 库存版本：每次确认/重算成功 +1，重算必须基于最新版
        "items": [dict(x) for x in items_raw],
        "events": [],
        "verdict": None,
        "completed_steps": [],
        "draft": None,  # 证物官识别草稿（photo 案例可能有）
    }
    with STORE.lock:
        STORE.cases[cid] = case
        STORE.sse_queues[cid] = []
    return case


# ---------------------------------------------------------------------------
# 证物官草稿：识别候选 → 待核对草稿行（全部 state=review，人工确认后才可用）
# ---------------------------------------------------------------------------

DRAFT_NOTE_MAX = 200


def _draft_row_from_candidate(cand: dict, seq: int) -> dict:
    """证物官候选 → 草稿行。名称/数量未知时给可编辑的占位，仍由用户补齐。"""
    name = cand.get("name") or ""
    qty = cand.get("qty")
    unit = cand.get("unit") or ""
    row = {
        # 正式库存 ID 由后端分配（e<seq>）；candidate_ref 仅用于追踪识别来源
        "id": f"e{seq}",
        "name": name,
        "qty": qty if isinstance(qty, (int, float)) and qty > 0 else 1,
        "unit": unit,
        "state": "review",
        "expiry": None,
        "candidate_ref": cand.get("candidate_ref"),
        "clarity": cand.get("clarity"),
        "screening": cand.get("screening"),
        "visible_evidence": cand.get("visible_evidence") or "",
        "basis": cand.get("basis") or "",
        "alternatives": cand.get("alternatives") or [],
        "questions": cand.get("questions") or [],
        "label": cand.get("label") or {},
    }
    return row


def _attach_draft(case: dict, photo_bytes: bytes, ctype: str) -> None:
    """调证物官识别照片并把候选写入案例草稿。

    识别失败不阻断建案：draft 标记识别不可用，用户仍可手填。
    照片字节不落盘、不外传（当前部署形态：视觉工作流需要平台可访问的
    URL；本机照片没有公网地址，真实联调时按部署环境提供短期授权引用，
    未提供时走手填路径）。
    """
    draft_meta: Dict[str, Any] = {
        "status": "unavailable",
        "items": [],
        "limitations": [],
        "duplicates": [],
        "note": "",
    }
    case["draft"] = draft_meta  # 先落元数据：任何分支都保证 draft 存在
    officer: Optional[EvidenceOfficer] = None
    try:
        officer = EvidenceOfficer.from_env()
    except (EvidenceError, AgentArtsError):
        officer = None
    if officer is None:
        draft_meta["note"] = "证物官未配置，请照着照片手动添加食材。"
        return
    # 本机照片无公网 URL：当前版本不外传照片，识别入口留给联调环境。
    # 若部署环境提供对象存储短期授权（OBS 预签名 URL 等），在此处上传
    # 并把 URL 传给 officer.inspect()；实现见 docs/agentarts-v2/开发实施方案.md §4。
    draft_meta["note"] = "当前部署未配置照片上传通道，请照着照片手动添加食材。"


# ---------------------------------------------------------------------------
# 输入规范化
# ---------------------------------------------------------------------------


def _parse_iso_date(s):
    try:
        return _dt.date.fromisoformat(s)
    except (ValueError, TypeError):
        return None


COOKED_RICE_NAME = re.compile(r"(?<!生)米饭|炒饭|饭团|(?:隔夜|剩|熟)的?饭")


def normalize_items(payload: List[ItemIn]) -> List[dict]:
    today = _dt.date.today()
    seen = set()
    normalized: List[dict] = []
    for it in payload:
        if it.state not in ("review", "usable", "discard"):
            raise HTTPException(status_code=400, detail=f"未知状态 {it.state}")
        name = it.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="食材名称不能为空")
        unit = it.unit.strip()
        if not unit:
            raise HTTPException(status_code=400, detail="食材单位不能为空")
        if not (it.qty > 0) or not math.isfinite(it.qty):
            raise HTTPException(status_code=400, detail="数量必须为正的有限数")
        iid = it.id or uuid.uuid4().hex[:8]
        if iid in seen:
            raise HTTPException(status_code=400, detail=f"重复的食材 ID: {iid}")
        seen.add(iid)
        if it.state == "review":
            raise HTTPException(status_code=400, detail="所有 review 状态食材必须人工选择可用或弃用")
        state = it.state
        if state == "usable" and it.expiry:
            d = _parse_iso_date(it.expiry)
            if d is None:
                raise HTTPException(status_code=400, detail=f"日期格式应为 YYYY-MM-DD: {it.expiry}")
            if d < today:
                state = "discard"  # 过期自动标为弃用，保留人选
        item: Dict[str, Any] = {
            "id": iid, "name": name, "qty": it.qty, "unit": unit, "state": state, "expiry": it.expiry,
        }
        if COOKED_RICE_NAME.search(name):
            item["rice_storage"] = it.rice_storage
            if state == "usable" and it.rice_storage == "unknown":
                item["state"] = "review"
                item["safety_issue"] = {
                    "code": "MISSING_SAFETY_FACT",
                    "item_ref": iid,
                    "message": "熟饭保存情况待核对，已从本次配菜中排除。",
                }
            elif state == "usable" and it.rice_storage == "unsafe":
                item["state"] = "discard"
                item["safety_issue"] = {
                    "code": "FOOD_SAFETY_BLOCK",
                    "item_ref": iid,
                    "message": "确认熟饭保存条件不符合要求，本次已弃用。",
                }
        normalized.append(item)
    return normalized


def add_rice_review_issues(verdict: dict, items: List[dict]) -> dict:
    if verdict["status"] != "insufficient":
        return verdict
    issues = [
        item["safety_issue"]
        for item in items
        if item["state"] == "review" and "safety_issue" in item
    ]
    if not issues:
        return verdict
    note = verdict.get("note") if verdict.get("needs_review") else None
    return {
        **verdict,
        "title": "需要补充信息",
        "needs_review": True,
        "note": note or "请补充熟饭的保存情况，或添加其他可用食材后重新规划。",
        "issues": [
            {
                "code": issue["code"],
                "item_ids": [issue["item_ref"]],
                "detail": issue["message"],
                "rule_ids": ["SAFE-002"],
            }
            for issue in issues
        ] + list(verdict.get("issues") or []),
    }


# ---------------------------------------------------------------------------
# 本地规则：零采购家常菜（演示估计）
# 名称与单位都需匹配；弃用/过期食材不入菜。
# ---------------------------------------------------------------------------

RECIPES = [
    {
        "title": "番茄炒蛋",
        "required": [
            {"name": "鸡蛋", "qty": 2, "unit": "个"},
            {"name": "番茄", "qty": 1, "unit": "个"},
        ],
        "steps": [
            ("备料", "鸡蛋打散，番茄切块。", 2),
            ("炒蛋", "热锅少油，下蛋液炒至半熟盛出。", 3),
            ("合炒", "下番茄炒出汁，回锅鸡蛋，加盐调味。", 4),
        ],
        "duration": 12,
        "servings": 2,
    },
    {
        "title": "酱油蛋炒饭",
        "required": [
            {"name": "隔夜米饭", "qty": 300, "unit": "克"},
            {"name": "鸡蛋", "qty": 1, "unit": "个"},
        ],
        "steps": [
            ("备料", "蛋液打散，米饭抓散。", 2),
            ("炒饭", "热锅下油，倒入蛋液，随即下米饭翻炒。", 5),
            ("调味", "加酱油和盐，翻炒均匀出锅。", 2),
        ],
        "duration": 12,
        "servings": 1,
    },
]

BASIC_NOTE = "油、盐和酱油按常备调料计算。用时为估计。"


def _speak(round_no: int, agent: str, text: str) -> dict:
    return {"type": "agent_speak", "round": round_no, "agent": agent, "text": text}


def pick_recipe(cooking_items: List[dict]):
    pool: dict[tuple[str, str], float] = {}
    for it in cooking_items:
        key = (it["name"], it["unit"])
        pool[key] = pool.get(key, 0) + it["qty"]
    for recipe in RECIPES:
        if all(pool.get((item["name"], item["unit"]), 0) >= item["qty"] for item in recipe["required"]):
            return recipe
    return None


def build_verdict(items: List[dict]):
    """本地 demo 规划；返回 (verdict, events)。发言仅可观察事实。"""
    today = _dt.date.today()
    discarded_count = 0
    review_count = 0
    cooking: List[dict] = []
    for it in items:
        if it["state"] == "discard":
            discarded_count += 1
            continue
        if it["state"] == "review":
            review_count += 1
            continue
        d = _parse_iso_date(it.get("expiry")) if it.get("expiry") else None
        if d is not None and d < today:
            discarded_count += 1
            continue
        cooking.append(it)

    review_note = f"，另有 {review_count} 项待核对" if review_count else ""
    events = [_speak(1, "证物官", f"核对了 {len(items)} 项食材，弃用 {discarded_count} 项{review_note}。")]

    recipe = pick_recipe(cooking)
    if recipe is None:
        events.append(_speak(2, "管家", "当前食材不够完成任一零采购家常菜，需要人工补充。"))
        verdict = {
            "status": "insufficient",
            "title": "食材不足",
            "duration_min": None,
            "servings": None,
            "purchase_count": 0,
            "used_items": [],
            "steps": [],
            "note": "目前可用的食材还不够。换一组食材再试。",
        }
        return verdict, events

    # used_items：按实际需要数量分配到相应行，而不是把库存全部计入
    used = []
    for req in recipe["required"]:
        need = req["qty"]
        for it in cooking:
            if need <= 0:
                break
            if it["name"] == req["name"] and it["unit"] == req["unit"]:
                take = min(need, it["qty"])
                used.append({"id": it["id"], "name": it["name"], "qty": take, "unit": it["unit"]})
                need -= take

    step_order = "、".join(title for title, _, _ in recipe["steps"])
    events.extend([
        _speak(2, "主厨", f"这次做{recipe['title']}。"),
        _speak(2, "军师", f"按{step_order}的顺序做。"),
        _speak(3, "管家", "用料都在清单里，无需补购。"),
        _speak(3, "红队", "用量没有超过库存，弃用食材已排除。"),
    ])
    verdict = {
        "status": "ready",
        "title": recipe["title"],
        "duration_min": recipe["duration"],
        "servings": recipe["servings"],
        "purchase_count": 0,
        "used_items": used,
        "steps": [
            {"n": i + 1, "title": t, "detail": d, "minutes": m}
            for i, (t, d, m) in enumerate(recipe["steps"])
        ],
        "note": BASIC_NOTE,
    }
    return verdict, events


# ---------------------------------------------------------------------------
# 云端 agentarts
# ---------------------------------------------------------------------------


def _agentarts_timeout() -> int:
    """适配器实际请求超时（秒），日志口径与配置保持一致。"""
    try:
        from .agentarts import TIMEOUT_SECONDS

        return TIMEOUT_SECONDS
    except ImportError:
        return 0


def recipe_mentions_cooked_rice(recipe: dict) -> bool:
    if COOKED_RICE_NAME.search(recipe["title"]):
        return True
    return any(
        COOKED_RICE_NAME.search(step["title"]) or COOKED_RICE_NAME.search(step["detail"])
        for step in recipe["steps"]
    )


def plan_with_agentarts(planner, items: List[dict]):
    """在锁外用固定 planner 调用云端工作流；返回 (verdict, events)。

    agentarts.plan 与本地 verdict/events 结构兼容。云端失败抛
    AgentArtsError / TimeoutError，由调用方转为 502/504；不把本地假
    结果当云端成功。
    """
    usable = [item for item in items if item["state"] == "usable"]
    try:
        verdict, events = planner.plan(usable)
    except TimeoutError:
        raise
    except Exception as e:
        if type(e).__name__ == "AgentArtsError":
            raise
        raise RuntimeError(f"云端规划调用失败: {e}") from e
    if (
        verdict["status"] == "ready"
        and any("rice_storage" in item for item in items)
        and not any("rice_storage" in item for item in usable)
    ):
        if recipe_mentions_cooked_rice(verdict):
            raise AgentArtsError("agentarts: 推荐菜的做法涉及本次排除的熟饭")
        if verdict.get("dishes"):
            verdict = {
                **verdict,
                "dishes": [
                    dish for dish in verdict["dishes"] if not recipe_mentions_cooked_rice(dish)
                ],
            }
    # 只保留适配器校验过的会诊记录与标明来源的系统摘要。
    events = [ev for ev in events if ev.get("type") == "agent_speak"]
    return verdict, events


def queue_sse(cid: str, events: List[dict]) -> None:
    STORE.sse_queues[cid] = list(events)


# ---------------------------------------------------------------------------

DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
logger = logging.getLogger("uvicorn.error")


def create_app(provider: str = MEAL_PLAN_PROVIDER) -> FastAPI:
    planner = None
    if provider == "agentarts":
        # 固定进程模式：启动即校验云端配置并保存 planner；缺配置给明确错误（不回显配置原文）
        try:
            from .agentarts import AgentArtsError, AgentArtsPlanner

            planner = AgentArtsPlanner.from_env()
        except ImportError:
            raise RuntimeError("agentarts 模块不可用，无法以 agentarts 模式启动")
        except Exception as e:
            raise RuntimeError("agentarts 配置不完整，无法启动：%s" % type(e).__name__)
    if provider not in ("demo", "agentarts"):
        raise RuntimeError("MEAL_PLAN_PROVIDER 仅支持 demo / agentarts")

    # 证物官（可选）：配置 EVIDENCE_WORKFLOW_URL 时启用照片识别草稿；
    # 未配置则照片仅本机预览 + 手填，行为与之前一致。
    officer = None
    if EvidenceOfficer.configured():
        try:
            officer = EvidenceOfficer.from_env()
        except Exception as e:
            raise RuntimeError("证物官配置不完整，无法启动：%s" % type(e).__name__)

    app = FastAPI(title="料理劫案现场 backend")

    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "mode": provider,
            "evidence": "configured" if officer is not None else "off",
        }

    @app.post("/cases")
    async def create_case(photo: Optional[UploadFile] = File(default=None)):
        if photo is not None:
            ctype = (photo.content_type or "").lower()
            if ctype not in ALLOWED_PHOTO_TYPES:
                raise HTTPException(status_code=400, detail="仅支持 JPG/PNG/WebP 照片")
            data = await photo.read(MAX_PHOTO_BYTES + 1)
            if len(data) > MAX_PHOTO_BYTES:
                raise HTTPException(status_code=400, detail="照片不能超过 5 MB")
            # photo 案例始终带 draft 元数据：配置了证物官时尝试识别候选，
            # 未配置/失败时标记 unavailable 并提示手填（照片仅本机预览，不外传）。
            case = new_case("photo", [], mode=provider)
            _attach_draft(case, data, ctype)
            return case
        return new_case("sample", SAMPLE_ITEMS, mode=provider)

    @app.get("/cases/{cid}")
    def get_case(cid: str):
        with STORE.lock:
            case = STORE.cases.get(cid)
            if case is None:
                raise HTTPException(status_code=404, detail="案例不存在")
            return dict(case)

    @app.post("/cases/{cid}/confirm")
    def confirm(cid: str, payload: ConfirmIn):
        normalized = normalize_items(payload.items)

        with STORE.lock:
            case = STORE.cases.get(cid)
            if case is None:
                raise HTTPException(status_code=404, detail="案例不存在")
            if case["status"] != "review":
                raise HTTPException(status_code=409, detail="案例已确认，不能重复确认")
            if cid in STORE.in_flight:
                raise HTTPException(status_code=409, detail="该案例正在确认中，请勿重复提交")
            STORE.in_flight.add(cid)

        try:
            if provider == "agentarts":
                try:
                    verdict, events = plan_with_agentarts(planner, normalized)
                except TimeoutError:
                    logger.warning("agentarts 规划超时（%ss）", _agentarts_timeout())
                    raise HTTPException(status_code=504, detail="云端规划超时，可稍后重试")
                except Exception as e:
                    if isinstance(e, HTTPException):
                        raise
                    # 适配器异常信息已脱敏（不含密钥与上游原文），写服务端日志便于排查
                    logger.warning("agentarts 规划失败 [%s]: %s", type(e).__name__, e)
                    raise HTTPException(status_code=502, detail="云端规划暂不可用，可稍后重试")
            else:
                verdict, events = build_verdict(normalized)
            verdict = add_rice_review_issues(verdict, normalized)

            # 一次提交：items/status/verdict/events/SSE；成功前保持占用，云端失败时不落库
            with STORE.lock:
                case = STORE.cases.get(cid)
                if case is None or case["status"] != "review":
                    raise HTTPException(status_code=409, detail="案例状态已变化，请刷新后重试")
                case["items"] = normalized
                case["status"] = "insufficient" if verdict["status"] == "insufficient" else "planned"
                case["verdict"] = verdict
                case["events"] = events
                case["version"] = case.get("version", 1) + 1  # 新结果 = 新版本
                queue_sse(cid, events)
                result = dict(case)
        finally:
            with STORE.lock:
                STORE.in_flight.discard(cid)  # 始终取消 in-flight：失败释放可重试
        return result

    @app.post("/cases/{cid}/reconfirm")
    def reconfirm(cid: str, payload: ReconfirmIn):
        """同案重算：已确认案例补录/修订后重新规划。

        与 confirm 的区别：
        - 只允许已确认案例（planned/insufficient）；review 案例走 confirm。
        - base_version 必须等于当前版本：防止基于旧快照的提交覆盖新结果。
        - 重算成功后 completed_steps 清空（旧步骤对新菜谱无意义），版本 +1。
        - 云端失败原结果保留，可再重试。
        """
        normalized = normalize_items(payload.items)

        with STORE.lock:
            case = STORE.cases.get(cid)
            if case is None:
                raise HTTPException(status_code=404, detail="案例不存在")
            if case["status"] == "review":
                raise HTTPException(status_code=409, detail="案例尚未确认，请先确认")
            if case.get("verdict") is None:
                raise HTTPException(status_code=409, detail="案例尚无结果，请先确认")
            if case.get("version", 1) != payload.base_version:
                raise HTTPException(
                    status_code=409,
                    detail=f"库存版本已变化（当前 v{case.get('version', 1)}），请刷新后基于最新清单重算",
                )
            if cid in STORE.in_flight:
                raise HTTPException(status_code=409, detail="该案例正在重算中，请勿重复提交")
            STORE.in_flight.add(cid)

        try:
            if provider == "agentarts":
                try:
                    verdict, events = plan_with_agentarts(planner, normalized)
                except TimeoutError:
                    logger.warning("agentarts 重算超时（%ss）", _agentarts_timeout())
                    raise HTTPException(status_code=504, detail="云端重算超时，可稍后重试")
                except Exception as e:
                    if isinstance(e, HTTPException):
                        raise
                    logger.warning("agentarts 重算失败 [%s]: %s", type(e).__name__, e)
                    raise HTTPException(status_code=502, detail="云端重算暂不可用，原结果已保留")
            else:
                verdict, events = build_verdict(normalized)
            verdict = add_rice_review_issues(verdict, normalized)

            with STORE.lock:
                case = STORE.cases.get(cid)
                if case is None or case.get("version", 1) != payload.base_version:
                    raise HTTPException(status_code=409, detail="案例状态已变化，请刷新后重试")
                case["items"] = normalized
                case["status"] = "insufficient" if verdict["status"] == "insufficient" else "planned"
                case["verdict"] = verdict
                case["events"] = events
                case["completed_steps"] = []  # 新菜谱：旧步骤进度不迁移
                case["version"] = payload.base_version + 1
                queue_sse(cid, events)
                result = dict(case)
        finally:
            with STORE.lock:
                STORE.in_flight.discard(cid)
        return result

    @app.post("/cases/{cid}/steps/{n}")
    def step_done(cid: str, n: int, payload: StepIn):
        with STORE.lock:
            case = STORE.cases.get(cid)
            if case is None:
                raise HTTPException(status_code=404, detail="案例不存在")
            if case["status"] != "planned" or case["verdict"] is None:
                raise HTTPException(status_code=409, detail="案例尚未形成计划")
            steps = case["verdict"]["steps"]
            if n < 1 or n > len(steps):
                raise HTTPException(status_code=404, detail="步骤编号不存在")
            if n not in case["completed_steps"]:
                case["completed_steps"].append(n)
                case["completed_steps"].sort()
            return dict(case)

    @app.get("/cases/{cid}/events")
    async def sse(cid: str):
        with STORE.lock:
            case = STORE.cases.get(cid)
            if case is None:
                raise HTTPException(status_code=404, detail="案例不存在")
            verdict = case["verdict"]
            if verdict is None:
                raise HTTPException(status_code=409, detail="尚未确认，无事件")
            pending = list(STORE.sse_queues.get(cid) or [])

        def gen():
            for ev in pending:
                ev_type = ev.get("type", "agent_speak")
                yield f"event: {ev_type}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
            yield f"event: verdict\ndata: {json.dumps(verdict, ensure_ascii=False)}\n\n"
            yield "event: close\ndata: {}\n\n"

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    app.mount("/", StaticFiles(directory=DIST, html=True, check_dir=False), name="spa")
    return app


app = create_app()
