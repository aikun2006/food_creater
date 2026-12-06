"""证物官视觉工作流适配器（独立 AgentArts runtime，复用五角色适配器的传输层）。

契约（docs/agentarts-v2/角色提示词.md §1）：
- POST {EVIDENCE_WORKFLOW_URL}，鉴权与会话头同五角色（Bearer key +
  x-hw-agentarts-session-id），body {"inputs":{"query":..., "image":[URL...]}}。
- 业务体顶层固定 schema_version/status/observations/possible_duplicates/limitations。
- observation 字段：candidate_ref/image_id/location/name/alternatives/clarity/
  visible_quantity(value,unit,basis)/label(...)/screening/visible_evidence/questions。
- status: ready_for_review（有候选）| no_evidence（无可见证据）。
  图片获取或解析故障走技术错误（EvidenceError），不伪装成 no_evidence。

安全：与 agentarts.py 相同——HTTPS、证书校验、拒绝重定向、响应体上限、
密钥与上游原文不入日志/异常。候选仅是识别线索：转成草稿后一律 state=review，
使用资格由人工确认 + 服务端规则决定（本模块不做资格判定）。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, List, Optional

from .agentarts import (
    MAX_BODY_BYTES,
    TIMEOUT_SECONDS,
    AgentArtsError,
    AgentArtsPlanner,
    _NoRedirect,
    _err,
    _finite_number,
    _nonempty_str,
)

_extract_json = AgentArtsPlanner._extract_json


class EvidenceError(RuntimeError):
    """证物官调用/解析失败（配置/网络/契约校验）。详情不含密钥与上游原文。"""


def _eerr(msg: str) -> EvidenceError:
    return EvidenceError(f"evidence: {msg}")


ALLOWED_STATUS = ("ready_for_review", "no_evidence")
ALLOWED_CLARITY = ("clear", "partial", "unclear")
ALLOWED_SCREENING = ("identified", "needs_review", "visible_concern")
ALLOWED_DATE_KIND = ("production", "expiry", "other", "unknown")
MAX_OBSERVATIONS = 30
MAX_QUESTIONS = 4  # 每候选至多两条 × 保留余量
MAX_LIMITATIONS = 10


class EvidenceOfficer:
    """调用证物官视觉工作流，把识别候选转成待核对草稿行。"""

    def __init__(
        self,
        url: str,
        api_key: str,
        auth_header: str = "Authorization",
        auth_prefix: Optional[str] = None,
    ):
        # 复用五角色适配器的 URL/密钥校验与 opener（拒绝重定向）
        self._planner = AgentArtsPlanner(
            url, api_key, auth_header=auth_header, auth_prefix=auth_prefix
        )
        self._url = url

    @classmethod
    def from_env(cls) -> "EvidenceOfficer":
        import os

        url = os.environ.get("EVIDENCE_WORKFLOW_URL", "").strip()
        key = os.environ.get("EVIDENCE_API_KEY", "").strip()
        header = os.environ.get("EVIDENCE_AUTH_HEADER", "").strip() or os.environ.get(
            "AGENTARTS_AUTH_HEADER", ""
        ).strip() or "Authorization"
        prefix_env = os.environ.get("EVIDENCE_AUTH_PREFIX") or os.environ.get("AGENTARTS_AUTH_PREFIX")
        return cls(url, key, auth_header=header, auth_prefix=prefix_env)

    @staticmethod
    def configured() -> bool:
        import os

        return bool(os.environ.get("EVIDENCE_WORKFLOW_URL", "").strip())

    # ------------------------------------------------------------------
    # 请求
    # ------------------------------------------------------------------

    @staticmethod
    def _build_query_text(image_refs: List[str], note: str = "") -> str:
        lines = []
        for i, ref in enumerate(image_refs, start=1):
            lines.append(f"第 {i} 张图对应 img{i}。")
        if note.strip():
            lines.append(f"用户补录：{note.strip()}")
        else:
            lines.append("用户补录为空。")
        return "\n".join(lines)

    def _post(self, query_text: str, image_refs: List[str]) -> dict:
        body = json.dumps(
            {"inputs": {"query": query_text, "image": image_refs}},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "x-hw-agentarts-session-id": uuid.uuid4().hex,
        }
        headers[self._planner._auth_header] = self._planner._auth_prefix + self._planner._api_key
        req = urllib.request.Request(self._url, data=body, method="POST", headers=headers)
        opener = self._planner._opener
        try:
            with opener.open(req, timeout=TIMEOUT_SECONDS) as resp:
                if getattr(resp, "status", 200) != 200:
                    raise _eerr(f"云端返回非 200 状态: {resp.status}")
                ctype = str(resp.headers.get("Content-Type") or "").lower()
                length = resp.headers.get("Content-Length")
                if length and int(length) > MAX_BODY_BYTES:
                    raise _eerr("响应体超过上限")
                raw = resp.read(MAX_BODY_BYTES + 1)
                if len(raw) > MAX_BODY_BYTES:
                    raise _eerr("响应体超过上限")
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 401:
                raise _eerr("HTTP 调用失败: 401（鉴权失败：检查证物官工作流的入站认证方式）") from None
            raise _eerr(f"HTTP 调用失败: {e.code}") from None
        except urllib.error.URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise TimeoutError("证物官识别超时") from None
            raise _eerr("暂时连不上证物官工作流") from None
        except TimeoutError:
            raise TimeoutError("证物官识别超时") from None
        except EvidenceError:
            raise
        except AgentArtsError:
            raise _eerr("调用失败") from None
        except Exception as e:
            raise _eerr(f"调用失败: {type(e).__name__}") from None
        return self._decode(raw.decode("utf-8", errors="replace"), ctype)

    # ------------------------------------------------------------------
    # 响应解包与业务校验
    # ------------------------------------------------------------------

    def _decode(self, text: str, ctype: str) -> dict:
        """复用五角色适配器的多形态解包（包装层/围栏/流式），再定位证物官业务体。

        _decode_response 是实例方法（内部用 self._parse_stream），这里借
        self._planner 调用；解包结果与五角色无关，仅复用传输层解析。
        """
        data = self._planner._decode_response(text, ctype)
        return self._unwrap(data)

    @staticmethod
    def _is_business(c: Any) -> bool:
        return isinstance(c, dict) and "observations" in c and "status" in c

    @classmethod
    def _unwrap(cls, data: dict) -> dict:
        seen: set = set()
        queue: List[Any] = [data]
        while queue and len(seen) < 200:
            cur = queue.pop(0)
            if isinstance(cur, (dict, list, str)) and id(cur) in seen:
                continue
            if isinstance(cur, (dict, list, str)):
                seen.add(id(cur))
            if isinstance(cur, dict):
                if cls._is_business(cur):
                    return cur
                err_obj = cur.get("error")
                if isinstance(err_obj, dict):
                    emsg = _nonempty_str(err_obj.get("message"), 120) or _nonempty_str(err_obj.get("code"), 40)
                    if emsg:
                        raise _eerr(f"工作流返回错误: {emsg}")
                queue.extend(cur.values())
            elif isinstance(cur, list):
                queue.extend(cur)
            elif isinstance(cur, str) and cur.strip() and len(cur) <= 200_000:
                inner = _extract_json(cur)
                if cls._is_business(inner):
                    return inner
                if isinstance(inner, dict):
                    queue.append(inner)
        raise _eerr("未识别的证物官响应结构")

    # ------------------------------------------------------------------
    # 候选清洗：observation → 草稿行（全部 state=review，待人工确认）
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_questions(raw: Any) -> List[dict]:
        if not isinstance(raw, list):
            return []
        out = []
        for q in raw[:MAX_QUESTIONS]:
            if not isinstance(q, dict):
                continue
            field = _nonempty_str(q.get("field"), 40)
            text = _nonempty_str(q.get("text"), 200)
            if field is None or text is None:
                continue
            out.append({"field": field, "text": text})
        return out

    @staticmethod
    def _clean_label(raw: Any) -> dict:
        label = {
            "product": None,
            "net_content_text": None,
            "dates": [],
            "storage_text": None,
            "ingredients_text": None,
        }
        if not isinstance(raw, dict):
            return label
        label["product"] = _nonempty_str(raw.get("product"), 60)
        label["net_content_text"] = _nonempty_str(raw.get("net_content_text"), 60)
        label["storage_text"] = _nonempty_str(raw.get("storage_text"), 60)
        label["ingredients_text"] = _nonempty_str(raw.get("ingredients_text"), 120)
        dates_raw = raw.get("dates")
        if isinstance(dates_raw, list):
            dates = []
            for d in dates_raw[:10]:
                if not isinstance(d, dict):
                    continue
                kind = d.get("kind")
                dates.append(
                    {
                        "raw": _nonempty_str(d.get("raw"), 60) or "",
                        "kind": kind if kind in ALLOWED_DATE_KIND else "unknown",
                        "date": _nonempty_str(d.get("date"), 32),
                    }
                )
            label["dates"] = dates
        return label

    @staticmethod
    def _clean_observation(obs: Any, index: int) -> Optional[dict]:
        if not isinstance(obs, dict):
            return None
        ref = _nonempty_str(obs.get("candidate_ref"), 40) or f"o{index}"
        name = _nonempty_str(obs.get("name"), 40)  # 可空：模糊标签写未知
        clarity = obs.get("clarity")
        clarity = clarity if clarity in ALLOWED_CLARITY else "unclear"
        screening = obs.get("screening")
        screening = screening if screening in ALLOWED_SCREENING else "needs_review"
        vq_raw = obs.get("visible_quantity")
        qty = None
        unit = None
        basis = None
        if isinstance(vq_raw, dict):
            v = _finite_number(vq_raw.get("value"))
            u = _nonempty_str(vq_raw.get("unit"), 40)
            if v is not None and v > 0 and u:
                qty = v
                unit = u
                basis = _nonempty_str(vq_raw.get("basis"), 120)
        return {
            "candidate_ref": ref,
            "image_id": _nonempty_str(obs.get("image_id"), 20) or "img1",
            "location": _nonempty_str(obs.get("location"), 60) or "",
            "name": name,  # None = 名称未知，前端显示占位
            "alternatives": [
                a for a in (obs.get("alternatives") or []) if isinstance(a, str)
            ][:5],
            "clarity": clarity,
            "qty": qty,  # None = 数量未知，用户必填
            "unit": unit,
            "basis": basis,
            "label": EvidenceOfficer._clean_label(obs.get("label")),
            "screening": screening,
            "visible_evidence": _nonempty_str(obs.get("visible_evidence"), 200) or "",
            "questions": EvidenceOfficer._clean_questions(obs.get("questions")),
        }

    @classmethod
    def to_draft(cls, biz: dict) -> dict:
        """证物官业务体 → 草稿结构 {status, items[], limitations, duplicates}。

        items 全部 state=review：识别只是线索，资格由人工确认决定。
        """
        status = biz.get("status")
        if status not in ALLOWED_STATUS:
            raise _eerr(f"status 非法: {status!r}")
        observations = biz.get("observations")
        if status == "no_evidence":
            if observations:
                raise _eerr("no_evidence 但 observations 非空")
            observations = []
        if not isinstance(observations, list):
            raise _eerr("observations 非法")

        items: List[dict] = []
        for i, obs in enumerate(observations[:MAX_OBSERVATIONS], start=1):
            cleaned = cls._clean_observation(obs, i)
            if cleaned is not None:
                items.append(cleaned)

        duplicates = []
        dup_raw = biz.get("possible_duplicates")
        if isinstance(dup_raw, list):
            for d in dup_raw[:10]:
                if not isinstance(d, dict):
                    continue
                refs = [r for r in (d.get("candidate_refs") or []) if isinstance(r, str)][:6]
                reason = _nonempty_str(d.get("reason"), 120) or ""
                if refs:
                    duplicates.append({"candidate_refs": refs, "reason": reason})

        limitations = []
        lim_raw = biz.get("limitations")
        if isinstance(lim_raw, list):
            limitations = [
                l for l in (_nonempty_str(x, 120) for x in lim_raw[:MAX_LIMITATIONS]) if l
            ]

        return {
            "status": status,
            "items": items,
            "limitations": limitations,
            "duplicates": duplicates,
        }

    # ------------------------------------------------------------------
    # 对外入口
    # ------------------------------------------------------------------

    def inspect(self, image_refs: List[str], note: str = "") -> dict:
        """调用视觉工作流并返回草稿。image_refs 为平台可访问的短期授权 URL。"""
        if not image_refs:
            raise _eerr("缺少图片引用")
        for ref in image_refs[:5]:
            if not ref.startswith("https://"):
                raise _eerr("图片引用必须是 https URL")
        data = self._post(self._build_query_text(image_refs, note), image_refs[:5])
        return self.to_draft(data)
