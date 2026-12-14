# Are the Campaigns Working? Agent, evaluator and tools

For each marketing request the agent recommends which ads to fund, in which scopes and with how many dollars. It adds creative edits and A/B test proposals where the request asks for them, and leaves unsupported money unallocated. A separate evaluator reviews every plan.

## Layout

```
code/
  main.py              entry point: requests CSV -> ./output.csv (thread pool, resumable)
  engine/              deterministic evidence engine (stdlib only, no LLM)
  agent/               evidence pack, prompts, tool loop, planner, assembly
  llm/                 provider-agnostic client: disk cache, retries, usage ledger, pricing.json
  evaluation/          evaluator (main.py), usage_report.py, evaluation.md, usage_report.md
  runs/                traces/<split>/<case_id>.json, usage_ledger.jsonl, eval_results.csv
  requirements.txt  .env.example
```

## Setup

Python 3.10 or newer.

```bash
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r code/requirements.txt
cp code/.env.example code/.env                      # then set ANTHROPIC_API_KEY
```

`code/.env` must contain `LLM_MODEL=anthropic:claude-sonnet-5-5` and `ANTHROPIC_API_KEY=<key>`. Variables already set in the shell take precedence. The engine and the usage report need no third-party packages; the provider SDKs load only when a model call is made.

The code expects the kickoff `dataset/` folder next to `code/` (repo root). Set `CAMPAIGN_DATASET_DIR=/path/to/dataset` if it lives elsewhere. `output.csv` is written to the parent of `code/` unless `--output` is given.

## Reproduce `output.csv` (one command)

```bash
python code/main.py --workers 12 --run-id final
```

Writes `./output.csv` (500 rows, exact header, UTF-8, LF, one-line JSON cells), one trace per case in `code/runs/traces/scored/`, and every model call in `code/runs/usage_ledger.jsonl`. The run is resumable: re-running the same command with the same `--run-id` replays finished calls from the disk cache and only calls the API for what is missing. If you hit rate limits, use `--workers 6`.

Other commands:

```bash
python code/main.py --sample --run-id sample1        # 37 sample requests, prints a per-case diff vs dataset/sample_output.csv
python code/main.py --model offline:reference --sample   # dry run, no API key, no LLM (reference allocation only)
python code/evaluation/main.py --judge-model anthropic:claude-sonnet-5-5   # evaluator -> evaluation.md + runs/eval_results.csv
python code/evaluation/main.py --no-judge            # deterministic checks only
cd code && python -m evaluation.usage_report --run-id final --requests 500   # -> evaluation/usage_report.md
```

## How the agent works

Numbers come from code; judgement comes from the model. The model never types a metric.

1. **Evidence (engine).** `engine.evidence(case_id)` returns the case's scopes, ads, deliveries, outcome and secondary reports, A/B rows and ad limits, keeping only records with `reported_on <= as_of` (ad limits also need `effective_on <= as_of`). A report with `settles_on` set and a null count is marked pending. When a delivery has several snapshots, the latest authoritative one is used; dashboard, placeholder, planning-deck and provisional rows never replace a signed report. Only outcome-stage events equal to the request's `success_event` count as outcomes.
2. **Metrics (engine).** Per (ad, scope), spend and outcomes are pooled across deliveries. Cost per outcome, net value (outcomes x (value - incentive) - spend) and the secondary rate are ratios of sums. Pass/fail against the limit uses exact fractions and the request's operator. Values are rounded with Python `round(x, 2)`, which matches the worked samples. `engine.case_caps` gives eligibility, scope totals, the ad limit in force and the budget.
3. **Evidence pack.** A compact JSON pack (candidates with caps and statuses, limits with their reasons, completed A/B arms, video segment rows, peer deliveries, report notes) goes to the model, together with a reference allocation.
4. **Model call.** The model can call `inspect_creative` up to 3 times (images are sent as bytes; videos return ad copy and segment rows with timestamps, not frames), then calls `submit_plan` with constraints found in the text, ranked picks, creative recommendations, proposed comparisons and a rationale.
5. **Assembly (code).** Amounts are clamped to the caps and the unallocated budget is computed from the allocations. `decision_metrics_json`, `evidence_refs_json` and the analyzed A/B findings are built from the engine, never from model text. For proposed tests, cost, available budget, `fits_budget`, the result date and `fits_deadline` are computed in code from the prices and dates the model extracted.
6. **Validate and repair.** `validate_output` checks the schema, budget reconciliation, eligibility and caps. On errors the model gets one repair call. If that fails, or the model never submits, a conservative deterministic fallback is written and flagged in the trace. A failure in one case never stops the batch.

### Allocation rule

The 37 worked plans follow one rule, and the reference allocation reproduces all 37. Fund an (ad, scope) only if the scope is eligible, its cap is above $0, the primary metric is confirmed, and the secondary metric is confirmed and within the limit. Rank by lowest cost per outcome, highest net value per observed dollar, or most outcomes per observed dollar, depending on the objective. Fill each row to the minimum of its ad limit, the room left in its scope and the budget left. Pending, unavailable or failing secondaries are never funded, and limits that take effect after `as_of` are not applied.

The model may depart from the reference only through constraints stated in the request text, such as a cap shared by two ads. Code applies a constraint only if its quoted words appear verbatim in the question, the brief or a limit reason, and constraints can only reduce room, never raise a cap.

## How A/B results are used

- Completed comparisons visible at the cutoff are analyzed by the engine (`ab_arm_metrics`): each arm's deliveries are pooled, and primary and secondary results, pending status and which arms meet the limit are reported. The finding text is generated from those numbers.
- What varied is read from the A/B record and a diff of the arms' served ads. If the test changed more than one thing, or the change cannot be identified from the catalog, the finding says to credit the full ad and not one element.
- The model proposes future tests only: arms, what varies, what is held fixed and a decision rule naming the primary metric and the secondary limit. Proposals never affect today's allocation. Test cost is arms x media price + fixed fees compared with the unallocated budget; a result date is start + delivery days + review days compared with the required date.

## How the evaluator reviews decisions

`code/evaluation/main.py` gives one verdict per case (PASS, WARN or FAIL) with its reason and the steps taken, and writes `evaluation/evaluation.md` and `runs/eval_results.csv`.

Deterministic checks, recomputed from the engine and raw data:

- `validate_output` errors; allocations against eligibility, scope totals, ad limits, applied constraints and budget
- nothing funded with a pending, unavailable or failing secondary
- every cited source exists, belongs to the case and is dated on or before `as_of`
- every applied constraint is grounded in a verbatim quote
- trace status (ok, repaired, fallback) and whether the plan differs from the reference allocation, and why
- creative recommendations cite a visible source, a timestamp inside the ad's segment rows or an exact copy line; image-detail claims require an `inspect_creative` call on that ad
- analyzed findings match `ab_arm_metrics`; text does not credit one element for a test that did not isolate it (heuristic)
- proposed tests are complete and their cost and date fields are consistent

An LLM judge (batches of 5 cases, same client, `step="eval"`, its own run id) scores claim-vs-evidence consistency of the rationale and creative recommendations and returns pass/fail with a one-line reason. It can be skipped with `--no-judge`.

## Cost and nondeterminism

- Temperature 0 is sent to providers that accept it. Anthropic's API rejects sampling parameters from API version 2026-10-21 and the 2.x SDK has no `temperature` argument, so it is omitted for Anthropic. Model output can therefore differ between two uncached runs.
- Reproducibility comes from the disk cache (`code/.cache/llm`, key = sha256 of model, messages and tools). Replaying with the same cache gives identical rows; `LLM_CACHE_MODE=readonly` fails on any miss.
- `usage_report.md` is built from `code/runs/usage_ledger.jsonl` for one `run_id`. Cache hits are shown but not billed. Prices are in `code/llm/pricing.json` (claude-sonnet-5-5: $2 / $10 per 1M input / output tokens).
- Judge calls use a separate run id, so they do not mix with the agent run's usage.

## Known limitations

- Video frames are not extracted. Video claims rely on segment rows and ad copy.
- Image inspection depends on the model's reading of the picture; the evaluator only verifies that the ad was inspected.
- The evaluator's checks for whether a request asks for a test, gives prices or gives a result date are text patterns and can misjudge unusual wording.
- Reports with several signed snapshots use the latest visible one; a pooled pair that includes one pending delivery is reported as pending.
