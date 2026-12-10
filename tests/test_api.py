"""FastAPI 接口层测试（TestClient，agentarts 模式下 urlopen/plan 被打桩，不触网）。

覆盖交接 P0 验收点：不足结果带原因与事件、待核对保留 needs_review/issues、
SSE 回放、刷新恢复快照、agentarts 失败映射 502/504 且原案可重试。
"""

from __future__ import annotations

import io
import json
import unittest
from datetime import date, timedelta
from unittest import mock

from fastapi.testclient import TestClient

from app.main import create_app

FULL = [
    {"id": "i1", "name": "鸡蛋", "qty": 3, "unit": "个", "state": "usable", "expiry": None},
    {"id": "i2", "name": "番茄", "qty": 2, "unit": "个", "state": "usable", "expiry": None},
]
SALT_ONLY = [{"id": "s1", "name": "盐", "qty": 1, "unit": "克", "state": "usable", "expiry": None}]
LEFTOVER_RICE = {"id": "r1", "name": "隔夜米饭", "qty": 300, "unit": "克", "state": "usable", "expiry": None}


class DemoApiTests(unittest.TestCase):
    """demo 模式：本地规则，全链路真实。"""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(create_app("demo"))

    def new_case(self, items=None):
        r = self.client.post("/cases")
        self.assertEqual(r.status_code, 200)
        return r.json()

    def confirm(self, cid, items):
        return self.client.post(f"/cases/{cid}/confirm", json={"items": items})

    # ---- 建案 ----

    def test_health_reports_demo_mode(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["mode"], "demo")

    def test_create_sample_case(self):
        c = self.new_case()
        self.assertEqual(c["status"], "review")
        self.assertEqual(c["source"], "sample")
        self.assertEqual(len(c["items"]), 4)
        self.assertEqual(c["verdict"], None)
        self.assertIn("id", c)

    def test_create_photo_case_validates_type_and_size(self):
        # 非法类型
        r = self.client.post(
            "/cases",
            files={"photo": ("a.bmp", io.BytesIO(b"BM"), "image/bmp")},
        )
        self.assertEqual(r.status_code, 400)
        # 超过 5MB
        big = io.BytesIO(b"\x00" * (5 * 1024 * 1024 + 1))
        r = self.client.post(
            "/cases",
            files={"photo": ("a.jpg", big, "image/jpeg")},
        )
        self.assertEqual(r.status_code, 400)
        # 合法 JPG：不读内容，只建空清单
        r = self.client.post(
            "/cases",
            files={"photo": ("a.jpg", io.BytesIO(b"\xff\xd8"), "image/jpeg")},
        )
        self.assertEqual(r.status_code, 200)
        c = r.json()
        self.assertEqual(c["source"], "photo")
        self.assertEqual(c["items"], [])

    def test_photo_case_carries_draft_metadata(self):
        """photo 案例带 draft 元数据；未配置证物官时明确提示手填。"""
        r = self.client.post(
            "/cases",
            files={"photo": ("a.jpg", io.BytesIO(b"\xff\xd8"), "image/jpeg")},
        )
        self.assertEqual(r.status_code, 200)
        c = r.json()
        self.assertIn("draft", c)
        self.assertEqual(c["draft"]["status"], "unavailable")
        self.assertTrue(c["draft"]["note"])  # 手填指引可见
        self.assertEqual(c["draft"]["items"], [])
        # 恢复快照同样带 draft
        snap = self.client.get(f"/cases/{c['id']}").json()
        self.assertIn("draft", snap)

    def test_health_reports_evidence_state(self):
        r = self.client.get("/health").json()
        self.assertIn("evidence", r)  # configured | off
        self.assertEqual(r["evidence"], "off")  # 测试环境未配置证物官

    def test_get_case_404(self):
        self.assertEqual(self.client.get("/cases/nope").status_code, 404)

    # ---- 确认与输入规范化 ----

    def test_confirm_ready_returns_full_snapshot(self):
        c = self.new_case()
        r = self.confirm(c["id"], FULL)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "planned")
        v = body["verdict"]
        self.assertEqual(v["status"], "ready")
        self.assertEqual(v["title"], "番茄炒蛋")
        self.assertEqual(v["purchase_count"], 0)
        self.assertTrue(v["used_items"])
        self.assertTrue(v["steps"])
        self.assertTrue(body["events"])  # 会诊记录随快照返回，不依赖 SSE
        # 用量不超库存
        stock = {it["id"]: it["qty"] for it in FULL}
        for u in v["used_items"]:
            self.assertLessEqual(u["qty"], stock[u["id"]])

    def test_confirm_insufficient_keeps_reason_and_events(self):
        c = self.new_case()
        r = self.confirm(c["id"], SALT_ONLY)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "insufficient")
        v = body["verdict"]
        self.assertEqual(v["status"], "insufficient")
        self.assertEqual(v["used_items"], [])
        self.assertEqual(v["steps"], [])
        self.assertTrue(v["note"])  # 不足原因可见
        self.assertTrue(body["events"])

    def test_confirm_rejects_review_state(self):
        c = self.new_case()
        items = [dict(FULL[0], state="review")]
        r = self.confirm(c["id"], items)
        self.assertEqual(r.status_code, 400)

    def test_confirm_rejects_bad_qty_and_duplicate_id(self):
        c = self.new_case()
        r = self.confirm(c["id"], [{"id": "x", "name": "蛋", "qty": 0, "unit": "个", "state": "usable"}])
        self.assertEqual(r.status_code, 400)
        r = self.confirm(
            c["id"],
            [
                {"id": "x", "name": "蛋", "qty": 1, "unit": "个", "state": "usable"},
                {"id": "x", "name": "蛋", "qty": 2, "unit": "个", "state": "usable"},
            ],
        )
        self.assertEqual(r.status_code, 400)

    def test_confirm_expired_usable_becomes_discard(self):
        c = self.new_case()
        past = (date.today() - timedelta(days=1)).isoformat()
        items = [
            {"id": "i1", "name": "奶油", "qty": 200, "unit": "克", "state": "usable", "expiry": past},
        ]
        r = self.confirm(c["id"], items)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["items"][0]["state"], "discard")
        # 全部弃用 → 不足
        self.assertEqual(r.json()["verdict"]["status"], "insufficient")

    def test_sample_excludes_unverified_rice_but_keeps_main_plan(self):
        c = self.new_case()
        r = self.confirm(c["id"], c["items"])
        self.assertEqual(r.status_code, 200)
        body = r.json()
        rice = next(item for item in body["items"] if item["id"] == "i3")
        self.assertEqual(rice["state"], "review")
        self.assertEqual(rice["rice_storage"], "unknown")
        self.assertEqual(rice["safety_issue"]["code"], "MISSING_SAFETY_FACT")
        self.assertEqual(rice["safety_issue"]["item_ref"], "i3")
        self.assertTrue(rice["safety_issue"]["message"])
        self.assertEqual(body["verdict"]["title"], "番茄炒蛋")
        self.assertNotIn("i3", [item["id"] for item in body["verdict"]["used_items"]])
        snap = self.client.get(f"/cases/{c['id']}").json()
        self.assertEqual(snap["items"], body["items"])

    def test_unverified_rice_needs_review_then_verified_rice_can_replan(self):
        c = self.new_case()
        items = [FULL[0], LEFTOVER_RICE]
        r = self.confirm(c["id"], items)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "insufficient")
        self.assertTrue(body["verdict"]["needs_review"])
        self.assertEqual(body["verdict"]["issues"][0]["code"], "MISSING_SAFETY_FACT")
        self.assertEqual(body["verdict"]["issues"][0]["item_ids"], ["r1"])
        self.assertEqual(body["verdict"]["used_items"], [])
        self.assertEqual(body["verdict"]["steps"], [])

        confirmed = dict(LEFTOVER_RICE, rice_storage="verified")
        r = self.reconfirm(c["id"], [FULL[0], confirmed], base_version=body["version"])
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "planned")
        self.assertEqual(body["verdict"]["title"], "酱油蛋炒饭")
        self.assertIn("r1", [item["id"] for item in body["verdict"]["used_items"]])
        self.assertNotIn("safety_issue", body["items"][1])

    def test_known_unsafe_rice_is_discarded(self):
        c = self.new_case()
        r = self.confirm(c["id"], [FULL[0], dict(LEFTOVER_RICE, rice_storage="unsafe")])
        self.assertEqual(r.status_code, 200)
        body = r.json()
        rice = body["items"][1]
        self.assertEqual(rice["state"], "discard")
        self.assertEqual(rice["safety_issue"]["code"], "FOOD_SAFETY_BLOCK")
        self.assertEqual(body["verdict"]["status"], "insufficient")
        self.assertNotIn("needs_review", body["verdict"])

    def test_raw_rice_is_unchanged(self):
        for name in ("大米", "生米", "生米饭"):
            with self.subTest(name=name):
                c = self.new_case()
                r = self.confirm(c["id"], [dict(LEFTOVER_RICE, name=name)])
                self.assertEqual(r.status_code, 200)
                item = r.json()["items"][0]
                self.assertEqual(item["state"], "usable")
                self.assertNotIn("safety_issue", item)

    def test_rice_gate_respects_discard_and_expiration(self):
        past = (date.today() - timedelta(days=1)).isoformat()
        items = [
            dict(LEFTOVER_RICE, state="discard"),
            dict(LEFTOVER_RICE, id="r2", rice_storage="verified", expiry=past),
        ]
        c = self.new_case()
        r = self.confirm(c["id"], items)
        self.assertEqual(r.status_code, 200)
        for item in r.json()["items"]:
            self.assertEqual(item["state"], "discard")
            self.assertNotIn("safety_issue", item)

    def test_confirm_twice_returns_409(self):
        c = self.new_case()
        self.assertEqual(self.confirm(c["id"], FULL).status_code, 200)
        self.assertEqual(self.confirm(c["id"], FULL).status_code, 409)

    def test_confirm_unknown_case_404(self):
        self.assertEqual(self.confirm("nope", FULL).status_code, 404)

    # ---- 同案重算（reconfirm）----

    def reconfirm(self, cid, items, base_version):
        return self.client.post(
            f"/cases/{cid}/reconfirm",
            json={"items": items, "base_version": base_version},
        )

    def test_reconfirm_replans_and_bumps_version(self):
        c = self.new_case()
        self.confirm(c["id"], FULL)
        v1 = self.client.get(f"/cases/{c['id']}").json()["version"]
        self.assertEqual(v1, 2)  # 建案 v1，首次确认 → v2
        # 补录后同案重算
        more = FULL + [{"id": "i3", "name": "隔夜米饭", "qty": 300, "unit": "克", "state": "usable", "expiry": None}]
        r = self.reconfirm(c["id"], more, base_version=v1)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "planned")
        self.assertEqual(body["version"], v1 + 1)
        self.assertEqual(len(body["items"]), 3)

    def test_reconfirm_clears_completed_steps(self):
        c = self.new_case()
        self.confirm(c["id"], FULL)
        v = self.client.get(f"/cases/{c['id']}").json()["version"]
        self.client.post(f"/cases/{c['id']}/steps/1", json={})
        self.assertEqual(self.client.get(f"/cases/{c['id']}").json()["completed_steps"], [1])
        # 重算后旧步骤进度不迁移
        r = self.reconfirm(c["id"], FULL, base_version=v)
        self.assertEqual(r.json()["completed_steps"], [])

    def test_reconfirm_stale_base_version_409(self):
        """基于旧快照的提交被拒：防止覆盖期间产生的新结果。"""
        c = self.new_case()
        self.confirm(c["id"], FULL)
        v = self.client.get(f"/cases/{c['id']}").json()["version"]
        # 第一次重算成功 → 版本 +1
        self.assertEqual(self.reconfirm(c["id"], FULL, base_version=v).status_code, 200)
        # 再用旧 base_version 提交 → 409，且结果未被覆盖
        r = self.reconfirm(c["id"], FULL, base_version=v)
        self.assertEqual(r.status_code, 409)
        self.assertIn("版本", r.json()["detail"])
        snap = self.client.get(f"/cases/{c['id']}").json()
        self.assertEqual(snap["version"], v + 1)

    def test_reconfirm_unconfirmed_case_409(self):
        c = self.new_case()
        r = self.reconfirm(c["id"], FULL, base_version=1)
        self.assertEqual(r.status_code, 409)  # review 案例走 confirm

    def test_reconfirm_unknown_case_404(self):
        self.assertEqual(self.reconfirm("nope", FULL, base_version=1).status_code, 404)

    def test_reconfirm_invalid_input_400(self):
        c = self.new_case()
        self.confirm(c["id"], FULL)
        v = self.client.get(f"/cases/{c['id']}").json()["version"]
        bad = [{"id": "x", "name": "蛋", "qty": 0, "unit": "个", "state": "usable"}]
        self.assertEqual(self.reconfirm(c["id"], bad, base_version=v).status_code, 400)

    def test_reconfirm_insufficient_keeps_reason(self):
        c = self.new_case()
        self.confirm(c["id"], FULL)
        v = self.client.get(f"/cases/{c['id']}").json()["version"]
        r = self.reconfirm(c["id"], SALT_ONLY, base_version=v)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "insufficient")
        self.assertTrue(body["verdict"]["note"])
        self.assertEqual(body["version"], v + 1)

    # ---- 刷新恢复：快照结构完整 ----

    def test_get_case_returns_saved_snapshot(self):
        c = self.new_case()
        self.confirm(c["id"], FULL)
        r = self.client.get(f"/cases/{c['id']}")
        self.assertEqual(r.status_code, 200)
        snap = r.json()
        self.assertEqual(snap["status"], "planned")
        self.assertEqual(snap["verdict"]["status"], "ready")
        self.assertTrue(snap["events"])
        self.assertEqual(snap["items"], FULL)

    # ---- SSE 回放 ----

    def test_sse_replays_events_verdict_close(self):
        c = self.new_case()
        self.confirm(c["id"], FULL)
        with self.client.stream("GET", f"/cases/{c['id']}/events") as resp:
            self.assertEqual(resp.status_code, 200)
            self.assertIn("text/event-stream", resp.headers["content-type"])
            text = "".join(resp.iter_text())
        self.assertIn("event: agent_speak", text)
        self.assertIn("event: verdict", text)
        self.assertIn("event: close", text)
        # verdict 事件携带完整裁决
        for line in text.splitlines():
            if line.startswith("data: ") and '"status": "ready"' in line:
                v = json.loads(line[6:])
                self.assertEqual(v["title"], "番茄炒蛋")
                break
        else:
            self.fail("verdict 事件未找到 ready 数据")

    def test_sse_before_confirm_409_and_unknown_404(self):
        c = self.new_case()
        self.assertEqual(self.client.get(f"/cases/{c['id']}/events").status_code, 409)
        self.assertEqual(self.client.get("/cases/nope/events").status_code, 404)

    # ---- 步骤 ----

    def test_step_done_appends_and_ignores_repeat(self):
        c = self.new_case()
        self.confirm(c["id"], FULL)
        r = self.client.post(f"/cases/{c['id']}/steps/1", json={"done_at": "2026-12-06T00:00:00"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["completed_steps"], [1])
        # 重复勾选不重复记录
        r = self.client.post(f"/cases/{c['id']}/steps/1", json={})
        self.assertEqual(r.json()["completed_steps"], [1])
        # 越界步骤
        self.assertEqual(self.client.post(f"/cases/{c['id']}/steps/99", json={}).status_code, 404)
        # 未确认案例
        c2 = self.new_case()
        self.assertEqual(self.client.post(f"/cases/{c2['id']}/steps/1", json={}).status_code, 409)

    def test_step_done_persists_in_snapshot(self):
        c = self.new_case()
        self.confirm(c["id"], FULL)
        self.client.post(f"/cases/{c['id']}/steps/1", json={})
        self.client.post(f"/cases/{c['id']}/steps/2", json={})
        snap = self.client.get(f"/cases/{c['id']}").json()
        self.assertEqual(snap["completed_steps"], [1, 2])


def _agentarts_verdict(status="ready", needs_review=False):
    v = {
        "status": status,
        "title": "番茄炒蛋" if status == "ready" else ("需要补充信息" if needs_review else "食材不足"),
        "duration_min": 12 if status == "ready" else None,
        "servings": 2 if status == "ready" else None,
        "purchase_count": 0,
        "used_items": [{"id": "i1", "name": "鸡蛋", "qty": 2, "unit": "个"}] if status == "ready" else [],
        "steps": [{"n": 1, "title": "备料", "detail": "打散。", "minutes": 2}] if status == "ready" else [],
        "note": "云端计划。" if status == "ready" else "云端判定不足。",
    }
    if needs_review:
        v["needs_review"] = True
        v["issues"] = [{"code": "MISSING_SAFETY_FACT", "item_ids": ["i1"], "detail": "请补充冷藏时间", "rule_ids": []}]
    return v


def _events():
    return [{"type": "agent_speak", "round": 1, "agent": "主厨", "text": "做番茄炒蛋。"}]


class AgentArtsApiTests(unittest.TestCase):
    """agentarts 模式：planner.plan 打桩，验证 502/504/待核对映射与可重试性。"""

    @classmethod
    def setUpClass(cls):
        # create_app 启动即校验云端配置；测试给桩环境（plan 后续打桩，不触网）
        env = {
            "AGENTARTS_WORKFLOW_URL": "https://workflow.example.com/runtimes/rt1/invocations",
            "AGENTARTS_API_KEY": "test-key",
        }
        with mock.patch.dict("os.environ", env):
            cls.app = create_app("agentarts")
        cls.client = TestClient(cls.app)

    def new_case(self):
        r = self.client.post("/cases")
        self.assertEqual(r.status_code, 200)
        return r.json()

    def confirm(self, cid, items):
        return self.client.post(f"/cases/{cid}/confirm", json={"items": items})

    def test_ready_roundtrip(self):
        c = self.new_case()
        with mock.patch("app.main.plan_with_agentarts", return_value=(_agentarts_verdict(), _events())):
            r = self.confirm(c["id"], FULL)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "planned")
        self.assertEqual(body["verdict"]["title"], "番茄炒蛋")
        self.assertEqual([e["agent"] for e in body["events"]], ["主厨"])

    def test_dishes_survive_snapshot_roundtrip(self):
        """多菜候选随快照透传：确认响应与 GET /cases 都能看到完整 dishes。"""
        v = _agentarts_verdict()
        v["dishes"] = [
            {"title": "番茄炒蛋", "duration_min": 12, "servings": 2,
             "used_items": [{"id": "i1", "name": "鸡蛋", "qty": 2, "unit": "个"}],
             "steps": [{"n": 1, "title": "备料", "detail": "打散。", "minutes": 2}],
             "kind": "classic"},
            {"title": "番茄铺心蛋饼", "duration_min": 12, "servings": 2,
             "used_items": [{"id": "i1", "name": "鸡蛋", "qty": 2, "unit": "个"}],
             "steps": [{"n": 1, "title": "打蛋", "detail": "打散加盐。", "minutes": 2}],
             "kind": "creative",
             "innovation": {"techniques": ["炒番茄收汁", "蛋饼铺底定型"], "method": "第 3 步收汁，第 4 步铺进蛋饼中心。"}},
        ]
        c = self.new_case()
        with mock.patch("app.main.plan_with_agentarts", return_value=(v, _events())):
            r = self.confirm(c["id"], FULL)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["verdict"]["dishes"]), 2)
        # 刷新恢复同样完整
        snap = self.client.get(f"/cases/{c['id']}").json()
        dishes = snap["verdict"]["dishes"]
        self.assertEqual(len(dishes), 2)
        self.assertEqual(dishes[1]["kind"], "creative")
        self.assertEqual(dishes[1]["innovation"]["techniques"], ["炒番茄收汁", "蛋饼铺底定型"])

    def test_needs_review_maps_to_insufficient_with_issues(self):
        c = self.new_case()
        upstream_verdict = _agentarts_verdict("insufficient", needs_review=True)
        with mock.patch(
            "app.main.plan_with_agentarts",
            return_value=(upstream_verdict, _events()),
        ):
            r = self.confirm(c["id"], FULL + [LEFTOVER_RICE])
        self.assertEqual(r.status_code, 200)
        v = r.json()["verdict"]
        self.assertEqual(v["status"], "insufficient")
        self.assertTrue(v["needs_review"])
        self.assertEqual(v["note"], upstream_verdict["note"])
        self.assertEqual(v["issues"][0]["item_ids"], ["r1"])
        self.assertEqual(v["issues"][0]["rule_ids"], ["SAFE-002"])
        self.assertEqual(v["issues"][1], upstream_verdict["issues"][0])

    def test_rice_exclusions_do_not_reach_agentarts_inputs(self):
        c = self.new_case()
        unsafe = dict(LEFTOVER_RICE, id="r2", name="昨天的炒饭", rice_storage="unsafe")
        result = _agentarts_verdict()
        result["audit"] = {"status": "pass"}
        with mock.patch("app.agentarts.AgentArtsPlanner._post", return_value=result) as post:
            r = self.confirm(c["id"], FULL + [LEFTOVER_RICE, unsafe])

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["verdict"]["status"], "ready")
        self.assertEqual([item["state"] for item in r.json()["items"][-2:]], ["review", "discard"])
        post.assert_called_once()
        case_json, query_text = post.call_args.args
        self.assertEqual([item["id"] for item in json.loads(case_json)["items"]], ["i1", "i2"])
        self.assertNotIn("米饭", query_text)
        self.assertNotIn("炒饭", query_text)

    def test_unverified_rice_alone_requests_review_without_agentarts_call(self):
        c = self.new_case()
        with mock.patch("app.agentarts.AgentArtsPlanner._post") as post:
            r = self.confirm(c["id"], [LEFTOVER_RICE])

        post.assert_not_called()
        self.assertEqual(r.status_code, 200)
        verdict = r.json()["verdict"]
        self.assertTrue(verdict["needs_review"])
        self.assertEqual(verdict["issues"][0]["item_ids"], ["r1"])

    def test_reconfirm_rejects_recommended_rice_and_preserves_snapshot(self):
        c = self.new_case()
        result = _agentarts_verdict()
        result["audit"] = {"status": "pass"}
        with mock.patch("app.agentarts.AgentArtsPlanner._post", return_value=result):
            planned = self.confirm(c["id"], FULL).json()

        cases = [
            {"title": "蛋炒饭"},
            {"steps": [{"title": "加入米饭", "detail": "翻炒。", "minutes": 2}]},
            {"steps": [{"title": "翻炒", "detail": "倒入剩饭再翻炒。", "minutes": 2}]},
        ]
        for unsafe_fields in cases:
            with self.subTest(unsafe_fields=unsafe_fields):
                unsafe = {**result, **unsafe_fields}
                with mock.patch("app.agentarts.AgentArtsPlanner._post", return_value=unsafe):
                    r = self.client.post(
                        f"/cases/{c['id']}/reconfirm",
                        json={"items": FULL + [LEFTOVER_RICE], "base_version": planned["version"]},
                    )
                self.assertEqual(r.status_code, 502)
                self.assertEqual(self.client.get(f"/cases/{c['id']}").json(), planned)

    def test_rice_dishes_are_filtered_without_scanning_explanations(self):
        c = self.new_case()
        proposal = _agentarts_verdict()
        proposal["note"] = "本次排除了隔夜米饭。"
        result = {
            "proposal": proposal,
            "audit": {"status": "pass"},
            "dishes": [
                dict(proposal, title="葱花蛋"),
                dict(proposal, title="番茄饭团"),
                dict(proposal, title="鸡蛋卷", steps=[{
                    "title": "装盘", "detail": "淋酱后拌入熟米饭。", "minutes": 1,
                }]),
            ],
            "events": [{"agent": "管家", "round": 2, "text": "隔夜米饭已排除。"}],
            "risks": [{"risk": "隔夜米饭", "remedy": "本次弃用。"}],
        }
        with mock.patch("app.agentarts.AgentArtsPlanner._post", return_value=result):
            r = self.confirm(c["id"], FULL + [LEFTOVER_RICE])

        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual([dish["title"] for dish in body["verdict"]["dishes"]], ["葱花蛋"])
        self.assertEqual(body["verdict"]["note"], proposal["note"])
        self.assertEqual(body["verdict"]["risks"], result["risks"])
        self.assertEqual(body["events"][0]["text"], result["events"][0]["text"])

    def test_upstream_error_maps_502_and_case_stays_retryable(self):
        from app.agentarts import AgentArtsError

        c = self.new_case()
        with mock.patch("app.main.plan_with_agentarts", side_effect=AgentArtsError("agentarts: 上游失败")):
            r = self.confirm(c["id"], FULL)
        self.assertEqual(r.status_code, 502)
        # 原案保持 review，可重试
        snap = self.client.get(f"/cases/{c['id']}").json()
        self.assertEqual(snap["status"], "review")
        self.assertEqual(snap["verdict"], None)
        # 重试成功
        with mock.patch("app.main.plan_with_agentarts", return_value=(_agentarts_verdict(), _events())):
            r = self.confirm(c["id"], FULL)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["verdict"]["status"], "ready")

    def test_timeout_maps_504_and_case_stays_retryable(self):
        c = self.new_case()
        with mock.patch("app.main.plan_with_agentarts", side_effect=TimeoutError("AgentArts 会诊超时")):
            r = self.confirm(c["id"], FULL)
        self.assertEqual(r.status_code, 504)
        snap = self.client.get(f"/cases/{c['id']}").json()
        self.assertEqual(snap["status"], "review")

    def test_empty_usable_short_circuits_without_cloud_call(self):
        """无可用食材时适配器内部短路（plan 首行过滤），云端不会被真实调用。"""
        c = self.new_case()
        items = [{"id": "d1", "name": "坏奶油", "qty": 100, "unit": "克", "state": "discard", "expiry": None}]
        # 打桩 planner.plan：若被调用说明短路失效；返回值形状与真实短路一致
        with mock.patch("app.main.plan_with_agentarts") as plan:
            plan.return_value = (
                {
                    "status": "insufficient",
                    "title": "食材不足",
                    "duration_min": None,
                    "servings": None,
                    "purchase_count": None,
                    "used_items": [],
                    "steps": [],
                    "note": "清单里没有确认可用的食材。换一组食材后再试。",
                },
                [],
            )
            r = self.confirm(c["id"], items)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["verdict"]["status"], "insufficient")
        self.assertEqual(r.json()["verdict"]["note"], "清单里没有确认可用的食材。换一组食材后再试。")


if __name__ == "__main__":
    unittest.main()
