# Data Map — Orchestrate December 2026

This document records the supplied data model and interpretation rules for implementation. It is a mapping, not an agent implementation. Do not infer case coverage from numeric ID ranges: the 500 rows in `dataset/marketing_requests.csv` are the scored set. `sample_marketing_requests.csv` and `sample_output.csv` are separate examples (including IDs outside the scored range).

## 1. Request and brief inputs

### `dataset/marketing_requests.csv`

500 rows; 13 columns:

| Column | Meaning / use |
|---|---|
| `case_id` | Request key. Join to `case_scopes.case_id`; use for output coverage. |
| `campaign_id` | Campaign key; identifies campaign ads and the brief. |
| `question` | Case-specific facts, constraints, requests, and clarifications. Parse carefully; it can specify calculations, a test, a limit, or evidence to find. |
| `as_of` | Historical evidence cutoff. No report, comparison, delivery, limit update, or media metric published after this date is available to the decision. |
| `decision_deadline` | Deadline for the recommendation/test where relevant. |
| `budget_usd` | Current request-level remaining budget, not necessarily the campaign brief’s original total. |
| `objective` | Observed values: `cost_per_outcome` (418), `net_value` (52), `max_confirmed_outcomes` (30). |
| `success_event` | Exact qualifying outcome event name to select from outcome reports. Do not substitute a funnel event. |
| `outcome_value_usd` | Optional value per qualifying outcome for value objectives. Some questions supply signed contribution terms in prose; honor an explicit signed term and do not subtract returns/credits twice when stated net. |
| `incentive_cost_usd` | Optional per-outcome incentive cost. Apply only as the question/brief defines; avoid double subtraction if contribution is already net. |
| `secondary_metric` | Exact secondary metric name for report lookup. |
| `secondary_operator` | Typically `<=` (490 rows), with some `>=` constraints (10 rows). Apply the literal operator. |
| `secondary_limit_pct` | Threshold in percent. Preserve as a numeric percentage; compare rates in percentage units. |

Requests span `2026-01-13` through `2026-12-20`. Each campaign appears 16–20 times, but cases have different dates, budgets, and constraints.

### Campaign briefs: `dataset/campaign_briefs/*.md`

30 Markdown briefs. Each header gives a brand/name and `Campaign ID`; that ID, not a guessed filename slug, maps the file to the request’s `campaign_id`. Briefs provide the client goal, qualifying outcome/window, audience, original campaign budget/testing allowance, and other context. Use the request’s current budget and `as_of` for the case decision; use the brief to interpret what an event means. The prose in `question` may refine/override details for that case.

## 2. SQLite schemas and joins

All seven DBs are SQLite. There are no declared cross-database foreign keys, so joins must be made explicitly by the keys below. Load read-only during analysis.

### `case_scopes.sqlite` — table `case_scopes` (1,239 rows)

`scope_id` (PK), `case_id`, `country`, `region`, `audience`, `platform`, `channel`, `device`, `os`, `language`, `age_band`, `eligible`, `max_spend_usd`.

* Case scopes: `case_id IS NOT NULL`; `eligible` is 0/1 and `max_spend_usd` is a scope cap.
* Peer/reference scopes: `case_id IS NULL`; eligibility and cap are null. Do not allocate to these.
* Join request → scope on `case_id`. Use the complete delivery context (not just market/city) to establish placement/audience relevance. Only `eligible=1` scopes are bookable. Each scope cap constrains aggregate recommended spend in that scope.

### `delivery_report.sqlite` — table `delivery_report` (2,155 rows)

`delivery_id` (PK), `scope_id`, `delivery_date`, `impressions`, `clicks`, `interactions`, `video_starts`, `spend_usd`, `ad_id`.

Join scope → delivery on `scope_id`; delivery → ad and other reports on `delivery_id`/`ad_id`. Use only deliveries with `delivery_date <= as_of`. This table supplies historical delivery/spend and engagement, not qualifying outcomes. Never judge success on clicks alone when the brief/request defines a deeper event.

### `ads.sqlite` — table `ads` (221 rows)

`ad_id` (PK), `campaign_id`, `ad_copy`, `cta`, `media_path`, `ad_source` (`campaign` or `peer`), `brand`.

Join delivery → ad on `ad_id`. Client candidate ads have the requested campaign ID; peer ads have `ad_source='peer'` and are for contextual benchmarks/creative inspiration, not automatically eligible allocations. `media_path` is relative to the repository root (e.g. `media/starbucks/...` when resolved under `dataset/`). Empty path means there is no supplied media attachment; copy and CTA can still be inspected. Consider peer results only when goal, audience, and measurement window are comparable.

### `outcome_reports.sqlite` — table `outcome_reports` (4,571 rows)

`report_id` (PK), `delivery_id`, `event`, `stage` (`funnel` or `outcome`), `count`, `reported_on`, `settles_on`, `measurement_definition`.

Join on `delivery_id`; select exact `event == request.success_event` and the qualifying `stage='outcome'`. Funnel rows can explain drop-off but are not the primary event unless explicitly requested. Use only rows with `reported_on <= as_of`. A non-null count is a reported count; a row with `count IS NULL` and a future `settles_on` is pending, not zero. If multiple snapshots exist for the same delivery/event, use the latest usable snapshot reported by cutoff and retain its source ID. Validate the measurement definition against the brief/question (attribution, deduplication, fulfillment/retention, etc.).

### `secondary_reports.sqlite` — table `secondary_reports` (2,193 rows)

`report_id` (PK), `delivery_id`, `metric`, `numerator`, `denominator`, `window_days`, `reported_on`, `settles_on`.

Join on `delivery_id`; select the exact request `secondary_metric` and only reports published by `as_of`. Rate = `100 * sum(numerator) / sum(denominator)` across non-overlapping eligible delivery cohorts when pooling is justified; do not average percentages or pool overlapping cohorts blindly. A missing numerator with a future `settles_on` is pending, not zero. A zero denominator or missing settled measure means unavailable. Preserve numerator, denominator, window, report date, and report ID in evidence so the check is auditable. Compare the computed rate to the request limit using its exact operator. Statuses in the output contract include `confirmed`, `pending`, `unavailable`, and `partial_window`; use the latter when the evidence covers less than the required observation window.

### `ad_limits.sqlite` — table `ad_limits` (792 rows)

`limit_id` (PK), `scope_id`, `ad_id`, `max_spend_usd`, `remaining_capacity`, `effective_on`, `reported_on`, `reason`.

Limits apply to a particular `(scope_id, ad_id)` pair. Use a limit only if effective and reported by the case cutoff (`effective_on <= as_of`, `reported_on <= as_of`); for multiple applicable updates, use the latest valid one. Enforce `max_spend_usd` and/or `remaining_capacity` as additional placement-level constraints. Capacity is a count; converting it to dollars requires a supportable cost model, not guesswork. Explain a cap that binds. The request, scope cap, ad-scope cap, and any capacity constraint all apply simultaneously.

### `ab_tests.sqlite` — table `ab_tests` (210 rows)

`comparison_id`, `arm_id`, `delivery_id` (composite PK), `assignment_method`, `changed_element`, `held_fixed`, `reported_on`.

Each row assigns one delivery to one test arm. Join to delivery, ad, outcome, and secondary reports by `delivery_id`; group by `(comparison_id, arm_id)`. Use only test records reported by `as_of` and only arm evidence available by cutoff. Read the natural-language assignment/design fields critically: verify what actually changed using ad copy, CTA, media, and delivery dimensions. A specific creative claim is isolated only if the relevant element changed while audience, offer, placement, timing, and other confounders were held fixed. For multiple deliveries in an arm, pool counts/spend only if subjects/cohorts are mutually exclusive and definitions/windows align; otherwise report separately. State primary and secondary results for both arms, including pending arms, and distinguish an observed test from a proposed future test.

### `video_segment_metrics.sqlite` — table `video_segment_metrics` (594 rows)

`segment_report_id` (PK), `delivery_id`, `segment_start_ms`, `segment_end_ms`, `playbacks_at_start`, `playbacks_at_end`, `cta_clicks`, `reported_on`.

Join by delivery ID. Keep only reports published by cutoff. Convert milliseconds from the start of the linked original video to the displayed timestamp (e.g. 3,000–4,000 ms = 00:03–00:04). Playback/CTA engagement can motivate a creative test, but is not a qualifying-outcome metric and cannot alone establish that the segment caused more conversions.

## 3. Metric reconstruction and decision logic

1. Start with the request and brief: exact goal, success event/definition, secondary metric/operator/limit, budget, market/audience constraints, and date cutoffs.
2. Find all scopes for the case. Keep only eligible scopes. Join deliveries on those scopes and retain only delivery dates through `as_of`. Match the campaign ad catalog by `ad_id`, and check the campaign ID. Peer ads remain reference evidence only.
3. For each `(ad_id, scope_id)` decision unit, gather the matching settled outcome rows by exact success event. Sum spend from the matched delivery rows; sum qualifying outcome counts only when cohort definitions are compatible and reports are settled by cutoff.
4. For `cost_per_outcome`, calculate `total_spend_usd / total_qualifying_outcomes`; zero outcomes makes the cost undefined/unavailable, not zero. A sample output may include `spend_usd` and `qualifying_outcomes` alongside the primary metric for transparency.
5. For `max_confirmed_outcomes`, compare confirmed qualifying counts at an explicitly comparable spend/exposure level. The challenge examples show a fixed historical delivery block being compared; do not treat raw counts from unequal spend as spend-normalized performance. Keep the recommendation within current request budget and all spend caps.
6. For `net_value`, calculate from explicitly defined signed per-outcome value and incentive terms, according to the request/brief, then subtract the same-delivery advertising spend. Sum outcome value less applicable incentive cost only once. Some case questions explicitly state that signed contributions already include returns/credits; do not deduct those again. If economics are ambiguous, report what is supported and leave unsupported budget unallocated.
7. For the secondary metric, aggregate underlying counts (not row percentages) for comparable, non-overlapping cohorts and calculate the percent rate. Check the literal operator, e.g. `<= 8%` passes at exactly 8%. Keep a candidate with pending/unavailable secondary evidence distinct from one proven to meet the limit; do not claim it passes or fails without evidence.
8. The output’s `unallocated_budget_usd` is request budget minus rollout allocations only. Proposed test budgets are not rollout allocations. For a requested test with quoted costs, price both arms and fees, compare with post-rollout budget, and account for delivery plus reporting time before a stated decision deadline.

The core booking constraint is: allocations must sum to no more than request budget; each `(scope_id, ad_id)` allocation must respect its applicable ad limit; aggregate spend in a scope must not exceed `case_scopes.max_spend_usd`; only eligible client scopes and campaign ads may receive funds. For capacity limits, ensure the recommendation is feasible or leave spend unallocated. Unallocated money is preferable to unsupported spend.

## 4. Reporting cutoffs and evidence IDs

`as_of` controls the evidence set even if the case has a later `decision_deadline`. Apply it separately to delivery date, each report’s `reported_on`, limit effective/report dates, A/B `reported_on`, and video-segment `reported_on`. Never backdate a later report into the decision. A report scheduled to settle after `as_of` stays pending even if its delivery is old. Historical scope eligibility/caps are attached to the case scope; verify applicable row and cap. For source citations use the native IDs: `delivery_id`, `report_id`, `limit_id`, `comparison_id` plus arm IDs, `segment_report_id`, `scope_id`, and `ad_id` as appropriate.

## 5. Sample output and JSON contract

`dataset/sample_output.csv` has 37 worked examples (cases 01–35, 636, and 637), eight columns, same order as the blank template:

`case_id, allocations_json, unallocated_budget_usd, decision_metrics_json, creative_recommendations_json, comparisons_json, evidence_refs_json, rationale`.

The sample is a format and reasoning aid, not a lookup table for scored answers. Case 01 demonstrates: allocate to the compliant Boston text placement despite cheaper video violating the uninstall limit; use eligible Seattle video evidence while Seattle text’s secondary report is pending; include a video-segment timestamp recommendation; explain a proposed test separately. Case 02 shows market name alone is not enough (Chicago scope eligibility matters). Case 03 shows a stronger raw outcome count can fail a secondary constraint. Evaluator should verify the arithmetic from the source reports rather than compare string-equality to sample outputs.

Read `dataset/output_json.md` for the full JSON field examples. Key requirements:

* Every `_json` cell is a JSON array of objects; empty is `[]`, unknown/pending values are JSON `null`, measured zero is numeric `0`.
* `allocations_json`: `ad_variant_id`, nested `scope.scope_id`, `allocation_usd`.
* `decision_metrics_json`: candidate ad and scope; primary and secondary `name`, `value`, `unit`, `status`; secondary also `operator`, `limit`, `meets_limit` (true/false/null). Include counts/spend when needed for independent arithmetic.
* `creative_recommendations_json`: ad ID (null for genuinely new concept), `element`, `proposed_change`; cite exact copy/image detail/timestamp in `reference` and evidence refs.
* `comparisons_json`: completed tests use `status='analyzed'`, real comparison/arm IDs, `arms`, `varied`, `held_fixed`, and a finding covering both metrics and pending status. Future tests use `status='proposed'`, null comparison ID, named arms and a decision rule. Include cost/deadline feasibility when request supplies prices/deadline.
* `evidence_refs_json`: source IDs with the specific claim each supports.
* `rationale`: concise connection between objective, eligible placement, budget, secondary check, and what remains uncertain.

Use UTF-8, LF, exact header, one record for every scored request, and compact single-line JSON in each populated cell.

## 6. Creative media inventory and programmatic inspection

The supplied media library contains 60 `.jpg` images and 28 `.mp4` videos (about 23 MB total). Ads reference files through `ads.media_path`; resolve paths under `dataset/`, never by brand-name guess. Inspect only relevant client creatives and any explicitly useful peers after selecting evidence candidates. Keep the original media path and cite `ad_id`; for a claim cite exact observed detail or timestamp.

* **Images:** Pillow is installed in the current Python 3.14 environment. It can read dimensions, convert color modes, resize, and render images/contact sheets for visual review. Read image pixels/visuals rather than inferring content from the filename. OCR can be added if needed but should be verified against the actual image.
* **Videos:** this environment has no `ffmpeg`, `ffprobe`, OpenCV, `imageio`, `imageio-ffmpeg`, or PyAV detected. For reproducible programmatic inspection, add/document an available video decoder (preferred: FFmpeg/ffprobe) to extract duration/metadata and representative frames at relevant offsets; inspect those frames and, where relevant, audio/transcript. The supplied video segment table gives engagement time windows but does not reveal the visual scene. Keep frame timestamps relative to the original file and cite both media/ad identity and `segment_report_id` when applicable. Do not claim a scene based only on a filename or segment-retention counts.

## 7. Inventory snapshot

| Source | Rows / files | Main key / use |
|---|---:|---|
| `marketing_requests.csv` | 500 | case-level task and cutoffs |
| `sample_marketing_requests.csv` | 37 | worked examples’ inputs |
| `sample_output.csv` | 37 | example output shapes/plans |
| campaign briefs | 30 | keyed by embedded campaign ID |
| `case_scopes.sqlite` | 1,239 | case/peer placement scope |
| `delivery_report.sqlite` | 2,155 | delivery and spend |
| `ads.sqlite` | 221 | creative catalog |
| `outcome_reports.sqlite` | 4,571 | funnel and qualifying event snapshots |
| `secondary_reports.sqlite` | 2,193 | numerator/denominator limit metric snapshots |
| `ad_limits.sqlite` | 792 | ad-scope spend/capacity constraints |
| `ab_tests.sqlite` | 210 | delivery-to-arm comparison designs |
| `video_segment_metrics.sqlite` | 594 | video segment playback/CTA counts |
| media | 88 assets | 60 JPG, 28 MP4 |

