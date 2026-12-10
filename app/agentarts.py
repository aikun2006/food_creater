"""agentarts 云端工作流适配器（Python 标准库 HTTPS）。

契约（已核实）：
- POST {WORKFLOW_URL}（项目配置的完整 https URL），Bearer key，
  必填头 x-hw-agentarts-session-id（uuid hex）。
- body JSON：{"inputs": {"case_json": "<JSON 字符串>", "query": "<可读清单文本>"}}。
  case_json 内仅带用户确认 usable 食材的 id/name/qty/unit 四字段；
  query 供工作流各角色模板 {{query}} 使用（五角色工作流只读 query）。
- 响应：HTTP 200；业务体为根 JSON，或 'output'/'result_json'/
  'outputs.result_json'/'outputs.response_content' 等包装（字符串 JSON 严格解码）。
- 业务体两种形态均支持：
  ① 旧版 {"proposal": {...}, "audit": {...}}
  ② 新版主持人平铺结构 {"status": "...", "title": "...", ..., "audit": {...},
     "events": [{"round","agent","text"}], "risks": [{"risk","remedy"}]}

安全：证书校验（默认验证）、120s 超时、响应体上限、不跟随重定向、
无自动重试。密钥与上游原文不入日志/异常详情。
业务校验失败/未识别体/HTTP 异常 -> AgentArtsError。
"""

from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple

MAX_BODY_BYTES = 4 * 1024 * 1024  # 4 MiB（流式响应约 0.5MB/次）
TIMEOUT_SECONDS = 120
MAX_NAME_LEN = 40
MAX_STEP_TEXT = 200
MAX_STEPS = 20
MAX_USED_ITEMS = 50
MINUTES_MIN, MINUTES_MAX = 1, 480
SERVINGS_MIN, SERVINGS_MAX = 1, 20
ALLOWED_STATUS = ("ready", "insufficient", "needs_review")
ALLOWED_AUDIT = ("pass", "reject")
ALLOWED_UNITS_LIMIT = 40  # 单位字符串长度上限

NOTE_BASE = "基础调味料（盐、油、酱油）按厨房常备假定，不计入采购；用量为云端工作流给出的计划值。"


class AgentArtsError(RuntimeError):
    """云端规划失败（配置/网络/契约校验）。详情不含密钥与上游原文。"""


def _err(msg: str) -> AgentArtsError:
    return AgentArtsError(f"agentarts: {msg}")


def _finite_number(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _nonempty_str(v: Any, limit: int) -> Optional[str]:
    if not isinstance(v, str):
        return None
    s = v.strip()
    if not s or len(s) > limit:
        return None
    return s


class AgentArtsPlanner:
    # 拒绝跟随 30x：默认处理器会把 Authorization 复制到重定向目标，
    # 造成凭据跨域转发。opener 只装 _NoRedirect，其余处理器走默认。
    _opener = None  # 类级缓存；urllib 的默认 opener 是进程级全局，同样只建一次

    def __init__(
        self,
        url: str,
        api_key: str,
        auth_header: str = "Authorization",
        auth_prefix: Optional[str] = None,
    ):
        from urllib.parse import urlsplit

        try:
            endpoint = urlsplit(url)
            parts = endpoint.path.split("/")
            valid = (
                endpoint.scheme == "https"
                and endpoint.hostname
                and endpoint.username is None
                and endpoint.password is None
                and not endpoint.fragment
                and len(parts) == 4
                and parts[1] == "runtimes"
                and bool(parts[2])
                and parts[3] == "invocations"
            )
        except ValueError:
            valid = False
        if not valid:
            raise _err("请配置 AgentArts 发布后的 HTTPS 调用地址")
        if not api_key or any(char in api_key for char in "\r\n"):
            raise _err("缺少有效的 AGENTARTS_API_KEY")
        self._url = url
        self._api_key = api_key
        # 部署时入站认证的 Header 键名与值前缀：
        # 默认 Authorization: Bearer <key>；若部署选了 API Key 并自定义键名，可用环境变量覆盖
        self._auth_header = (auth_header or "Authorization").strip() or "Authorization"
        if auth_prefix is None:
            auth_prefix = "Bearer " if self._auth_header.lower() == "authorization" else ""
        self._auth_prefix = auth_prefix
        if AgentArtsPlanner._opener is None:
            AgentArtsPlanner._opener = urllib.request.build_opener(_NoRedirect)

    @classmethod
    def from_env(cls) -> "AgentArtsPlanner":
        url = os.environ.get("AGENTARTS_WORKFLOW_URL", "").strip()
        key = os.environ.get("AGENTARTS_API_KEY", "").strip()
        header = os.environ.get("AGENTARTS_AUTH_HEADER", "").strip() or "Authorization"
        prefix_env = os.environ.get("AGENTARTS_AUTH_PREFIX")
        return cls(url, key, auth_header=header, auth_prefix=prefix_env)

    # ------------------------------------------------------------------
    # 请求构造
    # ------------------------------------------------------------------

    def _build_case_json(self, items: List[dict]) -> str:
        payload: List[dict] = []
        for it in items:
            if it.get("state") != "usable":
                continue
            iid = _nonempty_str(it.get("id"), 64)
            name = _nonempty_str(it.get("name"), MAX_NAME_LEN)
            qty = _finite_number(it.get("qty"))
            unit = _nonempty_str(it.get("unit"), ALLOWED_UNITS_LIMIT)
            if iid is None or name is None or qty is None or qty <= 0 or unit is None:
                raise _err("usable 食材缺少合法的 id/name/qty/unit")
            item: Dict[str, Any] = {"id": iid, "name": name, "qty": qty, "unit": unit}
            exp = _nonempty_str(it.get("expiry"), 32)
            if exp:
                item["expiry"] = exp
            if it.get("rice_storage") == "verified":
                item["rice_storage"] = "verified"
            payload.append(item)
        return json.dumps({"items": payload}, ensure_ascii=False)

    @staticmethod
    def _build_query_text(items: List[dict]) -> str:
        """五角色工作流的模板都读 {{query}}，这里把清单转成可读文本。"""
        lines = ["可用食材清单（编号 / 名称 / 数量 / 单位）："]
        for it in items:
            line = f"- id={it['id']} 名称={it['name']} 数量={it['qty']} 单位={it['unit']}"
            if it.get("expiry"):
                line += f" 保质日期={it['expiry']}"
            if it.get("rice_storage") == "verified":
                line += " 熟饭保存情况=用户已核实符合安全保存条件"
            lines.append(line)
        return "\n".join(lines)

    def _post(self, case_json: str, query_text: str) -> dict:
        return self._request(case_json, query_text)

    def _request(self, case_json: str, query_text: str) -> dict:
        # 新版工作流开始节点新增必填全局变量 image_refs（图片引用），
        # 网页当前不做图像识别，传空字符串即可满足校验；工作流未声明时多余字段会被忽略。
        inputs: Dict[str, Any] = {"case_json": case_json, "image_refs": ""}
        if query_text:
            inputs["query"] = query_text
        body = json.dumps({"inputs": inputs}, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "x-hw-agentarts-session-id": uuid.uuid4().hex,
        }
        headers[self._auth_header] = self._auth_prefix + self._api_key
        req = urllib.request.Request(
            self._url,
            data=body,
            method="POST",
            headers=headers,
        )
        try:
            with self._opener.open(
                req, timeout=TIMEOUT_SECONDS
            ) as resp:
                if getattr(resp, "status", 200) != 200:
                    raise _err(f"云端返回非 200 状态: {resp.status}")
                ctype = str(resp.headers.get("Content-Type") or "").lower()
                length = resp.headers.get("Content-Length")
                if length and int(length) > MAX_BODY_BYTES:
                    raise _err("响应体超过上限")
                raw = resp.read(MAX_BODY_BYTES + 1)
                if len(raw) > MAX_BODY_BYTES:
                    raise _err("响应体超过上限")
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 401:
                raise _err(
                    "HTTP 调用失败: 401（鉴权失败：检查部署时的入站身份认证方式；"
                    "IAM 认证不能用 API Key 调用，需重新部署选 API Key 认证）"
                ) from None
            raise _err(f"HTTP 调用失败: {e.code}") from None
        except urllib.error.URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise TimeoutError("AgentArts 会诊超时") from None
            raise _err("暂时连不上 AgentArts") from None
        except TimeoutError:
            raise TimeoutError("AgentArts 会诊超时") from None
        except AgentArtsError:
            raise
        except Exception as e:
            raise _err(f"调用失败: {type(e).__name__}") from None
        return self._decode_response(raw.decode("utf-8", errors="replace"), ctype)

    # ------------------------------------------------------------------
    # 响应解包与业务校验
    # ------------------------------------------------------------------

    @staticmethod
    def _collect_text(obj: Any) -> str:
        """从流式分块里收集文本：兼容 OpenAI 风格的 choices[].delta.content。"""
        out: List[str] = []

        def walk(o: Any) -> None:
            if isinstance(o, dict):
                for k, v in o.items():
                    if k in ("content", "answer", "output", "text", "response", "result"):
                        if isinstance(v, str):
                            out.append(v)
                        else:
                            walk(v)
                    elif isinstance(v, (dict, list)):
                        walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)

        walk(obj)
        return "".join(out)

    @staticmethod
    def _parse_stream(text: str) -> dict:
        """解析 SSE / JSONL 流式响应，返回可交给 _unwrap 的包装对象。

        真实格式（已实测）：event=workflow_finished 的 data.outputs.responseContent
        中携带主持人最终 JSON；失败时 event=error 携带 error_msg。
        """
        payloads: List[str] = []
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith("data:"):
                payload = s[5:].strip()
                if payload and payload not in ("[DONE]", "null"):
                    payloads.append(payload)
            elif s.startswith("{"):
                payloads.append(s)
        if not payloads:
            return {"_stream_text": text}
        error_msg: Optional[str] = None
        for p in payloads:
            try:
                obj = json.loads(p)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            event = obj.get("event")
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            if event == "error":
                msg = (
                    _nonempty_str(data.get("error_msg"), 120)
                    or _nonempty_str(data.get("message"), 120)
                )
                if not msg:
                    code = data.get("code")
                    if isinstance(code, int):
                        msg = f"错误码 {code}"
                if msg and error_msg is None:
                    error_msg = msg
                continue
            if event == "workflow_finished":
                outs = data.get("outputs") if isinstance(data.get("outputs"), dict) else {}
                rc = (
                    outs.get("responseContent")
                    or outs.get("result_json")
                    or data.get("responseContent")
                )
                if isinstance(rc, dict):
                    return rc
                if isinstance(rc, str) and rc.strip():
                    return {"_stream_text": rc}
            if AgentArtsPlanner._is_business(obj):
                return obj
        # 增量流：拼接各分块文本（已实测 message.data.text 为增量内容）
        chunks: List[str] = []
        for p in payloads:
            try:
                obj = json.loads(p)
            except ValueError:
                chunks.append(p)
                continue
            chunks.append(AgentArtsPlanner._collect_text(obj))
        joined = "".join(chunks).strip()
        if joined:
            return {"_stream_text": joined}
        if error_msg:
            raise _err(f"工作流执行失败: {error_msg}")
        return {"_stream_text": text}

    def _decode_response(self, text: str, ctype: str) -> dict:
        head = text.lstrip()
        if "text/event-stream" in ctype or head.startswith(("data:", "event:")):
            return self._parse_stream(text)
        try:
            data = json.loads(text)
        except ValueError:
            if head.startswith("{") and "\n" in text:
                # 无 data: 前缀的 JSONL 逐行格式
                return self._parse_stream(
                    "\n".join("data: " + ln for ln in text.splitlines() if ln.strip())
                )
            raise _err("响应不是合法 JSON") from None
        if not isinstance(data, dict):
            raise _err("响应 JSON 根不是对象")
        return data

    @staticmethod
    def _is_business(c: Any) -> bool:
        """旧版有 proposal；新版主持人平铺结构同时有 status 与 audit。"""
        if not isinstance(c, dict):
            return False
        return "proposal" in c or ("status" in c and "audit" in c)

    @staticmethod
    def _extract_json(text: str) -> Optional[dict]:
        """从模型输出里提取 JSON 对象：兼容 ```json 围栏与前后夹杂说明文字。"""
        s = text.strip()
        if s.startswith("```"):
            s = "\n".join(
                ln for ln in s.splitlines() if not ln.strip().startswith("```")
            ).strip()
        try:
            v = json.loads(s)
            return v if isinstance(v, dict) else None
        except ValueError:
            pass
        start = s.find("{")
        if start < 0:
            return None
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(s)):
            ch = s[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            v = json.loads(s[start : i + 1])
                            return v if isinstance(v, dict) else None
                        except ValueError:
                            return None
        return None

    @staticmethod
    def _unwrap(data: dict) -> dict:
        # 广度优先遍历响应：根、output/result_json/response_content/outputs.* 等
        # 任意层级的包装都能找到业务体（兼容未知包装与字符串嵌套）。
        seen: set = set()
        queue: List[Any] = [data]
        while queue and len(seen) < 200:
            cur = queue.pop(0)
            if isinstance(cur, (dict, list, str)) and id(cur) in seen:
                continue
            if isinstance(cur, (dict, list, str)):
                seen.add(id(cur))
            if isinstance(cur, dict):
                if AgentArtsPlanner._is_business(cur):
                    return cur
                # 平台/主持人返回结构化错误时直接上抛，避免误判为未识别
                err_obj = cur.get("error")
                if isinstance(err_obj, dict):
                    emsg = _nonempty_str(err_obj.get("message"), 120) or _nonempty_str(err_obj.get("code"), 40)
                    if emsg:
                        raise _err(f"工作流返回错误: {emsg}")
                queue.extend(cur.values())
            elif isinstance(cur, list):
                queue.extend(cur)
            elif isinstance(cur, str) and cur.strip() and len(cur) <= 200_000:
                inner = AgentArtsPlanner._extract_json(cur)
                if AgentArtsPlanner._is_business(inner):
                    return inner
                if isinstance(inner, dict):
                    queue.append(inner)
        raise _err("未识别的响应体结构")

    @staticmethod
    def _collect_events(raw: Any) -> List[dict]:
        """把主持人输出的 events 转成前端事件；非法项丢弃，不做猜测。"""
        if not isinstance(raw, list):
            return []
        events: List[dict] = []
        for ev in raw[:30]:
            if not isinstance(ev, dict):
                continue
            agent = _nonempty_str(ev.get("agent"), 20)
            text = _nonempty_str(ev.get("text"), 200)
            if agent is None or text is None:
                continue
            rnd = ev.get("round")
            rnum = rnd if isinstance(rnd, int) and not isinstance(rnd, bool) and 1 <= rnd <= 9 else 1
            events.append({"type": "agent_speak", "round": rnum, "agent": agent, "text": text})
        return events

    @staticmethod
    def _collect_issues(raw: Any) -> List[dict]:
        """B 阶段结构化问题项：{code, item_ids, detail, rule_ids}。"""
        if not isinstance(raw, list):
            return []
        issues: List[dict] = []
        for it in raw[:20]:
            if not isinstance(it, dict):
                continue
            code = _nonempty_str(it.get("code"), 40)
            detail = _nonempty_str(it.get("detail"), 200)
            if code is None and detail is None:
                continue
            item_ids = [i for i in (it.get("item_ids") or []) if isinstance(i, str)][:20]
            rule_ids = [r for r in (it.get("rule_ids") or []) if isinstance(r, str)][:20]
            issues.append({"code": code or "", "item_ids": item_ids, "detail": detail or "", "rule_ids": rule_ids})
        return issues

    @staticmethod
    def _collect_risks(raw: Any) -> List[dict]:
        """红队风险项（可选）：{risk, remedy}。"""
        if not isinstance(raw, list):
            return []
        risks: List[dict] = []
        for r in raw[:10]:
            if not isinstance(r, dict):
                continue
            risk = _nonempty_str(r.get("risk"), 120)
            if risk is None:
                continue
            remedy = (
                _nonempty_str(r.get("remedy"), 200)
                or _nonempty_str(r.get("fix"), 200)
                or _nonempty_str(r.get("alternative"), 200)
                or ""
            )
            risks.append({"risk": risk, "remedy": remedy})
        return risks

    @staticmethod
    def _sanitize_dish(dish: Any, stock: dict[tuple[str, str], dict]) -> Optional[dict]:
        """多菜候选：与主菜同规格校验，任一硬违规整道丢弃（不降级、不修补）。

        与主菜 _validate_business 的 ready 分支同一套规则：
        用料 ID 在库存内、单位一致、不超量、ID 唯一；步骤字段与分钟合法。
        差异仅在于失败处理：主菜失败抛错（整个响应不可信），
        候选失败丢弃该道（推荐菜仍可用，用户少一个选项而不是拿到坏选项）。
        """
        if not isinstance(dish, dict):
            return None
        title = _nonempty_str(dish.get("title"), MAX_NAME_LEN)
        if title is None:
            return None
        duration = _finite_number(dish.get("duration_min"))
        servings = _finite_number(dish.get("servings"))
        if (
            duration is None
            or not duration.is_integer()
            or not (MINUTES_MIN <= duration <= MINUTES_MAX)
        ):
            return None
        if (
            servings is None
            or not servings.is_integer()
            or not (SERVINGS_MIN <= servings <= SERVINGS_MAX)
        ):
            return None

        used_raw = dish.get("used_items")
        if not isinstance(used_raw, list) or not (1 <= len(used_raw) <= MAX_USED_ITEMS):
            return None
        used: List[dict] = []
        seen_ids = set()
        for u in used_raw:
            if not isinstance(u, dict):
                return None
            iid = _nonempty_str(u.get("id"), 64)
            qty = _finite_number(u.get("qty"))
            unit = _nonempty_str(u.get("unit"), ALLOWED_UNITS_LIMIT)
            if iid is None or qty is None or qty <= 0 or unit is None:
                return None
            if iid in seen_ids:
                return None  # 候选内 ID 重复，与主菜同规格拒绝
            seen_ids.add(iid)
            key = (iid, unit)
            if key not in stock:
                return None  # 不在确认清单
            if qty > stock[key]["qty"]:
                return None  # 超库存
            used.append({"id": iid, "name": stock[key]["name"], "qty": qty, "unit": unit})

        steps_raw = dish.get("steps")
        if not isinstance(steps_raw, list) or not (1 <= len(steps_raw) <= MAX_STEPS):
            return None
        steps: List[dict] = []
        for i, s in enumerate(steps_raw):
            if not isinstance(s, dict):
                return None
            st = _nonempty_str(s.get("title"), 60)
            sd = _nonempty_str(s.get("detail"), MAX_STEP_TEXT)
            sm = _finite_number(s.get("minutes"))
            if st is None or sd is None or sm is None or not sm.is_integer() or not (
                1 <= sm <= MINUTES_MAX
            ):
                return None
            steps.append({"n": i + 1, "title": st, "detail": sd, "minutes": int(sm)})

        risks = AgentArtsPlanner._collect_risks(dish.get("risks"))
        out = {
            "title": title,
            "duration_min": int(duration),
            "servings": int(servings),
            "used_items": used,
            "steps": steps,
        }
        if risks:
            out["risks"] = risks
        # 创新菜元数据（可选）：kind/innovation 透传，字段非法则丢弃元数据保留菜谱
        kind = dish.get("kind")
        if isinstance(kind, str) and kind in ("classic", "creative"):
            out["kind"] = kind
        innovation = dish.get("innovation")
        if isinstance(innovation, dict):
            techniques = [t for t in (innovation.get("techniques") or []) if isinstance(t, str)][:4]
            method = _nonempty_str(innovation.get("method"), 200)
            effect = _nonempty_str(innovation.get("effect"), 200)
            if techniques and method:
                inv: Dict[str, Any] = {"techniques": techniques, "method": method}
                if effect:
                    inv["effect"] = effect
                out["innovation"] = inv
        return out

    @staticmethod
    def _validate_business(biz: dict, stock: dict[tuple[str, str], dict]) -> Tuple[dict, str, List[dict]]:
        # 兼容两种业务体：旧版 {"proposal": {...}, "audit": {...}} 与
        # 新版主持人平铺结构（顶层 status/title/.../audit/events）。
        dishes_raw = biz.get("dishes") if isinstance(biz.get("dishes"), list) else None
        if isinstance(biz.get("proposal"), dict):
            proposal = biz["proposal"]
        elif dishes_raw:
            proposal = dishes_raw[0]
        else:
            proposal = biz
        audit = biz.get("audit")
        if not isinstance(proposal, dict) or not isinstance(audit, dict):
            raise _err("缺少 proposal/audit 对象")

        reason = _nonempty_str(audit.get("reason"), 300) or ""
        if audit.get("status") not in ALLOWED_AUDIT:
            raise _err("audit.status 非法")

        # 版本差异：新版本主持人可能省略 status（实测），此时按 ready 处理；
        # 真正不足由 audit.status=reject 分支兜底。
        status = proposal.get("status") or biz.get("status") or "ready"
        if status not in ALLOWED_STATUS:
            raise _err("proposal.status 非法")

        events = AgentArtsPlanner._collect_events(biz.get("events"))

        if status == "needs_review":
            issues = AgentArtsPlanner._collect_issues(proposal.get("issues") or biz.get("issues"))
            reason_text = reason or "需要补充信息后才能出计划"
            return {
                "status": "insufficient",
                "title": "需要补充信息",
                "duration_min": None,
                "servings": None,
                "purchase_count": 0,
                "used_items": [],
                "steps": [],
                "note": reason_text + NOTE_BASE,
                "needs_review": True,
                "issues": issues,
            }, reason_text, events

        if status == "insufficient":
            return {
                "status": "insufficient",
                "title": "食材不足",
                "duration_min": None,
                "servings": None,
                "purchase_count": 0,
                "used_items": [],
                "steps": [],
                "note": "云端判定当前食材不足，未假定缺失食材。" + NOTE_BASE,
            }, reason or "云端判定食材不足", events

        # status == ready：audit 必须真实 pass
        if audit.get("status") != "pass":
            # audit reject -> 空计划不足
            return {
                "status": "insufficient",
                "title": "食材不足",
                "duration_min": None,
                "servings": None,
                "purchase_count": 0,
                "used_items": [],
                "steps": [],
                "note": "云端审计未通过，不产出计划。" + NOTE_BASE,
            }, reason or "云端审计未通过", events

        title = _nonempty_str(proposal.get("title"), MAX_NAME_LEN)
        if title is None:
            raise _err("菜名非法")
        duration = _finite_number(proposal.get("duration_min"))
        servings = _finite_number(proposal.get("servings"))
        if (
            duration is None
            or not duration.is_integer()
            or not (MINUTES_MIN <= duration <= MINUTES_MAX)
        ):
            raise _err("用时非法")
        if (
            servings is None
            or not servings.is_integer()
            or not (SERVINGS_MIN <= servings <= SERVINGS_MAX)
        ):
            raise _err("份数非法")

        used_raw = proposal.get("used_items")
        if not isinstance(used_raw, list) or not (1 <= len(used_raw) <= MAX_USED_ITEMS):
            raise _err("used_items 非法")
        used: List[dict] = []
        seen_ids = set()
        for u in used_raw:
            if not isinstance(u, dict):
                raise _err("used_items 项非法")
            iid = _nonempty_str(u.get("id"), 64)
            qty = _finite_number(u.get("qty"))
            unit = _nonempty_str(u.get("unit"), ALLOWED_UNITS_LIMIT)
            if iid is None or qty is None or qty <= 0 or unit is None:
                raise _err("用量字段非法")
            if iid in seen_ids:
                raise _err("used_items 含重复项")
            seen_ids.add(iid)
            key = (iid, unit)
            if key not in stock:
                raise _err("用量食材不在确认清单")
            if qty > stock[key]["qty"]:
                raise _err("用量超过库存")
            used.append({"id": iid, "name": stock[key]["name"], "qty": qty, "unit": unit})

        steps_raw = proposal.get("steps")
        if not isinstance(steps_raw, list) or not (1 <= len(steps_raw) <= MAX_STEPS):
            raise _err("步骤非法")
        steps: List[dict] = []
        for i, s in enumerate(steps_raw):
            if not isinstance(s, dict):
                raise _err("步骤项非法")
            st = _nonempty_str(s.get("title"), 60)
            sd = _nonempty_str(s.get("detail"), MAX_STEP_TEXT)
            sm = _finite_number(s.get("minutes"))
            if st is None or sd is None or sm is None or not sm.is_integer() or not (
                1 <= sm <= MINUTES_MAX
            ):
                raise _err("步骤字段非法")
            steps.append({"n": i + 1, "title": st, "detail": sd, "minutes": int(sm)})

        note = _nonempty_str(proposal.get("note"), 200) or NOTE_BASE
        # 已实测：risks 可能在外层，也可能在 proposal 内
        risks = AgentArtsPlanner._collect_risks(biz.get("risks") or proposal.get("risks"))
        verdict = {
            "status": "ready",
            "title": title,
            "duration_min": int(duration),
            "servings": int(servings),
            "purchase_count": 0,
            "used_items": used,
            "steps": steps,
            "note": note,
        }
        if risks:
            verdict["risks"] = risks
        if dishes_raw:
            sanitized = [
                d for d in (AgentArtsPlanner._sanitize_dish(x, stock) for x in dishes_raw[:5]) if d
            ]
            if sanitized:
                verdict["dishes"] = sanitized
        return verdict, "", events

    # ------------------------------------------------------------------
    # 对外入口
    # ------------------------------------------------------------------

    def plan(self, items: List[dict]) -> Tuple[dict, List[dict]]:
        usable = [it for it in items if it.get("state") == "usable"]
        if not usable:
            return {
                "status": "insufficient",
                "title": "食材不足",
                "duration_min": None,
                "servings": None,
                "purchase_count": None,
                "used_items": [],
                "steps": [],
                "note": "清单里没有确认可用的食材。换一组食材后再试。",
            }, []
        data = self._post(self._build_case_json(usable), self._build_query_text(usable))
        stock = {(it["id"], it["unit"]): it for it in usable}
        verdict, reason, wf_events = self._validate_business(self._unwrap(data), stock)

        # 工作流自带会诊记录（主持人 events）时优先使用，否则退回两条固定发言
        if wf_events:
            return verdict, wf_events

        chef = (
            f"按计划制作「{verdict['title']}」，用时约 {verdict['duration_min']} 分钟。"
            if verdict["status"] == "ready"
            else f"「{reason}」，本次不出菜谱。"
        )
        butler = (
            f"计划 {verdict['servings']} 人份，涉及 {len(verdict['used_items'])} 项食材。"
            if verdict["status"] == "ready"
            else "请人工补充食材后再试。"
        )
        events = [
            {"type": "agent_speak", "round": 1, "agent": "主厨", "text": chef, "source": "summary"},
            {"type": "agent_speak", "round": 2, "agent": "管家", "text": butler, "source": "summary"},
        ]
        return verdict, events


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

    def http_error_302(self, req, fp, code, msg, headers):
        fp.close()
        raise _err("云端返回重定向，已拒绝跟随")

    http_error_301 = http_error_303 = http_error_307 = http_error_302
