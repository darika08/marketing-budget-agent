# Retrieval Tools

`data_tools.py` is a reusable, read-only retrieval and observed-metric layer. It does not choose ads or allocate budgets. It uses the supplied CSV, seven separate SQLite files, campaign briefs, and media files. See [`DATA_MAP.md`](DATA_MAP.md) for schemas, semantics, and cutoff rules.

## Setup

From the repository root:

```powershell
python -m pip install -r code/requirements.txt
python code/tests/test_data_tools.py
```

Or run the full unittest discovery:

```powershell
python -m unittest discover -s code/tests -v
```

The standard library handles CSV and SQLite. Pillow is needed for still-image inspection. Video inspection needs `ffmpeg` and `ffprobe` on `PATH`, or their executable paths passed directly. The current development environment did not have FFmpeg installed, so image inspection is available here; video inspection raises a clear dependency error until the binaries are installed.

Generate the scored file from the repository root with:

```powershell
python code/main.py
```

To run the 37 worked examples without replacing the scored output:

```powershell
python code/main.py --sample --output work/sample_predictions.csv
```

## Quick start

```python
from data_tools import DataRepository, analyze_ab_comparisons

repo = DataRepository(r"C:\path\to\hackerrank-orchestrate-december26")
request = repo.get_request("case_42")
brief = repo.get_campaign_brief(request["campaign_id"])
scopes = repo.get_case_scopes(request["case_id"])
eligible_scopes = repo.get_case_scopes(request["case_id"], eligible_only=True)

performance = repo.retrieve_performance(
    case_id=request["case_id"],
    as_of=request["as_of"],
    success_event=request["success_event"],
    secondary_metric=request["secondary_metric"],
    objective=request["objective"],
    outcome_value_usd=float(request["outcome_value_usd"])
        if request["outcome_value_usd"] else None,
    incentive_cost_usd=float(request["incentive_cost_usd"])
        if request["incentive_cost_usd"] else None,
)
# performance includes delivery/report rows and grouped primary_metrics/secondary_metrics.
```

For the 37 worked examples, use `repo.get_request(case_id, sample=True)` and pass `sample=True` to `retrieve_performance`. No sample labels or expected plans are embedded in the tool code.

## Retrieval functions

| Function | Returns |
|---|---|
| `requests(sample=False)` / `get_request(case_id, sample=False)` | CSV rows; errors on unknown case IDs. |
| `get_campaign_brief(campaign_id)` | Brief path and text, resolved by Campaign ID embedded in Markdown. |
| `get_ads(campaign_id, ad_source='campaign')` / `get_ad(ad_id)` | Ad copy, CTA, media path, source, and brand. Use `ad_source=None` to return both client and peer rows. |
| `get_case_scopes(case_id, eligible_only=False)` | Case placement records; peer scopes are not returned for a case lookup. |
| `get_ad_limits(scope_id, ad_id, as_of)` | Latest applicable limit reported and effective by cutoff, or `None`. |
| `get_deliveries(case_id, as_of, campaign_id=None, eligible_only=True, ad_source='campaign')` | Cutoff-valid deliveries joined to case scope and ad context. Set `ad_source=None` to inspect both catalog sources in those case scopes. |
| `get_peer_deliveries(campaign_id, as_of)` | Cutoff-valid peer deliveries in peer scopes. Use only as a comparable benchmark. |
| `get_outcome_reports(delivery_ids, as_of, event=None)` | Latest published snapshot by delivery/event/stage, preserving `report_id` and null pending values. |
| `get_secondary_reports(delivery_ids, as_of, metric=None)` | Latest published snapshot by delivery/metric with counts, window, and source ID. |
| `get_video_segments(delivery_ids, as_of)` | Published video-segment metrics; timestamps are milliseconds from original video start. |
| `get_ab_comparisons(case_id, as_of, success_event=None, secondary_metric=None)` | Comparison arms joined to eligible case deliveries/ad and optional report evidence. |
| `retrieve_performance(...)` | One call to retrieve campaign deliveries, outcome/secondary reports, applicable ad limits, and grouped observed metrics. |
| `calculate_primary_metrics(deliveries, objective, success_event, outcome_value_usd=None, incentive_cost_usd=None)` | Ad/scope observed cost per outcome, confirmed outcomes, or supplied net value. |
| `calculate_secondary_metrics(deliveries, metric, operator, limit_pct)` | Ad/scope rate from pooled numerators/denominators and pass/fail/null limit result. |
| `analyze_ab_comparisons(records, success_event, secondary_metric, operator, limit_pct, objective=...)` | Arm-level observed primary and secondary metrics plus delivery, design, report, and comparison citations. |
| `inspect_image(repo, media_path)` | Actual image format, dimensions, color mode, and resized JPEG data URI for visual review. |
| `inspect_video(repo, media_path, timestamps_seconds=..., ffmpeg=..., ffprobe=...)` | ffprobe metadata and actual extracted frames at specified original-video offsets. |
| `inspect_ad_creative(repo, ad)` | Ad/copy/CTA context and image/video inspection; explicitly reports no-attachment creatives. |

All date-filtered functions require ISO dates and exclude evidence published/delivered after `as_of`. Database errors, invalid dates/operators/objectives, missing media, and missing media decoders raise `DataToolError` with a useful message.

## Metric and status behavior

* Primary cost per outcome uses spend and qualifying outcomes from the same deliveries with a published, non-null outcome count. Zero qualifying outcomes produces `value: null`, never a zero cost.
* `max_confirmed_outcomes` returns the count and notes that spend/exposure must be comparable before using the count to rank options.
* `net_value` requires a caller-supplied per-outcome amount. Net contribution is qualifying value less applicable incentives (once) and the same-delivery ad spend. If the signed value already includes offers/returns, pass no extra deduction.
* Secondary rates are computed as `100 * sum(numerator) / sum(denominator)`; rows are not averaged by percent. Zero denominators are unavailable. The declared operator is applied literally and the result includes source report IDs.
* `confirmed`, `pending`, `partial_window`, and `unavailable` distinguish complete observed rows, an explicit null settling report, a mixed/partial aggregate, and absent/undefined evidence. Missing reports are never converted to zero.
* Latest snapshots are chosen only among rows published on/before cutoff. A later null snapshot remains pending; the tool does not silently fall back to an older report.
* Every result keeps native evidence identifiers (`delivery_id`, `report_id`, `limit_id`, `comparison_id`, and segment IDs) so downstream plans can cite their support.

## Creative inspection notes

`inspect_ad_creative` accepts an ad-catalog row, which can be obtained with `get_ads` or `get_ad`. Image inspection returns an inline data URI instead of guessing scene details from the filename. Video inspection extracts frames only at requested offsets; use video segment metrics to choose relevant windows, then inspect the actual frames. Segment engagement is descriptive evidence, not proof that a scene caused qualifying conversions. Video paths and timestamps remain anchored to the original media asset.

## Tests and current validation

`tests/test_data_tools.py` builds isolated SQLite/CSV fixtures and checks request/brief/scope/ad joins; eligibility and delivery/report cutoffs; latest published snapshots; pending versus absent evidence; count aggregation and limits; applicable ad caps; A/B arm evidence; peer retrieval; image decoding; and clear errors for invalid inputs or absent video tools. In addition, the first worked sample request was retrieved against the supplied repository databases as a real-data smoke check. No allocations or predictions are generated by this module.
