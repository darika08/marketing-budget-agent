"""Reusable, cutoff-aware data access for the Orchestrate marketing dataset.

No allocation policy lives here: functions retrieve evidence and compute reported
metrics, while an eventual agent can make decisions using these results.
"""
from __future__ import annotations

import base64
import csv
import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

try:
    from PIL import Image
except ImportError:  # image inspection has a clear runtime error if Pillow is absent
    Image = None


class DataToolError(RuntimeError):
    """Raised when dataset inputs or an inspection dependency is invalid."""


@dataclass(frozen=True)
class MetricValue:
    name: str
    value: float | int | None
    unit: str
    status: str
    numerator: int | float | None = None
    denominator: int | float | None = None
    source_ids: tuple[str, ...] = ()
    note: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "value": self.value, "unit": self.unit,
                "status": self.status, "numerator": self.numerator,
                "denominator": self.denominator, "source_ids": list(self.source_ids),
                "note": self.note}


def _valid_date(value: str, field: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError) as exc:
        raise DataToolError(f"{field} must be an ISO date (YYYY-MM-DD): {value!r}") from exc


def _dict_rows(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    except sqlite3.Error as exc:
        raise DataToolError(f"SQLite query failed: {exc}") from exc


class DataRepository:
    """Read-only access to challenge CSV, SQLite, briefs, and creative files."""

    DATABASES = {
        "scopes": "case_scopes.sqlite",
        "deliveries": "delivery_report.sqlite",
        "ads": "ads.sqlite",
        "outcomes": "outcome_reports.sqlite",
        "secondary": "secondary_reports.sqlite",
        "limits": "ad_limits.sqlite",
        "ab_tests": "ab_tests.sqlite",
        "video_segments": "video_segment_metrics.sqlite",
    }

    def __init__(self, root: str | Path):
        root = Path(root).expanduser().resolve()
        self.dataset_dir = root if (root / "marketing_requests.csv").is_file() else root / "dataset"
        if not (self.dataset_dir / "marketing_requests.csv").is_file():
            raise DataToolError(f"Cannot find marketing_requests.csv under {root}")
        self.repo_dir = self.dataset_dir.parent
        for name, filename in self.DATABASES.items():
            path = self.dataset_dir / filename
            if not path.is_file():
                raise DataToolError(f"Missing {name} database: {path}")

    def _connect(self, key: str) -> sqlite3.Connection:
        try:
            path = (self.dataset_dir / self.DATABASES[key]).resolve()
            uri = path.as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
            # The challenge distributes related tables across separate SQLite files.
            # Attach each file read-only so case/delivery/ad joins use the real layout.
            for alias, filename in self.DATABASES.items():
                if alias == key:
                    continue
                attach_uri = (self.dataset_dir / filename).resolve().as_uri() + "?mode=ro"
                conn.execute(f'ATTACH DATABASE ? AS "{alias}"', (attach_uri,))
            return conn
        except (KeyError, sqlite3.Error, OSError) as exc:
            raise DataToolError(f"Cannot open {key} database: {exc}") from exc

    def _query(self, key: str, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        conn = self._connect(key)
        try:
            return _dict_rows(conn, sql, params)
        finally:
            conn.close()

    def requests(self, sample: bool = False) -> list[dict[str, str]]:
        filename = "sample_marketing_requests.csv" if sample else "marketing_requests.csv"
        path = self.dataset_dir / filename
        if not path.is_file():
            raise DataToolError(f"Missing request file: {path}")
        try:
            with path.open(encoding="utf-8-sig", newline="") as handle:
                return list(csv.DictReader(handle))
        except (OSError, csv.Error) as exc:
            raise DataToolError(f"Cannot read {path}: {exc}") from exc

    def get_request(self, case_id: str, sample: bool = False) -> dict[str, str]:
        for row in self.requests(sample=sample):
            if row.get("case_id") == case_id:
                return row
        raise DataToolError(f"Unknown case_id {case_id!r} in {'sample' if sample else 'scored'} requests")

    def get_campaign_brief(self, campaign_id: str) -> dict[str, str]:
        """Resolve brief by the Campaign ID embedded in its Markdown header."""
        folder = self.dataset_dir / "campaign_briefs"
        for path in sorted(folder.glob("*.md")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise DataToolError(f"Cannot read brief {path}: {exc}") from exc
            match = re.search(r"(?m)^\s*[-*]?\s*\*\*Campaign ID\*\*\s*`([^`]+)`", text)
            if match and match.group(1) == campaign_id:
                return {"campaign_id": campaign_id, "path": str(path), "text": text}
        raise DataToolError(f"No campaign brief contains Campaign ID {campaign_id!r}")

    def get_ads(self, campaign_id: str, ad_source: str | None = "campaign") -> list[dict[str, Any]]:
        """Retrieve campaign or peer creative catalog rows, including media paths."""
        if ad_source not in {"campaign", "peer", None}:
            raise DataToolError("ad_source must be 'campaign', 'peer', or None")
        sql = "SELECT * FROM ads WHERE campaign_id = ?"
        params: list[Any] = [campaign_id]
        if ad_source is not None:
            sql += " AND ad_source = ?"
            params.append(ad_source)
        sql += " ORDER BY ad_id"
        return self._query("ads", sql, params)

    def get_ad(self, ad_id: str) -> dict[str, Any] | None:
        rows = self._query("ads", "SELECT * FROM ads WHERE ad_id = ?", (ad_id,))
        return rows[0] if rows else None

    def get_case_scopes(self, case_id: str, eligible_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM case_scopes WHERE case_id = ?"
        if eligible_only:
            sql += " AND eligible = 1"
        sql += " ORDER BY scope_id"
        return self._query("scopes", sql, (case_id,))

    def get_ad_limits(self, scope_id: str, ad_id: str, as_of: str) -> dict[str, Any] | None:
        limits = self.get_ad_limits_for_pairs([(scope_id, ad_id)], as_of)
        return limits.get((scope_id, ad_id))

    def get_ad_limits_for_pairs(self, pairs: Sequence[tuple[str, str]],
                                as_of: str) -> dict[tuple[str, str], dict[str, Any]]:
        """Return the latest effective, published limit for each requested pair."""
        cutoff = _valid_date(as_of, "as_of")
        unique = list(dict.fromkeys(pairs))
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        for start in range(0, len(unique), 200):
            chunk = unique[start:start + 200]
            if not chunk:
                continue
            pair_clause = " OR ".join("(scope_id=? AND ad_id=?)" for _ in chunk)
            params: list[Any] = [value for pair in chunk for value in pair]
            params.extend((cutoff, cutoff))
            rows = self._query("limits", f"""
                SELECT * FROM ad_limits
                WHERE ({pair_clause}) AND effective_on<=? AND reported_on<=?
                ORDER BY reported_on DESC,effective_on DESC,limit_id DESC
            """, params)
            for row in rows:
                latest.setdefault((row["scope_id"], row["ad_id"]), row)
        return latest

    def _fetch_reports(self, key: str, table: str, delivery_ids: Sequence[str],
                       as_of: str, name_field: str | None = None,
                       name_value: str | None = None) -> list[dict[str, Any]]:
        cutoff = _valid_date(as_of, "as_of")
        ids = list(dict.fromkeys(delivery_ids))
        if not ids:
            return []
        # Keep the query bounded on SQLite builds with conservative parameter limits.
        all_rows: list[dict[str, Any]] = []
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            where = f"delivery_id IN ({placeholders}) AND reported_on <= ?"
            params: list[Any] = [*chunk, cutoff]
            if name_field and name_value is not None:
                where += f" AND {name_field} = ?"
                params.append(name_value)
            all_rows.extend(self._query(key, f"SELECT * FROM {table} WHERE {where}", params))
        # The latest published row is authoritative. A latest null value remains pending;
        # it is not silently replaced with an older snapshot.
        grouped: dict[tuple[Any, ...], dict[str, Any]] = {}
        for row in all_rows:
            key_fields = (row["delivery_id"], row.get("event", "") if table == "outcome_reports" else row.get("metric", ""), row.get("stage", "") if table == "outcome_reports" else "")
            previous = grouped.get(key_fields)
            if previous is None or (row["reported_on"], row.get("report_id", "")) > (previous["reported_on"], previous.get("report_id", "")):
                grouped[key_fields] = row
        return sorted(grouped.values(), key=lambda r: (r["delivery_id"], r.get("event", r.get("metric", "")), r["reported_on"]))

    def get_outcome_reports(self, delivery_ids: Sequence[str], as_of: str,
                            event: str | None = None) -> list[dict[str, Any]]:
        return self._fetch_reports("outcomes", "outcome_reports", delivery_ids, as_of,
                                   "event" if event is not None else None, event)

    def get_secondary_reports(self, delivery_ids: Sequence[str], as_of: str,
                              metric: str | None = None) -> list[dict[str, Any]]:
        return self._fetch_reports("secondary", "secondary_reports", delivery_ids, as_of,
                                   "metric" if metric is not None else None, metric)

    def get_deliveries(self, case_id: str, as_of: str, campaign_id: str | None = None,
                       eligible_only: bool = True,
                       ad_source: str | None = "campaign") -> list[dict[str, Any]]:
        cutoff = _valid_date(as_of, "as_of")
        clauses = ["s.case_id = ?", "d.delivery_date <= ?"]
        params: list[Any] = [case_id, cutoff]
        if eligible_only:
            clauses.append("s.eligible = 1")
        if campaign_id is not None:
            clauses.append("a.campaign_id = ?")
            params.append(campaign_id)
        if ad_source is not None:
            if ad_source not in {"campaign", "peer"}:
                raise DataToolError("ad_source must be 'campaign', 'peer', or None")
            clauses.append("a.ad_source = ?")
            params.append(ad_source)
        return self._query("deliveries", f"""
            SELECT d.*, s.case_id, s.country, s.region, s.audience, s.platform,
                   s.channel, s.device, s.os, s.language, s.age_band,
                   s.eligible, s.max_spend_usd,
                   a.campaign_id AS ad_campaign_id, a.ad_copy, a.cta, a.media_path,
                   a.ad_source, a.brand
            FROM delivery_report d
            JOIN scopes.case_scopes s ON s.scope_id = d.scope_id
            JOIN ads.ads a ON a.ad_id = d.ad_id
            WHERE {' AND '.join(clauses)}
            ORDER BY d.delivery_date, d.delivery_id
        """, params)

    def get_peer_deliveries(self, campaign_id: str, as_of: str) -> list[dict[str, Any]]:
        cutoff = _valid_date(as_of, "as_of")
        return self._query("deliveries", """
            SELECT d.*, s.country, s.region, s.audience, s.platform, s.channel,
                   s.device, s.os, s.language, s.age_band, a.campaign_id AS ad_campaign_id,
                   a.ad_copy, a.cta, a.media_path, a.ad_source, a.brand
            FROM delivery_report d JOIN scopes.case_scopes s ON s.scope_id=d.scope_id
            JOIN ads.ads a ON a.ad_id=d.ad_id
            WHERE s.case_id IS NULL AND a.campaign_id=? AND a.ad_source='peer'
              AND d.delivery_date<=?
            ORDER BY d.delivery_date,d.delivery_id
        """, (campaign_id, cutoff))

    def get_video_segments(self, delivery_ids: Sequence[str], as_of: str) -> list[dict[str, Any]]:
        cutoff = _valid_date(as_of, "as_of")
        ids = list(dict.fromkeys(delivery_ids))
        rows: list[dict[str, Any]] = []
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            if not chunk:
                continue
            marks = ",".join("?" for _ in chunk)
            rows.extend(self._query("video_segments", f"""
                SELECT * FROM video_segment_metrics
                WHERE delivery_id IN ({marks}) AND reported_on<=?
                ORDER BY delivery_id,segment_start_ms,reported_on
            """, [*chunk, cutoff]))
        return rows

    def get_ab_comparisons(self, case_id: str, as_of: str,
                           success_event: str | None = None,
                           secondary_metric: str | None = None) -> list[dict[str, Any]]:
        cutoff = _valid_date(as_of, "as_of")
        rows = self._query("ab_tests", """
            SELECT t.*, d.scope_id, d.delivery_date, d.impressions, d.clicks,
                   d.interactions, d.video_starts, d.spend_usd, d.ad_id,
                   s.region, s.country, s.audience, s.platform, s.channel,
                   s.device, s.os, s.language, s.age_band, s.eligible,
                   a.campaign_id AS ad_campaign_id, a.ad_copy, a.cta,
                   a.media_path, a.ad_source, a.brand
            FROM ab_tests t JOIN deliveries.delivery_report d ON d.delivery_id=t.delivery_id
            JOIN scopes.case_scopes s ON s.scope_id=d.scope_id
            JOIN ads.ads a ON a.ad_id=d.ad_id
            WHERE s.case_id=? AND s.eligible=1 AND d.delivery_date<=?
              AND t.reported_on<=?
            ORDER BY t.comparison_id,t.arm_id,d.delivery_id
        """, (case_id, cutoff, cutoff))
        ids = [r["delivery_id"] for r in rows]
        outcomes = self.get_outcome_reports(ids, cutoff, success_event) if success_event else []
        secondaries = self.get_secondary_reports(ids, cutoff, secondary_metric) if secondary_metric else []
        by_outcome = {r["delivery_id"]: r for r in outcomes}
        by_secondary = {r["delivery_id"]: r for r in secondaries}
        for row in rows:
            row["outcome_report"] = by_outcome.get(row["delivery_id"])
            row["secondary_report"] = by_secondary.get(row["delivery_id"])
        return rows

    def retrieve_performance(self, case_id: str, as_of: str,
                             success_event: str, secondary_metric: str,
                             campaign_id: str | None = None,
                             objective: str = "cost_per_outcome",
                             outcome_value_usd: float | None = None,
                             incentive_cost_usd: float | None = None,
                             sample: bool = False) -> dict[str, Any]:
        """Retrieve cutoff-valid records and grouped observed metrics by ad/scope."""
        request = self.get_request(case_id, sample=sample)
        campaign_id = campaign_id or request["campaign_id"]
        deliveries = self.get_deliveries(case_id, as_of, campaign_id=campaign_id)
        ids = [d["delivery_id"] for d in deliveries]
        outcomes = self.get_outcome_reports(ids, as_of, success_event)
        secondary = self.get_secondary_reports(ids, as_of, secondary_metric)
        outcome_map = {(r["delivery_id"], r["event"]): r for r in outcomes}
        secondary_map = {(r["delivery_id"], r["metric"]): r for r in secondary}
        limit_map = self.get_ad_limits_for_pairs(
            [(d["scope_id"], d["ad_id"]) for d in deliveries], as_of)
        for delivery in deliveries:
            delivery["outcome_report"] = outcome_map.get((delivery["delivery_id"], success_event))
            delivery["secondary_report"] = secondary_map.get((delivery["delivery_id"], secondary_metric))
            delivery["ad_limit"] = limit_map.get((delivery["scope_id"], delivery["ad_id"]))
        primary = calculate_primary_metrics(deliveries, objective, success_event,
                                            outcome_value_usd, incentive_cost_usd)
        secondary_metrics = calculate_secondary_metrics(deliveries, secondary_metric,
                                                         request["secondary_operator"],
                                                         float(request["secondary_limit_pct"]))
        return {"case_id": case_id, "campaign_id": campaign_id, "as_of": as_of,
                "success_event": success_event, "secondary_metric": secondary_metric,
                "deliveries": deliveries, "outcome_reports": outcomes,
                "secondary_reports": secondary, "primary_metrics": primary,
                "secondary_metrics": secondary_metrics}


def _groups(deliveries: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], list[Mapping[str, Any]]]:
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in deliveries:
        grouped[(str(row["ad_id"]), str(row["scope_id"]))].append(row)
    return grouped


def calculate_primary_metrics(deliveries: Sequence[Mapping[str, Any]], objective: str,
                              success_event: str, outcome_value_usd: float | None = None,
                              incentive_cost_usd: float | None = None) -> list[dict[str, Any]]:
    """Calculate observed metrics from delivery spend and latest cutoff-valid reports.

    Pending/missing outcome rows are excluded from confirmed totals and surfaced in
    `pending_delivery_ids`/status. A zero outcome count yields null cost per outcome.
    """
    if objective not in {"cost_per_outcome", "max_confirmed_outcomes", "net_value"}:
        raise DataToolError(f"Unsupported primary objective: {objective}")
    result = []
    for (ad_id, scope_id), rows in sorted(_groups(deliveries).items()):
        matched = [r for r in rows if (r.get("outcome_report") or {}).get("event") == success_event
                   and (r.get("outcome_report") or {}).get("stage") == "outcome"]
        settled = [r for r in matched if r["outcome_report"].get("count") is not None]
        pending = [r for r in matched if r["outcome_report"].get("count") is None]
        missing = [r for r in rows if r not in matched]
        spend = sum(float(r["spend_usd"]) for r in settled)
        outcomes = sum(int(r["outcome_report"]["count"]) for r in settled)
        sources = [r["outcome_report"]["report_id"] for r in settled]
        status = ("partial_window" if settled and (pending or missing) else "confirmed" if settled
                  else "pending" if pending else "unavailable")
        if objective == "cost_per_outcome":
            value = spend / outcomes if outcomes else None
            name, unit = "cost_per_outcome", "USD"
            note = "Spend and outcomes use the same deliveries with settled qualifying reports."
            numerator, denominator = spend, outcomes
        elif objective == "max_confirmed_outcomes":
            value, name, unit = outcomes, "max_confirmed_outcomes", "count"
            note = "Observed confirmed outcomes; compare only at comparable spend/exposure."
            numerator, denominator = outcomes, None
        else:
            if outcome_value_usd is None:
                value = None
                status = "unavailable"
                note = "Per-outcome value is not supplied to the calculation."
            else:
                per_outcome = float(outcome_value_usd) - float(incentive_cost_usd or 0.0)
                value = outcomes * per_outcome - spend
                note = "Observed qualifying value less applicable incentives and the same-delivery ad spend."
            name, unit, numerator, denominator = "net_value", "USD", value, None
        result.append({"ad_variant_id": ad_id, "scope": {"scope_id": scope_id},
                       "primary": MetricValue(name, value, unit, status, numerator,
                                               denominator, tuple(sources), note).as_dict(),
                       "spend_usd": spend, "qualifying_outcomes": outcomes,
                       "settled_delivery_ids": [r["delivery_id"] for r in settled],
                       "pending_delivery_ids": [r["delivery_id"] for r in pending],
                       "missing_report_delivery_ids": [r["delivery_id"] for r in missing],
                       "evidence_ids": sources})
    return result


def calculate_secondary_metrics(deliveries: Sequence[Mapping[str, Any]], metric: str,
                                operator: str, limit_pct: float) -> list[dict[str, Any]]:
    """Aggregate secondary numerators/denominators by ad/scope; never average rates."""
    if operator not in {"<=", "<", ">=", ">", "=="}:
        raise DataToolError(f"Unsupported comparison operator: {operator}")
    result = []
    for (ad_id, scope_id), rows in sorted(_groups(deliveries).items()):
        reports = [r.get("secondary_report") for r in rows]
        settled = [r for r in reports if r and r.get("metric") == metric
                   and r.get("numerator") is not None and r.get("denominator") not in (None, 0)]
        pending = [r for r in reports if r and r.get("metric") == metric
                   and r.get("numerator") is None]
        numerator = sum(int(r["numerator"]) for r in settled)
        denominator = sum(int(r["denominator"]) for r in settled)
        value = 100.0 * numerator / denominator if denominator else None
        if value is None:
            status = "pending" if pending else "unavailable"
        elif pending or len(settled) < len(rows):
            status = "partial_window"
        else:
            status = "confirmed"
        meets = None if value is None else {
            "<=": value <= limit_pct, "<": value < limit_pct,
            ">=": value >= limit_pct, ">": value > limit_pct,
            "==": value == limit_pct,
        }[operator]
        result.append({"ad_variant_id": ad_id, "scope": {"scope_id": scope_id},
                       "secondary": MetricValue(metric, value, "percent", status,
                                                 numerator if denominator else None,
                                                 denominator if denominator else None,
                                                 tuple(r["report_id"] for r in settled),
                                                 "Rate computed from pooled underlying counts.").as_dict(),
                       "operator": operator, "limit": limit_pct, "meets_limit": meets,
                       "pending_report_ids": [r["report_id"] for r in pending]})
    return result


def analyze_ab_comparisons(records: Sequence[Mapping[str, Any]], success_event: str,
                           secondary_metric: str, operator: str, limit_pct: float,
                           objective: str = "cost_per_outcome",
                           outcome_value_usd: float | None = None,
                           incentive_cost_usd: float | None = None) -> list[dict[str, Any]]:
    """Summarize supplied test arms using their cutoff-valid delivery/report records."""
    by_arm: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in records:
        by_arm[(row["comparison_id"], row["arm_id"])].append(row)
    comparisons: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (comparison_id, arm_id), rows in sorted(by_arm.items()):
        deliveries = []
        for row in rows:
            deliveries.append({**row, "outcome_report": row.get("outcome_report"),
                              "secondary_report": row.get("secondary_report")})
        primary = calculate_primary_metrics(deliveries, objective, success_event,
                                            outcome_value_usd, incentive_cost_usd)
        settled_rows = [r for r in rows if (r.get("outcome_report") or {}).get("stage") == "outcome"
                        and (r.get("outcome_report") or {}).get("event") == success_event
                        and (r.get("outcome_report") or {}).get("count") is not None]
        outcomes = sum(int(r["outcome_report"]["count"]) for r in settled_rows)
        settled_spend = sum(float(r["spend_usd"]) for r in settled_rows)
        sec_rows = [r["secondary_report"] for r in rows if r.get("secondary_report")
                    and r["secondary_report"].get("metric") == secondary_metric
                    and r["secondary_report"].get("numerator") is not None
                    and r["secondary_report"].get("denominator") not in (None, 0)]
        sec_num = sum(int(r["numerator"]) for r in sec_rows)
        sec_den = sum(int(r["denominator"]) for r in sec_rows)
        sec_pct = 100.0 * sec_num / sec_den if sec_den else None
        sec_meets = None if sec_pct is None else {
            "<=": sec_pct <= limit_pct, "<": sec_pct < limit_pct,
            ">=": sec_pct >= limit_pct, ">": sec_pct > limit_pct,
            "==": sec_pct == limit_pct,
        }[operator]
        arm_value = (settled_spend / outcomes if objective == "cost_per_outcome" and outcomes else
                     outcomes if objective == "max_confirmed_outcomes" else
                     outcomes * (float(outcome_value_usd) - float(incentive_cost_usd or 0.0)) - settled_spend
                     if objective == "net_value" and outcome_value_usd is not None else None)
        comparisons[comparison_id].append({
            "arm_id": arm_id, "delivery_ids": [r["delivery_id"] for r in rows],
            "ad_ids": list(dict.fromkeys(r["ad_id"] for r in rows)),
            "spend_usd_settled": settled_spend, "qualifying_outcomes": outcomes,
            "primary": {"name": objective, "value": arm_value,
                        "unit": "USD" if objective in {"cost_per_outcome", "net_value"} else "count",
                        "status": "confirmed" if settled_rows and len(settled_rows) == len(rows)
                                  else "partial_window" if settled_rows else "pending" if rows else "unavailable",
                        "source_ids": [r["outcome_report"]["report_id"] for r in settled_rows]},
            "secondary": {"metric": secondary_metric,
                          "value_pct": sec_pct,
                          "numerator": sec_num if sec_den else None,
                          "denominator": sec_den if sec_den else None,
                          "meets_limit": sec_meets,
                          "report_ids": [((r.get("secondary_report") or {}).get("report_id"))
                                         for r in rows if r.get("secondary_report")]},
            "assignment_method": list(dict.fromkeys(r["assignment_method"] for r in rows)),
            "changed_element": list(dict.fromkeys(r["changed_element"] for r in rows)),
            "held_fixed": list(dict.fromkeys(r["held_fixed"] for r in rows)),
            "reported_on": max(r["reported_on"] for r in rows),
            "outcome_report_ids": [((r.get("outcome_report") or {}).get("report_id"))
                                   for r in rows if r.get("outcome_report")],
            "pending_delivery_ids": [r["delivery_id"] for r in rows
                                     if r.get("outcome_report") is not None
                                     and r["outcome_report"].get("count") is None],
            "missing_outcome_delivery_ids": [r["delivery_id"] for r in rows
                                             if r.get("outcome_report") is None],
        })
    return [{"comparison_id": comparison_id, "arms": arms,
             "source_ids": [comparison_id] + [r["delivery_id"] for r in records
                                              if r["comparison_id"] == comparison_id]}
            for comparison_id, arms in sorted(comparisons.items())]


def _resolve_media(repo: DataRepository, media_path: str) -> Path:
    path = (repo.dataset_dir / media_path).resolve()
    try:
        path.relative_to(repo.dataset_dir.resolve())
    except ValueError as exc:
        raise DataToolError("media_path resolves outside dataset directory") from exc
    if not path.is_file():
        raise DataToolError(f"Creative file does not exist: {path}")
    return path


def inspect_image(repo: DataRepository, media_path: str,
                  max_size: tuple[int, int] = (768, 768)) -> dict[str, Any]:
    """Return actual image dimensions and a resized JPEG data URI for visual review."""
    if Image is None:
        raise DataToolError("Pillow is required for image inspection; install code/requirements.txt")
    path = _resolve_media(repo, media_path)
    try:
        with Image.open(path) as source:
            info = {"media_path": media_path, "format": source.format,
                    "width": source.width, "height": source.height, "mode": source.mode}
            image = source.convert("RGB")
            image.thumbnail(max_size)
            stream = BytesIO()
            image.save(stream, format="JPEG", quality=85)
            info["thumbnail_data_uri"] = "data:image/jpeg;base64," + base64.b64encode(stream.getvalue()).decode("ascii")
            return info
    except Exception as exc:
        if isinstance(exc, DataToolError):
            raise
        raise DataToolError(f"Cannot decode image {media_path}: {exc}") from exc


def inspect_ad_creative(repo: DataRepository, ad: Mapping[str, Any],
                         timestamps_seconds: Sequence[float] = (),
                         ffmpeg: str | None = None, ffprobe: str | None = None) -> dict[str, Any]:
    """Inspect the attached asset for one catalog row; return copy/CTA context too."""
    media_path = str(ad.get("media_path") or "")
    media_paths = [line.strip() for line in media_path.splitlines() if line.strip()]
    base = {"ad_id": ad.get("ad_id"), "campaign_id": ad.get("campaign_id"),
            "brand": ad.get("brand"), "ad_copy": ad.get("ad_copy"),
            "cta": ad.get("cta"), "media_path": media_path}
    if not media_paths:
        return {**base, "media_status": "no_attachment", "inspection": None}
    inspected = []
    kinds = []
    for item in media_paths:
        suffix = Path(item).suffix.lower()
        if suffix in {".jpg", ".jpeg", ".png", ".webp"}:
            inspection, kind = inspect_image(repo, item), "image"
        elif suffix in {".mp4", ".mov", ".m4v", ".webm"}:
            inspection, kind = inspect_video(repo, item, timestamps_seconds, ffmpeg, ffprobe), "video"
        else:
            raise DataToolError(f"Unsupported creative file type: {suffix or '(none)'}")
        inspected.append(inspection)
        kinds.append(kind)
    return {**base, "media_status": "inspected", "media_type": kinds[0] if len(set(kinds)) == 1 else "mixed",
            "inspection": inspected[0], "inspections": inspected}


def inspect_video(repo: DataRepository, media_path: str,
                  timestamps_seconds: Sequence[float] = (), ffmpeg: str | None = None,
                  ffprobe: str | None = None, max_size: tuple[int, int] = (768, 768)) -> dict[str, Any]:
    """Probe a video and extract actual frames as data URIs at requested offsets.

    FFmpeg and ffprobe must be on PATH or passed explicitly. Requested timestamps are
    relative to the original video. The function does not infer scene semantics.
    """
    path = _resolve_media(repo, media_path)
    ffmpeg_bin, ffprobe_bin = ffmpeg or shutil.which("ffmpeg"), ffprobe or shutil.which("ffprobe")
    if not ffmpeg_bin or not ffprobe_bin:
        raise DataToolError("Video inspection requires ffmpeg and ffprobe on PATH or explicit executable paths")
    try:
        probe = subprocess.run([ffprobe_bin, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
                               capture_output=True, text=True, check=False)
    except OSError as exc:
        raise DataToolError(f"Cannot execute ffprobe {ffprobe_bin!r}: {exc}") from exc
    if probe.returncode:
        raise DataToolError(f"ffprobe failed for {media_path}: {probe.stderr.strip()}")
    metadata = json.loads(probe.stdout)
    frames = []
    for timestamp in timestamps_seconds:
        if timestamp < 0:
            raise DataToolError("Video timestamps must be nonnegative")
        try:
            frame = subprocess.run([ffmpeg_bin, "-v", "error", "-ss", str(timestamp), "-i", str(path),
                                    "-frames:v", "1", "-vf", f"scale={max_size[0]}:{max_size[1]}:force_original_aspect_ratio=decrease",
                                    "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
                                   capture_output=True, check=False)
        except OSError as exc:
            raise DataToolError(f"Cannot execute ffmpeg {ffmpeg_bin!r}: {exc}") from exc
        if frame.returncode or not frame.stdout:
            raise DataToolError(f"ffmpeg could not extract frame at {timestamp}s from {media_path}: {frame.stderr.decode(errors='replace').strip()}")
        frames.append({"timestamp_seconds": timestamp,
                       "data_uri": "data:image/jpeg;base64," + base64.b64encode(frame.stdout).decode("ascii")})
    return {"media_path": media_path, "metadata": metadata, "frames": frames}
