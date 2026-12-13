from __future__ import annotations

import base64
import csv
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data_tools import (DataRepository, DataToolError, analyze_ab_comparisons,
                        calculate_primary_metrics, calculate_secondary_metrics,
                        inspect_ad_creative, inspect_image, inspect_video)


class DataToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "dataset"
        self.data.mkdir()
        (self.data / "campaign_briefs").mkdir()
        (self.data / "media").mkdir()
        with (self.data / "marketing_requests.csv").open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["case_id", "campaign_id", "as_of", "secondary_operator", "secondary_limit_pct"])
            writer.writeheader()
            writer.writerow({"case_id": "fixture_case", "campaign_id": "campaign_fixture", "as_of": "2026-05-10", "secondary_operator": "<=", "secondary_limit_pct": "16"})
        (self.data / "campaign_briefs" / "fixture.md").write_text(
            "# Fixture brand\n\n- **Campaign ID** `campaign_fixture`\n\nBrief content.\n", encoding="utf-8")
        self._create_databases()
        self.repo = DataRepository(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def _create_databases(self):
        schemas = {
            "case_scopes": """CREATE TABLE case_scopes(scope_id TEXT PRIMARY KEY,case_id TEXT,country TEXT,region TEXT,audience TEXT,platform TEXT,channel TEXT,device TEXT,os TEXT,language TEXT,age_band TEXT,eligible INTEGER,max_spend_usd REAL)""",
            "delivery_report": """CREATE TABLE delivery_report(delivery_id TEXT PRIMARY KEY,scope_id TEXT,delivery_date TEXT,impressions INTEGER,clicks INTEGER,interactions INTEGER,video_starts INTEGER,spend_usd REAL,ad_id TEXT)""",
            "ads": """CREATE TABLE ads(ad_id TEXT PRIMARY KEY,campaign_id TEXT,ad_copy TEXT,cta TEXT,media_path TEXT,ad_source TEXT,brand TEXT)""",
            "outcome_reports": """CREATE TABLE outcome_reports(report_id TEXT PRIMARY KEY,delivery_id TEXT,event TEXT,stage TEXT,count INTEGER,reported_on TEXT,settles_on TEXT,measurement_definition TEXT)""",
            "secondary_reports": """CREATE TABLE secondary_reports(report_id TEXT PRIMARY KEY,delivery_id TEXT,metric TEXT,numerator INTEGER,denominator INTEGER,window_days INTEGER,reported_on TEXT,settles_on TEXT)""",
            "ad_limits": """CREATE TABLE ad_limits(limit_id TEXT PRIMARY KEY,scope_id TEXT,ad_id TEXT,max_spend_usd REAL,remaining_capacity INTEGER,effective_on TEXT,reported_on TEXT,reason TEXT)""",
            "ab_tests": """CREATE TABLE ab_tests(comparison_id TEXT,arm_id TEXT,delivery_id TEXT,assignment_method TEXT,changed_element TEXT,held_fixed TEXT,reported_on TEXT,PRIMARY KEY(comparison_id,arm_id,delivery_id))""",
            "video_segment_metrics": """CREATE TABLE video_segment_metrics(segment_report_id TEXT PRIMARY KEY,delivery_id TEXT,segment_start_ms INTEGER,segment_end_ms INTEGER,playbacks_at_start INTEGER,playbacks_at_end INTEGER,cta_clicks INTEGER,reported_on TEXT)""",
        }
        filenames = {"case_scopes": "case_scopes.sqlite", "delivery_report": "delivery_report.sqlite",
                     "ads": "ads.sqlite", "outcome_reports": "outcome_reports.sqlite",
                     "secondary_reports": "secondary_reports.sqlite", "ad_limits": "ad_limits.sqlite",
                     "ab_tests": "ab_tests.sqlite", "video_segment_metrics": "video_segment_metrics.sqlite"}
        for name, schema in schemas.items():
            con = sqlite3.connect(self.data / filenames[name])
            con.execute(schema)
            if name == "case_scopes":
                con.executemany("INSERT INTO case_scopes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", [
                    ("scope_ok", "fixture_case", "US", "North", "Adults", "Network", "feed", "mobile", "iOS", "en", "18+", 1, 120),
                    ("scope_no", "fixture_case", "US", "South", "Adults", "Network", "feed", "mobile", "iOS", "en", "18+", 0, 100),
                    ("scope_peer", None, "US", "North", "Adults", "Network", "feed", "mobile", "iOS", "en", "18+", None, None),
                ])
            elif name == "ads":
                con.executemany("INSERT INTO ads VALUES(?,?,?,?,?,?,?)", [
                    ("ad_fixture", "campaign_fixture", "Example copy", "Learn more", "media/test.jpg", "campaign", "Fixture"),
                    ("ad_pending", "campaign_fixture", "Pending copy", "Learn more", "", "campaign", "Fixture"),
                    ("ad_missing", "campaign_fixture", "No report copy", "Learn more", "", "campaign", "Fixture"),
                    ("ad_peer", "campaign_fixture", "Peer copy", "Learn more", "", "peer", "Peer"),
                ])
            elif name == "delivery_report":
                rows = []
                for did, sid, day, ad, spend in [
                    ("delivery_a", "scope_ok", "2026-05-01", "ad_fixture", 100),
                    ("delivery_b", "scope_ok", "2026-05-02", "ad_fixture", 100),
                    ("delivery_pending", "scope_ok", "2026-05-03", "ad_pending", 25),
                    ("delivery_missing", "scope_ok", "2026-05-04", "ad_missing", 15),
                    ("delivery_ineligible", "scope_no", "2026-05-01", "ad_fixture", 50),
                    ("delivery_future", "scope_ok", "2026-05-11", "ad_fixture", 40),
                    ("delivery_peer", "scope_peer", "2026-05-03", "ad_peer", 20),
                ]:
                    rows.append((did, sid, day, 1000, 20, 10, 100, spend, ad))
                con.executemany("INSERT INTO delivery_report VALUES(?,?,?,?,?,?,?,?,?)", rows)
            elif name == "outcome_reports":
                con.executemany("INSERT INTO outcome_reports VALUES(?,?,?,?,?,?,?,?)", [
                    ("out_a", "delivery_a", "qualified_event", "outcome", 10, "2026-05-04", None, "Unique confirmed outcomes"),
                    ("out_b", "delivery_b", "qualified_event", "outcome", 10, "2026-05-04", None, "Unique confirmed outcomes"),
                    ("out_old", "delivery_a", "qualified_event", "outcome", 8, "2026-05-03", None, "Old snapshot"),
                    ("out_future", "delivery_a", "qualified_event", "outcome", 99, "2026-05-12", None, "Not yet published"),
                    ("out_pending", "delivery_pending", "qualified_event", "outcome", None, "2026-05-05", "2026-05-15", "Pending"),
                    ("funnel_a", "delivery_a", "signup", "funnel", 40, "2026-05-04", None, "Funnel step"),
                ])
            elif name == "secondary_reports":
                con.executemany("INSERT INTO secondary_reports VALUES(?,?,?,?,?,?,?,?)", [
                    ("sec_a", "delivery_a", "bad_rate", 1, 10, 7, "2026-05-04", None),
                    ("sec_b", "delivery_b", "bad_rate", 2, 10, 7, "2026-05-04", None),
                    ("sec_pending", "delivery_pending", "bad_rate", None, 5, 7, "2026-05-05", "2026-05-15"),
                ])
            elif name == "ad_limits":
                con.executemany("INSERT INTO ad_limits VALUES(?,?,?,?,?,?,?,?)", [
                    ("limit_old", "scope_ok", "ad_fixture", 80, 20, "2026-04-01", "2026-04-01", "old cap"),
                    ("limit_current", "scope_ok", "ad_fixture", 60, 15, "2026-05-01", "2026-05-02", "current cap"),
                    ("limit_future", "scope_ok", "ad_fixture", 1, 1, "2026-05-11", "2026-05-11", "future cap"),
                ])
            elif name == "ab_tests":
                con.executemany("INSERT INTO ab_tests VALUES(?,?,?,?,?,?,?)", [
                    ("comparison_fixture", "arm_control", "delivery_a", "randomized", "current copy", "same audience, offer, placement", "2026-05-05"),
                    ("comparison_fixture", "arm_variant", "delivery_b", "randomized", "new copy opening", "same audience, offer, placement", "2026-05-05"),
                    ("comparison_future", "arm_control", "delivery_a", "randomized", "future", "same", "2026-05-12"),
                ])
            elif name == "video_segment_metrics":
                con.executemany("INSERT INTO video_segment_metrics VALUES(?,?,?,?,?,?,?,?)", [
                    ("segment_a", "delivery_a", 3000, 4000, 100, 70, 5, "2026-05-05"),
                    ("segment_future", "delivery_a", 4000, 5000, 70, 30, 8, "2026-05-12"),
                ])
            con.commit()
            con.close()
        try:
            from PIL import Image
            Image.new("RGB", (32, 20), color=(20, 90, 160)).save(self.data / "media" / "test.jpg")
        except ImportError:
            pass

    def test_request_brief_and_scope_retrieval(self):
        request = self.repo.get_request("fixture_case")
        self.assertEqual(request["campaign_id"], "campaign_fixture")
        self.assertIn("Brief content", self.repo.get_campaign_brief("campaign_fixture")["text"])
        self.assertEqual([a["ad_id"] for a in self.repo.get_ads("campaign_fixture")], ["ad_fixture", "ad_missing", "ad_pending"])
        self.assertEqual(self.repo.get_ad("ad_fixture")["campaign_id"], "campaign_fixture")
        self.assertEqual([s["scope_id"] for s in self.repo.get_case_scopes("fixture_case", True)], ["scope_ok"])

    def test_cutoffs_eligibility_limits_and_reports(self):
        deliveries = self.repo.get_deliveries("fixture_case", "2026-05-10", campaign_id="campaign_fixture")
        self.assertEqual({r["delivery_id"] for r in deliveries}, {"delivery_a", "delivery_b", "delivery_pending", "delivery_missing"})
        self.assertEqual(self.repo.get_ad_limits("scope_ok", "ad_fixture", "2026-05-10")["limit_id"], "limit_current")
        outcomes = self.repo.get_outcome_reports(["delivery_a", "delivery_pending"], "2026-05-10", "qualified_event")
        self.assertEqual({r["report_id"] for r in outcomes}, {"out_a", "out_pending"})
        pending = next(r for r in outcomes if r["delivery_id"] == "delivery_pending")
        self.assertIsNone(pending["count"])
        self.assertEqual(self.repo.get_outcome_reports(["delivery_a"], "2026-05-10", "absent_event"), [])
        self.assertEqual([r["segment_report_id"] for r in self.repo.get_video_segments(["delivery_a"], "2026-05-10")], ["segment_a"])

    def test_performance_calculations_use_counts_and_preserve_pending(self):
        result = self.repo.retrieve_performance("fixture_case", "2026-05-10", "qualified_event", "bad_rate")
        a = next(r for r in result["primary_metrics"] if r["ad_variant_id"] == "ad_fixture")
        self.assertEqual(a["spend_usd"], 200)
        self.assertEqual(a["qualifying_outcomes"], 20)
        self.assertEqual(a["primary"]["value"], 10)
        sec = next(r for r in result["secondary_metrics"] if r["ad_variant_id"] == "ad_fixture")
        self.assertEqual(sec["secondary"]["value"], 15)
        self.assertTrue(sec["meets_limit"])
        pending = next(r for r in result["primary_metrics"] if r["ad_variant_id"] == "ad_pending")
        self.assertEqual(pending["primary"]["status"], "pending")
        self.assertIsNone(pending["primary"]["value"])
        missing = next(r for r in result["primary_metrics"] if r["ad_variant_id"] == "ad_missing")
        self.assertEqual(missing["primary"]["status"], "unavailable")
        self.assertEqual(missing["missing_report_delivery_ids"], ["delivery_missing"])
        pending_sec = next(r for r in result["secondary_metrics"] if r["ad_variant_id"] == "ad_pending")
        self.assertEqual(pending_sec["secondary"]["status"], "pending")
        missing_sec = next(r for r in result["secondary_metrics"] if r["ad_variant_id"] == "ad_missing")
        self.assertEqual(missing_sec["secondary"]["status"], "unavailable")

    def test_completed_comparison_joins_evidence_and_respects_cutoff(self):
        rows = self.repo.get_ab_comparisons("fixture_case", "2026-05-10", "qualified_event", "bad_rate")
        self.assertEqual({r["comparison_id"] for r in rows}, {"comparison_fixture"})
        analysis = analyze_ab_comparisons(rows, "qualified_event", "bad_rate", "<=", 16)
        self.assertEqual(len(analysis[0]["arms"]), 2)
        self.assertEqual(analysis[0]["arms"][0]["primary"]["value"], 10)
        self.assertTrue(analysis[0]["arms"][0]["secondary"]["meets_limit"])
        self.assertIn("out_a", analysis[0]["arms"][0]["outcome_report_ids"])

    def test_peer_retrieval_and_visual_inspection(self):
        peers = self.repo.get_peer_deliveries("campaign_fixture", "2026-05-10")
        self.assertEqual([r["delivery_id"] for r in peers], ["delivery_peer"])
        try:
            result = inspect_image(self.repo, "media/test.jpg")
        except DataToolError as exc:
            if "Pillow is required" in str(exc):
                self.skipTest(str(exc))
            raise
        self.assertEqual((result["width"], result["height"]), (32, 20))
        self.assertTrue(base64.b64decode(result["thumbnail_data_uri"].split(",", 1)[1]))
        creative = inspect_ad_creative(self.repo, self.repo.get_ad("ad_fixture"))
        self.assertEqual(creative["media_type"], "image")
        multi = inspect_ad_creative(self.repo, {**self.repo.get_ad("ad_fixture"),
                                                "media_path": "media/test.jpg\nmedia/test.jpg"})
        self.assertEqual(len(multi["inspections"]), 2)
        no_media = inspect_ad_creative(self.repo, self.repo.get_ad("ad_pending"))
        self.assertEqual(no_media["media_status"], "no_attachment")
        with self.assertRaises(DataToolError):
            inspect_video(self.repo, "media/test.jpg", ffmpeg="missing-ffmpeg", ffprobe="missing-ffprobe")

    def test_invalid_cutoff_and_unsupported_objective_raise_clear_errors(self):
        with self.assertRaises(DataToolError):
            self.repo.get_deliveries("fixture_case", "not-a-date")
        with self.assertRaises(DataToolError):
            calculate_primary_metrics([], "clicks", "qualified_event")
        with self.assertRaises(DataToolError):
            calculate_secondary_metrics([], "bad_rate", "approximately", 10)


if __name__ == "__main__":
    unittest.main()
