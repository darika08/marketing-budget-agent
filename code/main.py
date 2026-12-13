"""Evidence-first marketing budget allocator. Run: python code/main.py"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Mapping, Sequence

try:
    from data_tools import DataRepository, DataToolError, analyze_ab_comparisons, inspect_ad_creative
except ImportError:
    from code.data_tools import DataRepository, DataToolError, analyze_ab_comparisons, inspect_ad_creative

OUTPUT_COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
                  "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


class AgentError(RuntimeError):
    pass


def number(value: Any, default: float | None = None) -> float | None:
    if value in (None, ""):
        return default
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _signed_values(question: str) -> dict[str, float]:
    pattern = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)"
                         r"(?:\s+per\s+(?:qualifying\s+)?(?:unit|order|purchase|outcome|item))?"
                         r"\s+(?:for|on|to)\s+(ad[_-][\w-]+)", re.I)
    return {m.group(2).lower().replace("-", "_"): float(m.group(1).replace(",", ""))
            for m in pattern.finditer(question)}


def _test_intent(question: str) -> bool:
    q = question.lower()
    return bool(re.search(r"\b(?:propose|design|draft|run|recommend|plan|follow[- ]up|controlled)\b.{0,100}"
                          r"\b(?:a/b\s+)?(?:test|experiment)\b", q, re.S)
                or re.search(r"\b(?:a/b\s+)?(?:test|experiment)\b.{0,70}"
                             r"\b(?:propose|design|draft|follow[- ]up|opening|opener|framing|message|creative|copy)\b", q, re.S)
                or re.search(r"\btestable\s+(?:sentence|message|copy|idea|change)\b|\bfuture\s+test\b", q))


def _varied(question: str, completed: Sequence[Mapping[str, Any]]) -> str:
    q = question.lower()
    for terms, label in [(("single-cup", "single cup", "cup framing"), "single-cup framing"),
                         (("opening", "opener", "first frame"), "opening scene"),
                         (("verification", "starter tests", "run the tests"), "opening verification instruction"),
                         (("language", "translation"), "ad copy language"),
                         (("cta", "call to action"), "CTA label")]:
        if any(term in q for term in terms):
            return label
    for c in completed:
        for arm in c.get("arm_results", []):
            if arm.get("changed_element"):
                return arm["changed_element"][0]
    return "one creative element named in the request"


def _test_prices(question: str) -> tuple[float | None, float]:
    arm = re.search(r"\$\s*([\d,]+(?:\.\d+)?)\s*(?:of\s+media\s+)?(?:for\s+each|per)\s+arm\b", question, re.I)
    if not arm:
        arm = re.search(r"each\s+arm\s+(?:costs?|is\s+\$)\s*\$?\s*([\d,]+(?:\.\d+)?)", question, re.I)
    fee = re.search(r"\$\s*([\d,]+(?:\.\d+)?)\s+(?:one[- ]time\s+)?(?:test\s+)?fees?\b", question, re.I)
    return (float(arm.group(1).replace(",", "")) if arm else None,
            float(fee.group(1).replace(",", "")) if fee else 0.0)


def _stamp(seconds: float) -> str:
    mins, secs = divmod(int(seconds), 60)
    return f"{mins:02d}:{secs:02d}"


def _design_changes(arms: Sequence[Mapping[str, Any]]) -> list[str]:
    """Condense test-design prose to the sentence naming the changed element."""
    found = []
    for arm in arms:
        for text in arm.get("changed_element", []):
            for sentence in re.split(r"(?<=[.!?])\s+", str(text)):
                sentence = sentence.strip()
                if re.search(r"\b(changed|added|removed|switched|replaced|varied)\b", sentence, re.I):
                    sentence = re.sub(r"^(?:This is the .*?\.\s*)", "", sentence, flags=re.I)
                    if sentence and sentence not in found:
                        found.append(sentence)
    return found


def _held_conditions(arms: Sequence[Mapping[str, Any]]) -> list[str]:
    """Extract the shared-condition clause when the source describes one."""
    result = []
    for arm in arms:
        for text in arm.get("held_fixed", []):
            match = re.search(r"(?:both arms shared|held fixed|matched conditions?:)\s*(.+?)(?:\.|$)",
                              str(text), re.I)
            value = match.group(1).strip() if match else str(text).strip()
            if value and value not in result:
                result.append(value)
    return result


def calculate_net_value(primary_row: Mapping[str, Any], unit_value: float | None,
                        incentive_cost: float = 0.0) -> dict[str, Any]:
    """Compute net contribution from settled outcomes even when CSV value is blank.

    A case question can supply signed per-ad terms. In that case the metric tool's
    initial `unavailable` can mean only that the CSV field is blank, not that outcome
    evidence is missing. Reconstruct status from the retrieved delivery report IDs.
    """
    base = dict(primary_row["primary"])
    if unit_value is None:
        base.update(value=None, status="unavailable", note="No signed per-outcome value is available for this ad.")
        return base
    settled = primary_row.get("settled_delivery_ids", [])
    pending = primary_row.get("pending_delivery_ids", [])
    missing = primary_row.get("missing_report_delivery_ids", [])
    if settled:
        status = "partial_window" if pending or missing else "confirmed"
    elif pending:
        status = "pending"
    else:
        status = "unavailable"
    base.update(value=(primary_row["qualifying_outcomes"] * (unit_value - incentive_cost)
                       - primary_row["spend_usd"] if status in {"confirmed", "partial_window"} else None),
                status=status,
                note="Qualifying units × signed unit value, less applicable incentive and observed ad spend.")
    return base


class MarketingAgent:
    def __init__(self, repo: DataRepository):
        self.repo = repo

    def build_plan(self, request: Mapping[str, Any], sample: bool = False) -> dict[str, Any]:
        case_id, campaign_id, as_of = request["case_id"], request["campaign_id"], request["as_of"]
        objective, event = request["objective"], request["success_event"]
        secondary_name = request["secondary_metric"]
        operator = request["secondary_operator"]
        limit_pct = number(request.get("secondary_limit_pct"), 0.0) or 0.0
        budget = max(0.0, number(request.get("budget_usd"), 0.0) or 0.0)
        self.repo.get_campaign_brief(campaign_id)  # Resolve and validate the client brief.
        scopes = self.repo.get_case_scopes(case_id)
        scope_by_id = {s["scope_id"]: s for s in scopes}
        perf = self.repo.retrieve_performance(
            case_id, as_of, event, secondary_name, campaign_id=campaign_id, objective=objective,
            outcome_value_usd=number(request.get("outcome_value_usd")),
            incentive_cost_usd=number(request.get("incentive_cost_usd")), sample=sample)
        per_ad_values = _signed_values(str(request.get("question", "")))
        pmap = {(x["ad_variant_id"], x["scope"]["scope_id"]): x for x in perf["primary_metrics"]}
        smap = {(x["ad_variant_id"], x["scope"]["scope_id"]): x for x in perf["secondary_metrics"]}
        by_delivery = defaultdict(list)
        for d in perf["deliveries"]:
            by_delivery[(d["ad_id"], d["scope_id"])].append(d)

        decision_metrics, eligible_candidates = [], []
        for key in sorted(pmap):
            prow, srow = pmap[key], smap.get(key)
            scope = scope_by_id.get(key[1])
            if not srow or not scope or scope.get("eligible") != 1:
                continue
            primary = dict(prow["primary"])
            if objective == "net_value":
                unit_value = per_ad_values.get(key[0].lower(), number(request.get("outcome_value_usd")))
                incentive = number(request.get("incentive_cost_usd"), 0.0) or 0.0
                primary = calculate_net_value(prow, unit_value, incentive)
                if primary.get("value") is not None:
                    primary["value"] = round(primary["value"], 4)
            secondary = dict(srow["secondary"])
            metric = {"ad_variant_id": key[0], "scope": {"scope_id": key[1]},
                      "spend_usd": round(prow["spend_usd"], 2),
                      "qualifying_outcomes": prow["qualifying_outcomes"],
                      "primary": primary,
                      "secondary": {**secondary, "operator": operator, "limit": limit_pct,
                                    "meets_limit": srow["meets_limit"]}}
            if prow.get("pending_delivery_ids"):
                metric["pending_delivery_ids"] = prow["pending_delivery_ids"]
            if prow.get("missing_report_delivery_ids"):
                metric["missing_report_delivery_ids"] = prow["missing_report_delivery_ids"]
            decision_metrics.append(metric)

            # Do not fund immature or unverified cohorts; pending is not a pass.
            if primary.get("status") != "confirmed" or secondary.get("status") != "confirmed" or srow.get("meets_limit") is not True:
                continue
            if objective in {"cost_per_outcome", "net_value"} and primary.get("value") is None:
                continue
            rows = by_delivery[key]
            ad_limit = self.repo.get_ad_limits(key[1], key[0], as_of)
            caps = [number(scope.get("max_spend_usd"), 0.0) or 0.0]
            if ad_limit:
                ad_cap = number(ad_limit.get("max_spend_usd"))
                if ad_cap is not None:
                    caps.append(ad_cap)
                capacity = number(ad_limit.get("remaining_capacity"))
                if capacity is not None:
                    # Capacity is units; convert only with observed qualifying unit economics.
                    count, spend = prow["qualifying_outcomes"], prow["spend_usd"]
                    caps.append(capacity * spend / count if count > 0 else 0.0)
            cap = min(caps) if caps else 0.0
            if cap <= 0:
                continue
            if objective == "cost_per_outcome":
                score = -float(primary["value"])
            elif objective == "net_value":
                score = float(primary["value"]) / max(prow["spend_usd"], .01)
            else:
                score = float(primary["value"])
            value = secondary.get("value")
            cushion = ((limit_pct - value) if operator in {"<=", "<"} else (value - limit_pct)) if value is not None else 0.0
            eligible_candidates.append({"ad_variant_id": key[0], "scope_id": key[1], "scope": scope,
                "cap": cap, "score": score, "cushion": cushion, "limit": ad_limit,
                "rows": rows, "primary": primary, "secondary": secondary,
                "spend": prow["spend_usd"], "outcomes": prow["qualifying_outcomes"]})

        allocations, used_scope = [], defaultdict(float)
        eligible_candidates.sort(key=lambda c: (-c["score"], -c["cushion"], c["scope_id"], c["ad_variant_id"]))
        remaining = budget
        for c in eligible_candidates:
            scope_room = max(0.0, (number(c["scope"].get("max_spend_usd"), 0.0) or 0.0) - used_scope[c["scope_id"]])
            amount = round(min(remaining, c["cap"], scope_room) + 1e-9, 2)
            if amount <= 0:
                continue
            allocations.append({"ad_variant_id": c["ad_variant_id"], "scope": {"scope_id": c["scope_id"]},
                                "allocation_usd": amount})
            used_scope[c["scope_id"]] += amount
            remaining = round(remaining - amount, 2)
        unallocated = round(budget - sum(x["allocation_usd"] for x in allocations), 2)

        comparisons = self._completed_tests(request)
        creative = self._creative(request, eligible_candidates)
        proposed = self._proposal(request, unallocated, comparisons) if _test_intent(str(request.get("question", ""))) else None
        if proposed:
            comparisons.append(proposed)
        evidence = self._evidence(request, scopes, perf, comparisons, creative)
        rationale = self._rationale(request, allocations, unallocated, scope_by_id)
        plan = {"case_id": case_id, "allocations_json": allocations,
                "unallocated_budget_usd": unallocated, "decision_metrics_json": decision_metrics,
                "creative_recommendations_json": creative, "comparisons_json": comparisons,
                "evidence_refs_json": evidence, "rationale": rationale}
        validate_plan(plan, budget, scopes, perf["deliveries"], self.repo, as_of)
        return plan

    def _completed_tests(self, request: Mapping[str, Any]) -> list[dict[str, Any]]:
        rows = self.repo.get_ab_comparisons(request["case_id"], request["as_of"],
                                            request["success_event"], request["secondary_metric"])
        if not rows:
            return []
        analyses = analyze_ab_comparisons(rows, request["success_event"], request["secondary_metric"],
            request["secondary_operator"], number(request.get("secondary_limit_pct"), 0.0) or 0.0,
            request["objective"], number(request.get("outcome_value_usd")), number(request.get("incentive_cost_usd")))
        result = []
        for test in analyses:
            arms = test["arms"]
            varied = _design_changes(arms)
            fixed = _held_conditions(arms)
            lines = []
            for arm in arms:
                p, s = arm["primary"], arm["secondary"]
                outcome = f"{arm['qualifying_outcomes']} outcomes from ${arm['spend_usd_settled']:.2f} spend"
                pv = f"{p['name']}={p['value']}" if p.get("value") is not None else f"{p['name']} pending/unavailable"
                sv = (f"{s['value_pct']:.2f}% ({s['numerator']}/{s['denominator']})" if s.get("value_pct") is not None else "pending/unavailable")
                verdict = "passes" if s.get("meets_limit") is True else "fails" if s.get("meets_limit") is False else "not established"
                lines.append(f"{arm['arm_id']}: {outcome}; {pv}; {request['secondary_metric']} {sv} ({verdict} {request['secondary_operator']} {request['secondary_limit_pct']}%).")
            result.append({"status": "analyzed", "comparison_id": test["comparison_id"],
                           "arms": [a["arm_id"] for a in arms], "varied": varied or ["full ad/placement package"],
                           "held_fixed": fixed, "finding": " ".join(lines), "arm_results": arms})
        return result

    def _creative(self, request: Mapping[str, Any], candidates: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        q = str(request.get("question", ""))
        if not (_test_intent(q) or re.search(r"\b(creative|copy|image|video|shot|opening|cta|headline)\b", q, re.I)):
            return []
        if not candidates:
            return []
        c = candidates[0]
        ad = self.repo.get_ad(c["ad_variant_id"])
        if not ad:
            return []
        media_path = ad.get("media_path") or ""
        rec = {"ad_variant_id": ad["ad_id"], "element": "current copy and CTA",
               "proposed_change": f"Keep the evidence-backed version in {c['scope'].get('region')}; vary only the requested creative element.",
               "reference": ad.get("ad_copy") or ad.get("cta") or media_path or "ad catalog copy/CTA",
               "source_id": ad["ad_id"]}
        if _test_intent(q):
            varied = ("single-cup framing" if "cup" in q.lower() and "fram" in q.lower() else
                      "opening verification instruction" if "verif" in q.lower() or "starter test" in q.lower() else
                      "opening scene" if any(w in q.lower() for w in ["opening", "opener", "first frame"]) else
                      "one creative element named in the request")
            rec.update(element=varied,
                       proposed_change=f"Test only the {varied}; hold the audience, offer, placement, and other creative elements fixed, then compare settled qualifying outcomes and the secondary limit.")
        segs = self.repo.get_video_segments([d["delivery_id"] for d in c["rows"]], request["as_of"])
        if segs and _test_intent(q):
            seg = max(segs, key=lambda x: ((x.get("cta_clicks") or 0) / max(1, x.get("playbacks_at_start", 0)), x.get("cta_clicks") or 0))
            rec.update(element=varied if _test_intent(q) and "cup" in q.lower() else "video opening",
                       proposed_change=(f"Test only the {varied} using the existing video segment at this time; inspect its frame before editing and judge on qualifying outcomes plus the secondary limit."),
                       reference=f"{_stamp(seg['segment_start_ms']/1000)}–{_stamp(seg['segment_end_ms']/1000)}",
                       source_id=seg["segment_report_id"],
                       segment_engagement={"playbacks_at_start": seg["playbacks_at_start"],
                                           "playbacks_at_end": seg["playbacks_at_end"], "cta_clicks": seg["cta_clicks"]})
        elif any(p.strip().lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
                 for p in media_path.splitlines()):
            inspected = inspect_ad_creative(self.repo, ad)
            paths = "; ".join(p.strip() for p in media_path.splitlines() if p.strip())
            rec.update(element="image and copy", reference=f"{paths}; copy: {ad.get('ad_copy') or '(no copy)'}",
                       image_dimensions={"width": inspected["inspection"]["width"],
                                         "height": inspected["inspection"]["height"]})
        return [rec]

    def _proposal(self, request: Mapping[str, Any], available: float,
                  completed: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        q = str(request.get("question", ""))
        varied = "single-cup framing" if "cup" in q.lower() and "fram" in q.lower() else (
            "opening scene" if any(w in q.lower() for w in ["opening", "opener", "first frame"]) else
            "opening verification instruction" if "verif" in q.lower() else
            next((a["changed_element"][0] for t in completed for a in t.get("arm_results", []) if a.get("changed_element")),
                 "one creative element named in the request"))
        proposal = {"status": "proposed", "comparison_id": None,
                    "arms": ["current version", "single-element variant"], "varied": [varied],
                    "held_fixed": ["eligible audience", "offer", "placement", "spend per arm", "other creative elements"],
                    "decision_rule": (f"Switch only if {request['success_event']} improves on {request['objective']} "
                                      f"and {request['secondary_metric']} meets {request['secondary_operator']} "
                                      f"{request['secondary_limit_pct']}% after both arms settle.")}
        arm_cost = re.search(r"\$\s*([\d,]+(?:\.\d+)?)\s*(?:of\s+media\s+)?(?:for\s+each|per)\s+arm\b", q, re.I)
        fee = re.search(r"\$\s*([\d,]+(?:\.\d+)?)\s+(?:one[- ]time\s+)?(?:test\s+)?fees?\b", q, re.I)
        if arm_cost:
            per_arm = float(arm_cost.group(1).replace(",", ""))
            fees = float(fee.group(1).replace(",", "")) if fee else 0.0
            estimate = 2 * per_arm + fees
            proposal.update(arm_media_cost_usd=per_arm, one_time_fees_usd=fees,
                            estimated_cost_usd=estimate, available_for_test_usd=available,
                            fits_budget=estimate <= available,
                            budget_after_minimum_test_usd=round(available - estimate, 2))
        dated = re.search(r"(?:test\s+result|results?)\s+(?:by|before)\s+(\d{4}-\d{2}-\d{2})", q, re.I)
        if dated:
            proposal.update(result_deadline=dated.group(1), fits_deadline=None,
                            timing_note="No test-duration estimate is supported by settled matched evidence.")
        return proposal

    @staticmethod
    def _evidence(request: Mapping[str, Any], scopes: Sequence[Mapping[str, Any]],
                  perf: Mapping[str, Any], tests: Sequence[Mapping[str, Any]],
                  creatives: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
        refs = {}
        def add(source: Any, detail: str):
            if source:
                refs.setdefault(str(source), detail)
        add(request["case_id"], "Request budget, objective, secondary limit, and as_of cutoff.")
        add(request["campaign_id"], "Campaign brief and qualifying outcome context.")
        relevant_scopes = {x["scope"]["scope_id"] for x in perf["primary_metrics"]}
        for scope in scopes:
            if scope["scope_id"] in relevant_scopes:
                add(scope["scope_id"], f"{scope.get('region')} placement; eligible={scope.get('eligible')}, cap={scope.get('max_spend_usd')} USD.")
        for d in perf["deliveries"]:
            add(d["delivery_id"], f"{d['ad_id']} in {d.get('region')} on {d['delivery_date']}; spend ${d['spend_usd']:.2f}.")
            add(d["ad_id"], "Ad catalog copy, CTA, and media path.")
            if d.get("ad_limit"):
                add(d["ad_limit"]["limit_id"], f"Ad/scope limit: {d['ad_limit'].get('reason')}.")
            if d.get("outcome_report"):
                r = d["outcome_report"]
                add(r["report_id"], f"{r['event']} count={r['count']} reported {r['reported_on']}.")
            if d.get("secondary_report"):
                r = d["secondary_report"]
                add(r["report_id"], f"{r['metric']} counts {r['numerator']}/{r['denominator']} reported {r['reported_on']}.")
        for test in tests:
            if test.get("comparison_id"):
                add(test["comparison_id"], "Completed comparison and assigned arms.")
            for arm in test.get("arm_results", []):
                for did in arm.get("delivery_ids", []):
                    add(did, f"Delivery assigned to {arm['arm_id']} in {test['comparison_id']}.")
                for sid in arm.get("outcome_report_ids", []):
                    add(sid, f"Qualifying report for {arm['arm_id']}.")
                for sid in arm.get("secondary", {}).get("report_ids", []):
                    add(sid, f"Secondary report for {arm['arm_id']}.")
        for creative in creatives:
            add(creative.get("source_id"), creative.get("reference", "Creative evidence."))
        return [{"source_id": k, "detail": v} for k, v in refs.items()]

    @staticmethod
    def _rationale(request: Mapping[str, Any], allocations: Sequence[Mapping[str, Any]],
                   unallocated: float, scopes: Mapping[str, Mapping[str, Any]]) -> str:
        budget = number(request.get("budget_usd"), 0.0) or 0.0
        if allocations:
            booked = []
            for a in allocations:
                region = scopes[a["scope"]["scope_id"]].get("region")
                booked.append(f"{a['ad_variant_id']} in {region} (${a['allocation_usd']:.2f})")
            text = (f"Allocate ${budget-unallocated:.2f} of ${budget:.2f} to " + "; ".join(booked) + ". "
                    f"Each selected placement has settled qualifying-outcome evidence and its observed "
                    f"{request['secondary_metric']} meets {request['secondary_operator']} "
                    f"{request['secondary_limit_pct']}% as of {request['as_of']}. ")
        else:
            text = (f"Hold the ${budget:.2f} budget: no eligible ad/scope pair has both settled qualifying outcomes "
                    f"and a confirmed {request['secondary_metric']} result meeting its {request['secondary_operator']} "
                    f"{request['secondary_limit_pct']}% limit by {request['as_of']}. ")
        if unallocated:
            text += f"Leave ${unallocated:.2f} unallocated because evidence, eligibility, scope/ad caps, or the secondary limit does not support more booking."
        return text


def validate_plan(plan: Mapping[str, Any], budget: float, scopes: Sequence[Mapping[str, Any]],
                  deliveries: Sequence[Mapping[str, Any]], repo: DataRepository | None = None,
                  as_of: str | None = None) -> None:
    for key in OUTPUT_COLUMNS:
        if key not in plan:
            raise AgentError(f"Missing output field {key}")
    for key in ("allocations_json", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json"):
        if not isinstance(plan[key], list) or any(not isinstance(x, dict) for x in plan[key]):
            raise AgentError(f"{key} must be an array of objects")
    smap = {s["scope_id"]: s for s in scopes}
    campaign_ads = {d["ad_id"] for d in deliveries if d.get("ad_source") == "campaign"}
    scope_sums, pair_sums = defaultdict(float), defaultdict(float)
    for a in plan["allocations_json"]:
        ad, scope = a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id")
        amount = number(a.get("allocation_usd"), -1)
        if not ad or scope not in smap or amount is None or amount <= 0:
            raise AgentError("Allocation requires a valid ad, case scope, and positive amount")
        if smap[scope].get("eligible") != 1 or ad not in campaign_ads:
            raise AgentError(f"Ineligible allocation: {ad}/{scope}")
        scope_sums[scope] += amount
        pair_sums[(scope, ad)] += amount
    if sum(scope_sums.values()) > budget + .011:
        raise AgentError("Allocations exceed request budget")
    if abs(sum(scope_sums.values()) + float(plan["unallocated_budget_usd"]) - budget) > .011:
        raise AgentError("Allocations and unallocated budget do not reconcile to request budget")
    for scope, amount in scope_sums.items():
        cap = number(smap[scope].get("max_spend_usd"), 0.0) or 0.0
        if amount > cap + .011:
            raise AgentError(f"Allocations exceed scope cap for {scope}")
    if repo and as_of:
        for (scope, ad), amount in pair_sums.items():
            limit = repo.get_ad_limits(scope, ad, as_of)
            if limit:
                spend_cap = number(limit.get("max_spend_usd"))
                if spend_cap is not None and amount > spend_cap + .011:
                    raise AgentError(f"Allocations exceed ad limit {limit['limit_id']}")
                capacity = number(limit.get("remaining_capacity"))
                if capacity is not None:
                    history = [d for d in deliveries if d["scope_id"] == scope and d["ad_id"] == ad
                               and d.get("outcome_report") and d["outcome_report"].get("count") is not None]
                    count = sum(int(d["outcome_report"]["count"]) for d in history)
                    observed_spend = sum(float(d["spend_usd"]) for d in history)
                    cap = capacity * observed_spend / count if count else 0.0
                    if amount > cap + .011:
                        raise AgentError(f"Allocations exceed supportable capacity from {limit['limit_id']}")


def generate(input_path: str | Path, output_path: str | Path,
             repo: DataRepository, sample: bool = False) -> int:
    try:
        with Path(input_path).open(encoding="utf-8-sig", newline="") as f:
            requests = list(csv.DictReader(f))
        if not requests:
            raise AgentError(f"No requests in {input_path}")
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        with Path(output_path).open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
            writer.writeheader()
            agent = MarketingAgent(repo)
            for request in requests:
                plan = agent.build_plan(request, sample=sample)
                writer.writerow({"case_id": plan["case_id"],
                    "allocations_json": compact(plan["allocations_json"]),
                    "unallocated_budget_usd": f"{plan['unallocated_budget_usd']:.2f}",
                    "decision_metrics_json": compact(plan["decision_metrics_json"]),
                    "creative_recommendations_json": compact(plan["creative_recommendations_json"]),
                    "comparisons_json": compact(plan["comparisons_json"]),
                    "evidence_refs_json": compact(plan["evidence_refs_json"]), "rationale": plan["rationale"]})
        return len(requests)
    except (OSError, csv.Error) as exc:
        raise AgentError(f"Cannot process CSV: {exc}") from exc


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", help="Requests CSV (defaults to scored dataset)")
    parser.add_argument("--output", help="Output CSV (defaults to repository-root output.csv)")
    parser.add_argument("--sample", action="store_true", help="Use sample request lookup")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    repo = DataRepository(root)
    input_path = Path(args.input) if args.input else repo.dataset_dir / ("sample_marketing_requests.csv" if args.sample else "marketing_requests.csv")
    output_path = Path(args.output) if args.output else root / "output.csv"
    try:
        count = generate(input_path, output_path, repo, sample=args.sample)
    except (AgentError, DataToolError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(f"Generated {count} plans: {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
