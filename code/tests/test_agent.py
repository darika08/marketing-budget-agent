"""Integration checks against all published worked sample requests."""
from __future__ import annotations

import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
ROOT = CODE.parent
sys.path.insert(0, str(CODE))
from data_tools import DataRepository
from main import OUTPUT_COLUMNS, calculate_net_value, generate


class AgentIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = DataRepository(ROOT)

    def test_question_supplied_unit_value_restores_observed_net_value_status(self):
        metric = calculate_net_value({
            "primary": {"name": "net_value", "value": None, "unit": "USD", "status": "unavailable"},
            "settled_delivery_ids": ["delivery_fixture"],
            "pending_delivery_ids": [], "missing_report_delivery_ids": [],
            "qualifying_outcomes": 8, "spend_usd": 100,
        }, 22.0)
        self.assertEqual(metric["status"], "confirmed")
        self.assertEqual(metric["value"], 76.0)
        partial = calculate_net_value({
            "primary": {"name": "net_value", "value": None, "unit": "USD", "status": "unavailable"},
            "settled_delivery_ids": ["delivery_fixture"],
            "pending_delivery_ids": ["pending_fixture"], "missing_report_delivery_ids": [],
            "qualifying_outcomes": 8, "spend_usd": 100,
        }, 22.0)
        self.assertEqual(partial["status"], "partial_window")

    def test_all_worked_samples_obey_output_and_booking_contracts(self):
        source = self.repo.dataset_dir / "sample_marketing_requests.csv"
        with source.open(encoding="utf-8-sig", newline="") as f:
            requests = list(csv.DictReader(f))
        request_by_id = {r["case_id"]: r for r in requests}
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "sample_agent.csv"
            self.assertEqual(generate(source, output, self.repo, sample=True), len(requests))
            raw = output.read_bytes()
            self.assertNotIn(b"\r\n", raw)
            with output.open(encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                self.assertEqual(reader.fieldnames, OUTPUT_COLUMNS)
                rows = list(reader)
        self.assertEqual(len(rows), len(requests))
        self.assertEqual({r["case_id"] for r in rows}, set(request_by_id))

        for row in rows:
            request = request_by_id[row["case_id"]]
            budget = float(request["budget_usd"])
            scopes = {s["scope_id"]: s for s in self.repo.get_case_scopes(row["case_id"])}
            json_fields = ["allocations_json", "decision_metrics_json", "creative_recommendations_json",
                           "comparisons_json", "evidence_refs_json"]
            parsed = {}
            for field in json_fields:
                parsed[field] = json.loads(row[field])
                self.assertIsInstance(parsed[field], list, (row["case_id"], field))
                self.assertTrue(all(isinstance(x, dict) for x in parsed[field]))
            allocations = parsed["allocations_json"]
            self.assertAlmostEqual(sum(float(a["allocation_usd"]) for a in allocations)
                                   + float(row["unallocated_budget_usd"]), budget, places=2)
            by_scope = {}
            by_pair = {}
            campaign_ads = {a["ad_id"] for a in self.repo.get_ads(request["campaign_id"])}
            perf = self.repo.retrieve_performance(row["case_id"], request["as_of"],
                request["success_event"], request["secondary_metric"], objective=request["objective"], sample=True)
            allowed_ads = {d["ad_id"] for d in perf["deliveries"] if d["ad_source"] == "campaign"}
            for a in allocations:
                sid, aid = a["scope"]["scope_id"], a["ad_variant_id"]
                amount = float(a["allocation_usd"])
                self.assertIn(sid, scopes)
                self.assertEqual(scopes[sid]["eligible"], 1)
                self.assertIn(aid, campaign_ads & allowed_ads)
                by_scope[sid] = by_scope.get(sid, 0) + amount
                by_pair[(sid, aid)] = by_pair.get((sid, aid), 0) + amount
                limit = self.repo.get_ad_limits(sid, aid, request["as_of"])
                if limit and limit["max_spend_usd"] is not None:
                    self.assertLessEqual(by_pair[(sid, aid)], float(limit["max_spend_usd"]) + .011)
            for sid, amount in by_scope.items():
                self.assertLessEqual(amount, float(scopes[sid]["max_spend_usd"]) + .011)
            metrics = {(m["ad_variant_id"], m["scope"]["scope_id"]): m
                       for m in parsed["decision_metrics_json"]}
            for allocation in allocations:
                m = metrics[(allocation["ad_variant_id"], allocation["scope"]["scope_id"])]
                self.assertEqual(m["primary"]["status"], "confirmed")
                self.assertEqual(m["secondary"]["status"], "confirmed")
                self.assertIs(m["secondary"]["meets_limit"], True)
            for comparison in parsed["comparisons_json"]:
                if comparison["status"] == "analyzed":
                    self.assertTrue(comparison["comparison_id"])
                    self.assertTrue(comparison["arms"])
                    self.assertTrue(comparison["varied"])
                    self.assertTrue(comparison["held_fixed"])
            self.assertTrue(row["rationale"])


if __name__ == "__main__":
    unittest.main()
