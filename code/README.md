# Campaign Budget Agent

This is a deterministic, evidence-first solution for the December 2026 Orchestrate campaign allocation task. It reads the supplied CSV and SQLite evidence, applies the request cutoff, ranks supported ad/scope options, enforces eligibility and spend limits, and writes one plan per request.

## Setup and run

Use Python 3.10 or later. From the repository root, install the declared image-inspection dependency and generate the scored output:

```powershell
python -m pip install -r code/requirements.txt
python code/main.py
```

The command reads `dataset/marketing_requests.csv` and writes the generated `output.csv` at the repository root. The code ZIP contains its files directly (without a `code/` wrapper); when using the archive, place its contents in the repository's `code/` directory so the command above and the source's dataset paths resolve as documented.

Run the worked examples to a separate file:

```powershell
python code/main.py --sample --output work/sample_predictions.csv
```

Run the tests and independent full-output evaluator:

```powershell
python -m unittest discover -s code/tests -v
python code/evaluation/main.py
```

## Evidence and decisions

`data_tools.py` retrieves briefs, case scopes, ads, eligible deliveries, reports, active ad limits, A/B arms, and video segment metrics. It applies `as_of` to delivery and publication dates and preserves source IDs. `DATA_MAP.md` documents the supplied schemas and joins; `TOOLS.md` documents the retrieval APIs.

The allocator funds only campaign ads in eligible case scopes with settled qualifying-outcome evidence and a confirmed secondary metric that passes the request's operator and limit. It ranks by the stated objective and caps spend by remaining request budget, scope cap, ad-specific limit, and any capacity that can be translated using observed unit economics. Pending, partial, unavailable, or failing evidence is not treated as a pass; unsupported spend remains unallocated.

Completed A/B tests are joined to their assigned delivery rows and matching outcome/secondary reports, then summarized by arm. Proposed tests are kept separate from today's rollout; quoted per-arm prices are checked against budget remaining after rollout. Creative recommendations cite catalog copy or published video-segment evidence; frame-level video inspection is optional and requires FFmpeg/ffprobe.

`evaluation/evaluation.md` contains one independent verdict per scored request. The evaluator reconstructs primary and secondary metrics from the raw SQLite records and checks cutoff dates, citations, eligibility, budget reconciliation, scope/ad/capacity limits, and the JSON output contract. `evaluation/usage_report.md` describes the final full run.

The runtime makes no external model calls. The output is deterministic for the supplied data and code version; model usage and model cost are zero. `requirements.txt` declares Pillow for image inspection. SQLite and CSV handling use the Python standard library. No API keys or runtime configuration template are needed.
