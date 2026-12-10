"""agentarts 适配器单元测试（不触网，urlopen 被打桩）。"""

from __future__ import annotations

import json
import unittest
import urllib.error
from unittest import mock

from app.agentarts import (
    AgentArtsError,
    AgentArtsPlanner,
    _NoRedirect,
)

URL = "https://workflow.example.com/runtimes/rt1/invocations"
KEY = "secret-key-123"

USABLE = [
    {"id": "i1", "name": "鸡蛋", "qty": 3, "unit": "个", "state": "usable", "expiry": None},
    {"id": "i2", "name": "番茄", "qty": 2, "unit": "个", "state": "usable", "expiry": None},
    {"id": "i3", "name": "坏菜", "qty": 1, "unit": "份", "state": "discard", "expiry": None},
]

GOOD_BIZ = {
    "proposal": {
        "status": "ready",
        "title": "番茄炒蛋",
        "duration_min": 12,
        "servings": 2,
        "used_items": [
            {"id": "i1", "qty": 2, "unit": "个"},
            {"id": "i2", "qty": 1, "unit": "个"},
        ],
        "steps": [
            {"title": "备料", "detail": "鸡蛋打散。", "minutes": 2},
        ],
    },
    "audit": {"status": "pass", "reason": "ok"},
}

# 新版五角色工作流：主持人平铺输出（含 events/risks），已与导出 JSON 对齐
FLAT_BIZ = {
    "status": "ready",
    "title": "番茄炒蛋",
    "duration_min": 12,
    "servings": 2,
    "used_items": [
        {"id": "i1", "qty": 2, "unit": "个"},
        {"id": "i2", "qty": 1, "unit": "个"},
    ],
    "steps": [
        {"title": "备料", "detail": "鸡蛋打散，番茄切块。", "minutes": 3},
    ],
    "risks": [{"risk": "糊锅", "remedy": "油热后转小火，20秒内翻动"}],
    "audit": {"status": "pass", "reason": "用量在库存内。"},
    "events": [
        {"round": 1, "agent": "证物官", "text": "核对了2项食材。"},
        {"round": 2, "agent": "主厨", "text": "做番茄炒蛋。"},
        {"round": 2, "agent": "军师", "text": "两步可以做完。"},
        {"round": 3, "agent": "管家", "text": "用量在库存内。"},
        {"round": 3, "agent": "红队", "text": "注意火候。"},
    ],
    "note": "零采购，常备调料不计。",
}

# 实测的真实返回（2026-11-30）：status 在外层、proposal 嵌套、risks 在 proposal 内
REAL_BIZ = {
    "status": "ready",
    "proposal": {
        "title": "番茄蛋炒饭",
        "duration_min": 15,
        "servings": 2,
        "used_items": [
            {"id": "i1", "qty": 3, "unit": "个"},
            {"id": "i2", "qty": 2, "unit": "个"},
        ],
        "steps": [{"title": "备料", "detail": "番茄切小块。", "minutes": 3}],
        "risks": [{"risk": "米饭结块", "remedy": "提前压散"}],
        "note": "零采购，常备调料不计。",
    },
    "audit": {"status": "pass", "reason": "均在库存内"},
    "events": [
        {"round": 1, "agent": "证物官", "text": "核对库存。"},
        {"round": 2, "agent": "营养师", "text": "建议少油少盐。"},
        {"round": 3, "agent": "主厨", "text": "做番茄蛋炒饭。"},
        {"round": 4, "agent": "管家", "text": "用量在库存内。"},
        {"round": 5, "agent": "红队", "text": "注意米饭结块。"},
    ],
    "note": "最终采用红队修正版。",
}


def fake_urlopen(payload, status=200, headers=None, redirect=False):
    raw = json.dumps(payload).encode("utf-8") if not isinstance(payload, (bytes, str)) or isinstance(payload, dict) else payload

    class R:
        def __init__(self):
            self.status = status
            self.headers = headers or {}

        def read(self, n=-1):
            return raw if isinstance(raw, bytes) else raw.encode("utf-8")

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    return R()


def make_planner():
    return AgentArtsPlanner(URL, KEY)


class RequestTests(unittest.TestCase):
    def test_headers_and_body_contract(self):
        captured = {}

        def handler(req, timeout=None):
            captured["req"] = req
            return fake_urlopen({"output": json.dumps(GOOD_BIZ, ensure_ascii=False)})

        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.side_effect = handler
            verdict, events = make_planner().plan(USABLE)

        req = captured["req"]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, URL)
        self.assertEqual(req.get_header("Authorization"), "Bearer " + KEY)
        self.assertTrue(req.get_header("X-hw-agentarts-session-id"))
        self.assertEqual(len(req.get_header("X-hw-agentarts-session-id")), 32)
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(set(body), {"inputs"})
        case_json = json.loads(body["inputs"]["case_json"])
        ids = [it["id"] for it in case_json["items"]]
        self.assertEqual(ids, ["i1", "i2"])  # discard 不穿透
        for it in case_json["items"]:
            self.assertEqual(set(it), {"id", "name", "qty", "unit"})

    def test_verified_rice_context_is_sent_to_the_workflow(self):
        rice = {"id": "rice", "name": "隔夜米饭", "qty": 300, "unit": "克", "state": "usable",
                "rice_storage": "verified"}
        with mock.patch.object(AgentArtsPlanner, "_post", return_value=GOOD_BIZ) as post:
            make_planner().plan([*USABLE, rice])
        case_json, query = post.call_args.args
        self.assertEqual(json.loads(case_json)["items"][-1]["rice_storage"], "verified")
        self.assertIn("熟饭保存情况=用户已核实符合安全保存条件", query)

    def test_custom_auth_header(self):
        captured = {}

        def handler(req, timeout=None):
            captured["req"] = req
            return fake_urlopen({"output": json.dumps(FLAT_BIZ, ensure_ascii=False)})

        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.side_effect = handler
            AgentArtsPlanner(URL, KEY, auth_header="X-Api-Key", auth_prefix="").plan(USABLE)
        self.assertEqual(captured["req"].get_header("X-api-key"), KEY)

    def test_verdict_structure(self):
        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.return_value = fake_urlopen({"output": json.dumps(GOOD_BIZ)})
            verdict, events = make_planner().plan(USABLE)
        self.assertEqual(verdict["status"], "ready")
        self.assertEqual(verdict["purchase_count"], 0)
        self.assertEqual(verdict["used_items"][0]["name"], "鸡蛋")
        self.assertEqual([e["agent"] for e in events], ["主厨", "管家"])
        for e in events:
            self.assertEqual(e["type"], "agent_speak")
            self.assertEqual(e["source"], "summary")
            self.assertLess(len(e["text"]), 80)

    def test_wrapped_result_json(self):
        wrapped = {"result_json": json.dumps(GOOD_BIZ)}
        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.return_value = fake_urlopen(wrapped)
            verdict, _ = make_planner().plan(USABLE)
        self.assertEqual(verdict["status"], "ready")


class SecurityTests(unittest.TestCase):
    def test_http_url_rejected(self):
        with self.assertRaises(AgentArtsError):
            AgentArtsPlanner("http://x.example.com", KEY)
        with self.assertRaises(AgentArtsError):
            AgentArtsPlanner("", KEY)

    def test_no_redirect_followed(self):
        h = _NoRedirect()
        self.assertIsNone(h.redirect_request(None, None, 302, "x", {}, "https://evil/"))

    def test_real_opener_rejects_redirect_without_forwarding(self):
        """集成：真实 opener 收到 302 时拒绝跟随，凭据不被转发到目标。

        用本地 http.server 模拟 302 目标；opener 对 https URL 的请求
        会在 TLS 握手前失败，因此直接验证 http_error_302 分支：
        构造带 Location 的 302 响应交给 opener 的错误处理器。
        """
        from app.agentarts import AgentArtsPlanner as AP

        # opener 已在 Planner 构造时装配 _NoRedirect
        planner = AgentArtsPlanner(URL, KEY)
        opener = planner._opener
        self.assertIsNotNone(opener)
        # 找到链中的 _NoRedirect 处理器
        handlers = [h for h in opener.handlers if isinstance(h, _NoRedirect)]
        self.assertTrue(handlers, "opener 未装配 _NoRedirect")

        # 直接走 http_error_302 分支（不发网络请求）
        import io as _io

        class _Resp:
            def __init__(self):
                self.status = 302
                self.headers = {"Location": "https://evil.example.com/steal"}
                self.closed = False

            def close(self):
                self.closed = True

        resp = _Resp()
        req = urllib.request.Request(
            URL,
            data=b"{}",
            method="POST",
            headers={"Authorization": "Bearer " + KEY},
        )
        with self.assertRaises(AgentArtsError) as cm:
            handlers[0].http_error_302(req, resp, 302, "Found", resp.headers)
        self.assertIn("重定向", str(cm.exception))
        self.assertTrue(resp.closed, "302 响应体应被关闭")
        # 凭据只存在于原请求，未生成任何指向 evil 的新请求
        self.assertEqual(req.full_url, URL)

    def test_no_secret_or_upstream_leak_in_errors(self):
        bad = {"proposal": {"status": "ready", "title": "x" * 500}, "audit": {"status": "pass"}}
        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.return_value = fake_urlopen(bad)
            with self.assertRaises(AgentArtsError) as cm:
                make_planner().plan(USABLE)
        msg = str(cm.exception)
        self.assertNotIn(KEY, msg)
        self.assertNotIn("xxxxx", msg)
        self.assertNotIn("secret", msg)

    def test_http_error_no_body_leak(self):
        import urllib.error

        def raiser(req, timeout=None):
            raise urllib.error.HTTPError(
                URL, 403, "denied with secret-key-123 inside", {}, None
            )

        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.side_effect = raiser
            with self.assertRaises(AgentArtsError) as cm:
                make_planner().plan(USABLE)
        msg = str(cm.exception)
        self.assertIn("403", msg)
        self.assertNotIn(KEY, msg)


class BusinessValidationTests(unittest.TestCase):
    def plan_with(self, biz):
        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.return_value = fake_urlopen({"output": json.dumps(biz)})
            return make_planner().plan(USABLE)

    def test_insufficient_gives_empty_plan(self):
        biz = {
            "proposal": {"status": "insufficient", "title": "x", "duration_min": 1,
                         "servings": 1, "used_items": [], "steps": []},
            "audit": {"status": "pass", "reason": "不够"},
        }
        verdict, events = self.plan_with(biz)
        self.assertEqual(verdict["status"], "insufficient")
        self.assertEqual(verdict["used_items"], [])
        self.assertEqual(verdict["steps"], [])
        self.assertEqual(verdict["purchase_count"], 0)
        self.assertTrue(events)

    def test_audit_reject_gives_empty_plan(self):
        biz = dict(GOOD_BIZ)
        biz["audit"] = {"status": "reject", "reason": "含过敏原风险"}
        verdict, _ = self.plan_with(biz)
        self.assertEqual(verdict["status"], "insufficient")
        self.assertEqual(verdict["used_items"], [])

    def test_audit_not_pass_blocks_ready(self):
        biz = dict(GOOD_BIZ)
        biz["audit"] = {"status": "pending", "reason": ""}
        with self.assertRaises(AgentArtsError):
            self.plan_with(biz)

    def test_overstock_rejected(self):
        biz = json.loads(json.dumps(GOOD_BIZ))
        biz["proposal"]["used_items"][0]["qty"] = 999
        with self.assertRaises(AgentArtsError):
            self.plan_with(biz)

    def test_unit_mismatch_rejected(self):
        biz = json.loads(json.dumps(GOOD_BIZ))
        biz["proposal"]["used_items"][0]["unit"] = "克"
        with self.assertRaises(AgentArtsError):
            self.plan_with(biz)

    def test_unknown_item_rejected(self):
        biz = json.loads(json.dumps(GOOD_BIZ))
        biz["proposal"]["used_items"][0]["id"] = "nope"
        with self.assertRaises(AgentArtsError):
            self.plan_with(biz)

    def test_duplicate_used_rejected(self):
        biz = json.loads(json.dumps(GOOD_BIZ))
        biz["proposal"]["used_items"].append({"id": "i1", "qty": 1, "unit": "个"})
        with self.assertRaises(AgentArtsError):
            self.plan_with(biz)

    def test_bad_steps_rejected(self):
        biz = json.loads(json.dumps(GOOD_BIZ))
        biz["proposal"]["steps"] = [{"title": "", "detail": "x", "minutes": 0}]
        with self.assertRaises(AgentArtsError):
            self.plan_with(biz)

    def test_unrecognized_body_rejected(self):
        with self.assertRaises(AgentArtsError):
            self.plan_with({"hello": "world"})
        with self.assertRaises(AgentArtsError):
            self.plan_with({"output": "not-json{{"})

    def test_non_object_root_rejected(self):
        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.return_value = fake_urlopen([1, 2])
            with self.assertRaises(AgentArtsError):
                make_planner().plan(USABLE)

    def test_zero_purchase_only_after_validation(self):
        verdict, _ = self.plan_with(GOOD_BIZ)
        self.assertEqual(verdict["purchase_count"], 0)
        self.assertIn("调味料", verdict["note"])


class FiveRoleContractTests(unittest.TestCase):
    """新版五角色工作流契约：主持人平铺输出 + query 入参 + events 透传。"""

    def plan_with(self, payload):
        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.return_value = fake_urlopen(payload)
            return make_planner().plan(USABLE)

    def test_flat_moderator_shape_ready(self):
        verdict, events = self.plan_with({"output": json.dumps(FLAT_BIZ, ensure_ascii=False)})
        self.assertEqual(verdict["status"], "ready")
        self.assertEqual(verdict["title"], "番茄炒蛋")
        self.assertEqual(verdict["duration_min"], 12)
        self.assertEqual([e["agent"] for e in events], ["证物官", "主厨", "军师", "管家", "红队"])
        for e in events:
            self.assertEqual(e["type"], "agent_speak")
        self.assertEqual(verdict["risks"][0]["risk"], "糊锅")
        self.assertIn("零采购", verdict["note"])

    def test_response_content_wrapper(self):
        payload = {"outputs": {"response_content": json.dumps(FLAT_BIZ, ensure_ascii=False)}}
        verdict, _ = self.plan_with(payload)
        self.assertEqual(verdict["status"], "ready")

    def test_flat_root_payload(self):
        verdict, _ = self.plan_with(FLAT_BIZ)
        self.assertEqual(verdict["status"], "ready")

    def test_flat_overstock_rejected(self):
        biz = json.loads(json.dumps(FLAT_BIZ))
        biz["used_items"][0]["qty"] = 999
        with self.assertRaises(AgentArtsError):
            self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})

    def test_flat_audit_reject_gives_insufficient(self):
        biz = json.loads(json.dumps(FLAT_BIZ))
        biz["audit"] = {"status": "reject", "reason": "鸡蛋不够"}
        verdict, _ = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        self.assertEqual(verdict["status"], "insufficient")
        self.assertEqual(verdict["used_items"], [])

    def test_flat_insufficient(self):
        biz = json.loads(json.dumps(FLAT_BIZ))
        biz["status"] = "insufficient"
        verdict, _ = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        self.assertEqual(verdict["status"], "insufficient")

    def test_query_input_included(self):
        captured = {}

        def handler(req, timeout=None):
            captured["req"] = req
            return fake_urlopen({"output": json.dumps(FLAT_BIZ, ensure_ascii=False)})

        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.side_effect = handler
            make_planner().plan(USABLE)
        body = json.loads(captured["req"].data.decode("utf-8"))
        self.assertIn("query", body["inputs"])
        self.assertIn("鸡蛋", body["inputs"]["query"])
        self.assertIn("id=i1", body["inputs"]["query"])
        # 新版工作流开始节点要求 image_refs 必须有值
        self.assertIn("image_refs", body["inputs"])
        self.assertEqual(body["inputs"]["image_refs"], "")

    def test_bad_events_are_skipped(self):
        biz = json.loads(json.dumps(FLAT_BIZ))
        biz["events"] = [
            {"round": 1, "agent": "证物官", "text": "ok"},
            {"round": 2, "agent": "", "text": "空角色"},
            {"round": 3, "agent": "主厨"},
        ]
        verdict, events = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        self.assertEqual([e["agent"] for e in events], ["证物官"])

    def test_fenced_json_output(self):
        fenced = "```json\n" + json.dumps(FLAT_BIZ, ensure_ascii=False) + "\n```"
        verdict, events = self.plan_with({"output": fenced})
        self.assertEqual(verdict["status"], "ready")
        self.assertEqual(len(events), 5)

    def test_text_wrapped_json_output(self):
        wrapped = "好的，会诊结果如下：\n" + json.dumps(FLAT_BIZ, ensure_ascii=False) + "\n请查收。"
        verdict, _ = self.plan_with({"output": wrapped})
        self.assertEqual(verdict["status"], "ready")

    def test_deep_nested_wrapper(self):
        payload = {"outputs": {"response_content": {"data": json.dumps(FLAT_BIZ, ensure_ascii=False)}}}
        verdict, _ = self.plan_with(payload)
        self.assertEqual(verdict["status"], "ready")

    def test_sse_delta_chunks(self):
        biz_text = json.dumps(FLAT_BIZ, ensure_ascii=False)
        cuts = [biz_text[:50], biz_text[50:140], biz_text[140:]]
        sse = "".join(
            "data: " + json.dumps({"choices": [{"delta": {"content": p}}]}, ensure_ascii=False) + "\n\n"
            for p in cuts
        ) + "data: [DONE]\n\n"
        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.return_value = fake_urlopen(sse, headers={"Content-Type": "text/event-stream"})
            verdict, events = make_planner().plan(USABLE)
        self.assertEqual(verdict["status"], "ready")
        self.assertEqual(len(events), 5)

    def test_sse_single_event_business(self):
        sse = "event: message\ndata: " + json.dumps(FLAT_BIZ, ensure_ascii=False) + "\n\n"
        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.return_value = fake_urlopen(sse, headers={"Content-Type": "text/event-stream"})
            verdict, _ = make_planner().plan(USABLE)
        self.assertEqual(verdict["status"], "ready")

    def test_http_400_fails_fast_without_retry(self):
        """400 直接失败：适配器无自动重试（历史 400-去query-重试已移除）。"""
        calls = []

        def handler(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            calls.append(body)
            if len(calls) == 1:
                raise urllib.error.HTTPError(URL, 400, "invalid input", {}, None)
            return fake_urlopen({"output": json.dumps(FLAT_BIZ, ensure_ascii=False)})

        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.side_effect = handler
            with self.assertRaises(AgentArtsError):
                make_planner().plan(USABLE)
        self.assertEqual(len(calls), 1)

    def test_real_runtime_structure(self):
        verdict, events = self.plan_with({"output": json.dumps(REAL_BIZ, ensure_ascii=False)})
        self.assertEqual(verdict["status"], "ready")
        self.assertEqual(verdict["title"], "番茄蛋炒饭")
        self.assertEqual(verdict["risks"][0]["risk"], "米饭结块")
        self.assertEqual([e["agent"] for e in events], ["证物官", "营养师", "主厨", "管家", "红队"])

    def test_workflow_finished_stream(self):
        inner = json.dumps(REAL_BIZ, ensure_ascii=False)
        finished = {
            "event": "workflow_finished",
            "data": {"status": {"code": 1}, "outputs": {"responseContent": inner}},
            "createdTime": 123,
        }
        sse = (
            "data: " + json.dumps({"event": "workflow_started", "data": {}}) + "\n\n"
            + "data: " + json.dumps({"event": "message", "data": {"text": "", "reasoning_content": "思考"}}, ensure_ascii=False) + "\n\n"
            + "data: " + json.dumps(finished, ensure_ascii=False) + "\n\n"
            + "data: " + json.dumps({"event": "end"}) + "\n\n"
        )
        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.return_value = fake_urlopen(sse, headers={"Content-Type": "text/event-stream"})
            verdict, events = make_planner().plan(USABLE)
        self.assertEqual(verdict["status"], "ready")
        self.assertEqual(len(events), 5)

    def test_expiry_forwarded_when_present(self):
        items = [dict(USABLE[0]), dict(USABLE[1])]
        items[0]["expiry"] = "2026-12-10"
        captured = {}

        def handler(req, timeout=None):
            captured["req"] = req
            return fake_urlopen({"output": json.dumps(GOOD_BIZ, ensure_ascii=False)})

        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.side_effect = handler
            make_planner().plan(items)
        body = json.loads(captured["req"].data.decode("utf-8"))
        case_json = json.loads(body["inputs"]["case_json"])
        self.assertEqual(case_json["items"][0]["expiry"], "2026-12-10")
        self.assertNotIn("expiry", case_json["items"][1])
        self.assertIn("保质日期=2026-12-10", body["inputs"]["query"])

    def test_structured_error_object_surfaced(self):
        payload = {"error": {"code": "INVALID_NODE_OUTPUT", "message": "会诊结果无法验证。"}}
        with self.assertRaises(AgentArtsError) as cm:
            self.plan_with({"output": json.dumps(payload, ensure_ascii=False)})
        self.assertIn("会诊结果无法验证", str(cm.exception))

    def test_multi_dish_output(self):
        biz = {
            "proposal": {"status": "ready", "title": "番茄蛋炒饭", "duration_min": 15, "servings": 2,
                "used_items": [{"id": "i1", "qty": 2, "unit": "个"}, {"id": "i2", "qty": 1, "unit": "个"}],
                "steps": [{"title": "备料", "detail": "切配。", "minutes": 3}]},
            "audit": {"status": "pass", "reason": "ok"},
            "events": [{"round": 1, "agent": "主厨", "text": "两个候选。"}],
            "dishes": [
                {"title": "番茄蛋炒饭", "duration_min": 15, "servings": 2,
                 "used_items": [{"id": "i1", "qty": 2, "unit": "个"}],
                 "steps": [{"title": "备料", "detail": "切配。", "minutes": 3}]},
                {"title": "番茄炒蛋", "duration_min": 12, "servings": 2,
                 "used_items": [{"id": "i2", "qty": 1, "unit": "个"}],
                 "steps": [{"title": "合炒", "detail": "翻炒。", "minutes": 3}]},
            ],
        }
        verdict, _ = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        self.assertEqual(verdict["status"], "ready")
        self.assertEqual(len(verdict["dishes"]), 2)
        self.assertEqual(verdict["dishes"][1]["title"], "番茄炒蛋")

    def _multi_dish_biz(self):
        return {
            "proposal": {"status": "ready", "title": "番茄蛋炒饭", "duration_min": 15, "servings": 2,
                "used_items": [{"id": "i1", "qty": 2, "unit": "个"}, {"id": "i2", "qty": 1, "unit": "个"}],
                "steps": [{"title": "备料", "detail": "切配。", "minutes": 3}]},
            "audit": {"status": "pass", "reason": "ok"},
            "events": [{"round": 1, "agent": "主厨", "text": "两个候选。"}],
            "dishes": [
                {"title": "番茄蛋炒饭", "duration_min": 15, "servings": 2,
                 "used_items": [{"id": "i1", "qty": 2, "unit": "个"}],
                 "steps": [{"title": "备料", "detail": "切配。", "minutes": 3}]},
                {"title": "番茄炒蛋", "duration_min": 12, "servings": 2,
                 "used_items": [{"id": "i2", "qty": 1, "unit": "个"}],
                 "steps": [{"title": "合炒", "detail": "翻炒。", "minutes": 3}]},
            ],
        }

    def test_dish_overstock_discards_whole_dish(self):
        """候选超库存：整道丢弃（同规格硬校验），推荐菜不受影响。"""
        biz = self._multi_dish_biz()
        biz["dishes"][1]["used_items"][0]["qty"] = 999  # i2 库存只有 2
        verdict, _ = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        self.assertEqual(verdict["status"], "ready")
        self.assertEqual(len(verdict["dishes"]), 1)
        self.assertEqual(verdict["dishes"][0]["title"], "番茄蛋炒饭")

    def test_dish_duplicate_id_discards(self):
        biz = self._multi_dish_biz()
        biz["dishes"][1]["used_items"].append({"id": "i2", "qty": 1, "unit": "个"})
        verdict, _ = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        self.assertEqual(len(verdict["dishes"]), 1)

    def test_dish_unknown_item_and_bad_step_discard(self):
        biz = self._multi_dish_biz()
        biz["dishes"][1]["used_items"][0]["id"] = "nope"  # 不在清单
        biz["dishes"][1]["steps"][0]["minutes"] = 0  # 非法分钟
        verdict, _ = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        self.assertEqual(len(verdict["dishes"]), 1)

    def test_dish_missing_duration_discards(self):
        """候选缺 duration_min：与主菜同规格，缺失即丢弃（不再降级为 None）。"""
        biz = self._multi_dish_biz()
        del biz["dishes"][1]["duration_min"]
        verdict, _ = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        self.assertEqual(len(verdict["dishes"]), 1)

    def test_dish_innovation_metadata_passed_through(self):
        """创新菜元数据（kind/innovation）合法时透传，非法时丢弃元数据保留菜谱。"""
        biz = self._multi_dish_biz()
        biz["dishes"][1]["kind"] = "creative"
        biz["dishes"][1]["innovation"] = {
            "techniques": ["炒番茄收汁", "蛋饼铺底定型"],
            "method": "第 3 步收汁，第 4 步铺进蛋饼中心。",
            "effect": "番茄集中在饼心。",
        }
        verdict, _ = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        d = verdict["dishes"][1]
        self.assertEqual(d["kind"], "creative")
        self.assertEqual(d["innovation"]["techniques"], ["炒番茄收汁", "蛋饼铺底定型"])
        # 非法 innovation（缺 method）：元数据丢弃，菜谱保留
        biz2 = self._multi_dish_biz()
        biz2["dishes"][1]["innovation"] = {"techniques": ["x"]}
        verdict2, _ = self.plan_with({"output": json.dumps(biz2, ensure_ascii=False)})
        self.assertNotIn("innovation", verdict2["dishes"][1])
        self.assertEqual(len(verdict2["dishes"]), 2)

    def test_dish_risks_kept_when_present(self):
        biz = self._multi_dish_biz()
        biz["dishes"][1]["risks"] = [{"risk": "糊锅", "remedy": "小火翻动"}]
        verdict, _ = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        self.assertEqual(verdict["dishes"][1]["risks"][0]["risk"], "糊锅")
        # 无 risks 的候选不带空数组（与主菜行为一致）
        self.assertNotIn("risks", verdict["dishes"][0])

    def test_needs_review_maps_to_insufficient_with_issues(self):
        biz = json.loads(json.dumps(REAL_BIZ))
        biz["proposal"]["status"] = "needs_review"
        biz["proposal"]["issues"] = [{
            "code": "MISSING_SAFETY_FACT",
            "item_ids": ["i1"],
            "detail": "需要提供冷藏开始时间",
            "rule_ids": ["SAFE-002"],
        }]
        verdict, _ = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        self.assertEqual(verdict["status"], "insufficient")
        self.assertTrue(verdict.get("needs_review"))
        self.assertEqual(verdict["issues"][0]["code"], "MISSING_SAFETY_FACT")
        self.assertIn("MISSING_SAFETY_FACT", json.dumps(verdict["issues"]))

    def test_missing_status_defaults_to_ready(self):
        biz = json.loads(json.dumps(REAL_BIZ))
        del biz["status"]
        biz["proposal"].pop("status", None)
        verdict, events = self.plan_with({"output": json.dumps(biz, ensure_ascii=False)})
        self.assertEqual(verdict["status"], "ready")
        self.assertEqual(len(events), 5)

    def test_stream_error_event_surfaced(self):
        sse = "data: " + json.dumps(
            {"event": "error", "data": {"error_msg": "Start component: global variable(s) defined with no value assigned: ['case_json']"}},
            ensure_ascii=False,
        ) + "\n\n"
        with mock.patch("app.agentarts.AgentArtsPlanner._opener") as opener:
            opener.open.return_value = fake_urlopen(sse, headers={"Content-Type": "text/event-stream"})
            with self.assertRaises(AgentArtsError) as cm:
                make_planner().plan(USABLE)
        self.assertIn("工作流执行失败", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
