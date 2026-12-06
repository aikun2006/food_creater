"""证物官适配器单元测试（不触网，opener.open 被打桩）。

契约依据 docs/agentarts-v2/角色提示词.md §1：
- 请求形态：inputs.query（图片编号+补录）+ inputs.image（URL 数组）
- 业务体：schema_version/status/observations/possible_duplicates/limitations
- 候选转草稿后全部 state 由后端补（本模块只出 review 行）
- no_evidence / 非法结构 / 技术错误三分
"""

from __future__ import annotations

import json
import unittest
import urllib.error
from unittest import mock

from app.agentarts import AgentArtsPlanner, _NoRedirect
from app.evidence import EvidenceError, EvidenceOfficer

URL = "https://workflow.example.com/runtimes/rt-evidence/invocations"
KEY = "secret-key-123"
IMAGES = ["https://obs.example.com/authorized-food-photo.jpg"]

GOOD_OBS = {
    "schema_version": "1.0",
    "status": "ready_for_review",
    "observations": [
        {
            "candidate_ref": "o1",
            "image_id": "img1",
            "location": "画面左侧",
            "name": "番茄",
            "alternatives": [],
            "clarity": "clear",
            "visible_quantity": {"value": 2, "unit": "个", "basis": "可见两个独立果实"},
            "label": {
                "product": None,
                "net_content_text": None,
                "dates": [],
                "storage_text": None,
                "ingredients_text": None,
            },
            "screening": "identified",
            "visible_evidence": "红色圆形果实，可见果蒂。",
            "questions": [],
        },
        {
            "candidate_ref": "o2",
            "image_id": "img1",
            "location": "画面右侧",
            "name": None,  # 密封盒：名称未知
            "alternatives": ["豆腐", "奶酪"],
            "clarity": "unclear",
            "visible_quantity": {"value": None, "unit": None, "basis": None},
            "label": {
                "product": "某品牌保鲜盒",
                "net_content_text": "净含量 300g",
                "dates": [{"raw": "12/03", "kind": "unknown", "date": None}],
                "storage_text": None,
                "ingredients_text": None,
            },
            "screening": "needs_review",
            "visible_evidence": "密封容器，内容物不可见。",
            "questions": [
                {"field": "name", "text": "盒内是什么食材？"},
                {"field": "storage", "text": "是否一直冷藏？"},
            ],
        },
    ],
    "possible_duplicates": [],
    "limitations": [],
}

NO_EVIDENCE = {
    "schema_version": "1.0",
    "status": "no_evidence",
    "observations": [],
    "possible_duplicates": [],
    "limitations": ["画面模糊，未识别到食材。"],
}


def fake_open(payload, status=200, headers=None):
    raw = json.dumps(payload).encode("utf-8") if not isinstance(payload, (bytes, str)) else (
        payload.encode("utf-8") if isinstance(payload, str) else payload
    )

    class R:
        def __init__(self):
            self.status = status
            self.headers = headers or {"Content-Type": "application/json"}

        def read(self, n=-1):
            return raw if isinstance(raw, bytes) else raw.encode("utf-8")

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    return R()


def make_officer():
    return EvidenceOfficer(URL, KEY)


class RequestTests(unittest.TestCase):
    def test_request_contract(self):
        captured = {}

        def handler(req, timeout=None):
            captured["req"] = req
            return fake_open(GOOD_OBS)

        with mock.patch.object(AgentArtsPlanner, "_opener") as opener:
            opener.open.side_effect = handler
            make_officer().inspect(IMAGES, note="这是冰箱第一层")
        req = captured["req"]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, URL)
        self.assertEqual(req.get_header("Authorization"), "Bearer " + KEY)
        self.assertTrue(req.get_header("X-hw-agentarts-session-id"))
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(set(body), {"inputs"})
        self.assertEqual(body["inputs"]["image"], IMAGES)
        self.assertIn("第 1 张图对应 img1", body["inputs"]["query"])
        self.assertIn("这是冰箱第一层", body["inputs"]["query"])

    def test_query_without_note(self):
        captured = {}

        def handler(req, timeout=None):
            captured["req"] = req
            return fake_open(NO_EVIDENCE)

        with mock.patch.object(AgentArtsPlanner, "_opener") as opener:
            opener.open.side_effect = handler
            make_officer().inspect(IMAGES)
        body = json.loads(captured["req"].data.decode("utf-8"))
        self.assertIn("用户补录为空", body["inputs"]["query"])

    def test_http_image_rejected(self):
        with self.assertRaises(EvidenceError):
            make_officer().inspect(["http://insecure.example.com/a.jpg"])
        with self.assertRaises(EvidenceError):
            make_officer().inspect([])


class DraftTests(unittest.TestCase):
    def inspect_with(self, payload):
        with mock.patch.object(AgentArtsPlanner, "_opener") as opener:
            opener.open.return_value = fake_open(payload)
            return make_officer().inspect(IMAGES)

    def test_good_observations_to_draft(self):
        draft = self.inspect_with({"output": json.dumps(GOOD_OBS, ensure_ascii=False)})
        self.assertEqual(draft["status"], "ready_for_review")
        self.assertEqual(len(draft["items"]), 2)
        o1, o2 = draft["items"]
        self.assertEqual(o1["name"], "番茄")
        self.assertEqual(o1["qty"], 2)
        self.assertEqual(o1["unit"], "个")
        self.assertEqual(o2["name"], None)  # 未知名称保留 None
        self.assertEqual(o2["qty"], None)  # 未知数量保留 None
        self.assertEqual(o2["alternatives"], ["豆腐", "奶酪"])
        self.assertEqual(len(o2["questions"]), 2)
        self.assertEqual(o2["label"]["dates"][0]["kind"], "unknown")
        self.assertEqual(o2["label"]["dates"][0]["raw"], "12/03")

    def test_no_evidence(self):
        draft = self.inspect_with({"output": json.dumps(NO_EVIDENCE, ensure_ascii=False)})
        self.assertEqual(draft["status"], "no_evidence")
        self.assertEqual(draft["items"], [])
        self.assertEqual(draft["limitations"], ["画面模糊，未识别到食材。"])

    def test_no_evidence_with_observations_rejected(self):
        bad = dict(NO_EVIDENCE, observations=[{"candidate_ref": "o1"}])
        with self.assertRaises(EvidenceError):
            self.inspect_with({"output": json.dumps(bad, ensure_ascii=False)})

    def test_bad_status_rejected(self):
        bad = dict(GOOD_OBS, status="ready")
        with self.assertRaises(EvidenceError):
            self.inspect_with({"output": json.dumps(bad, ensure_ascii=False)})

    def test_unrecognized_body_rejected(self):
        with self.assertRaises(EvidenceError):
            self.inspect_with({"hello": "world"})
        with self.assertRaises(EvidenceError):
            self.inspect_with({"output": "not-json{{"})

    def test_structured_error_surfaced(self):
        payload = {"error": {"code": "INVALID_NODE_OUTPUT", "message": "识别结果无法验证。"}}
        with self.assertRaises(EvidenceError) as cm:
            self.inspect_with({"output": json.dumps(payload, ensure_ascii=False)})
        self.assertIn("识别结果无法验证", str(cm.exception))

    def test_fenced_json_output(self):
        fenced = "```json\n" + json.dumps(GOOD_OBS, ensure_ascii=False) + "\n```"
        draft = self.inspect_with({"output": fenced})
        self.assertEqual(draft["status"], "ready_for_review")

    def test_dirty_fields_cleaned(self):
        obs = json.loads(json.dumps(GOOD_OBS))
        obs["observations"][0]["clarity"] = "super-clear"  # 非法 → unclear
        obs["observations"][0]["screening"] = "weird"  # 非法 → needs_review
        obs["observations"][0]["visible_quantity"] = {"value": -5, "unit": "个"}  # 负数 → None
        obs["observations"][0]["questions"] = [
            {"field": "x", "text": "ok"},
            {"field": "", "text": "空字段丢弃"},
            "not-a-dict",
        ]
        draft = self.inspect_with({"output": json.dumps(obs, ensure_ascii=False)})
        o1 = draft["items"][0]
        self.assertEqual(o1["clarity"], "unclear")
        self.assertEqual(o1["screening"], "needs_review")
        self.assertEqual(o1["qty"], None)
        self.assertEqual(len(o1["questions"]), 1)

    def test_duplicates_kept(self):
        obs = json.loads(json.dumps(GOOD_OBS))
        obs["possible_duplicates"] = [
            {"candidate_refs": ["o1", "o2"], "reason": "可能是同一盒的两个角度"},
            {"candidate_refs": [], "reason": "空引用丢弃"},
            "not-a-dict",
        ]
        draft = self.inspect_with({"output": json.dumps(obs, ensure_ascii=False)})
        self.assertEqual(len(draft["duplicates"]), 1)
        self.assertEqual(draft["duplicates"][0]["candidate_refs"], ["o1", "o2"])


class SecurityTests(unittest.TestCase):
    def test_http_error_no_key_leak(self):
        def raiser(req, timeout=None):
            raise urllib.error.HTTPError(
                URL, 403, "denied with secret-key-123 inside", {}, None
            )

        with mock.patch.object(AgentArtsPlanner, "_opener") as opener:
            opener.open.side_effect = raiser
            with self.assertRaises(EvidenceError) as cm:
                make_officer().inspect(IMAGES)
        msg = str(cm.exception)
        self.assertIn("403", msg)
        self.assertNotIn(KEY, msg)

    def test_timeout_surfaced(self):
        with mock.patch.object(AgentArtsPlanner, "_opener") as opener:
            opener.open.side_effect = urllib.error.URLError(TimeoutError())
            with self.assertRaises(TimeoutError):
                make_officer().inspect(IMAGES)

    def test_reuses_no_redirect_opener(self):
        officer = make_officer()
        handlers = [h for h in officer._planner._opener.handlers if isinstance(h, _NoRedirect)]
        self.assertTrue(handlers, "证物官应复用拒绝重定向的 opener")


if __name__ == "__main__":
    unittest.main()
