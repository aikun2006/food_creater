import json
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from app.agentarts import AgentArtsPlanner
from app.main import create_app
from scripts.regress import CASES, ROLES, check_case, run_case


class CompetitionRegressionTests(unittest.TestCase):
    def setUp(self):
        self.case = {
            "expect": "ready",
            "items": [
                {"id": "tomato", "name": "番茄", "qty": 2, "unit": "个", "state": "usable"},
                {"id": "rice", "name": "隔夜米饭", "qty": 300, "unit": "克", "state": "review"},
            ],
            "forbidden_ids": ["rice"],
            "forbidden_names": ["米饭", "炒饭"],
        }
        self.verdict = {
            "status": "ready",
            "title": "炒番茄",
            "used_items": [{"id": "tomato", "name": "番茄", "qty": 1, "unit": "个"}],
            "steps": [{"title": "炒番茄", "detail": "将番茄炒熟。"}],
        }
        self.events = [
            {"agent": role, "text": "会诊结论"}
            for role in ("主厨", "军师", "管家", "红队", "主持人")
        ]

    def test_complete_plan_passes(self):
        self.assertEqual(check_case(self.case, self.verdict, self.events), [])

    def test_repeated_events_cannot_replace_missing_roles(self):
        failures = check_case(self.case, self.verdict, [self.events[0]] * 5)
        self.assertTrue(any("主持人" in failure for failure in failures))

    def test_step_or_candidate_naming_excluded_rice_fails(self):
        for location in ("recommended", "candidate"):
            with self.subTest(location=location):
                dish = {**self.verdict, "steps": [{"title": "合炒", "detail": "最后加入米饭。"}]}
                verdict = dish if location == "recommended" else {**self.verdict, "dishes": [dish]}
                failures = check_case(self.case, verdict, self.events)
                self.assertTrue(any("米饭" in failure for failure in failures))

    def test_a_review_result_is_distinct_from_simple_insufficiency(self):
        verdict = {"status": "insufficient", "needs_review": True}
        self.assertTrue(check_case({**self.case, "expect": "insufficient"}, verdict, []))

    def test_regression_drives_the_normal_confirmation_api(self):
        planner = AgentArtsPlanner("https://example.test/runtimes/test/invocations", "test")
        received_ids = []

        def workflow_reply(case_json, query):
            ids = {row["id"] for row in json.loads(case_json)["items"]}
            received_ids.append(ids)
            if ids == {"salt"}:
                return {"proposal": {"status": "insufficient"}, "audit": {"status": "reject"}}
            title = "番茄炒蛋" if "egg" in ids else "番茄豆腐"
            return {
                "proposal": {
                    "status": "ready", "title": title, "duration_min": 12, "servings": 2,
                    "used_items": [{"id": "tomato", "qty": 1, "unit": "个"}],
                    "steps": [{"title": "备料", "detail": "清理番茄后切块。", "minutes": 3}],
                },
                "audit": {"status": "pass"},
                "events": [{"agent": role, "text": "会诊结论"} for role in ROLES],
            }

        with mock.patch.object(AgentArtsPlanner, "from_env", return_value=planner), mock.patch.object(
            planner, "_post", side_effect=workflow_reply
        ), TestClient(create_app("agentarts")) as client:
            results = [run_case(client, case) for case in CASES]

        self.assertFalse([result for result in results if result["error"] or result["assert_failures"]])
        self.assertEqual(len(received_ids), 4)
        self.assertNotIn("rice", set().union(*received_ids))
        self.assertNotIn("egg", received_ids[2])
