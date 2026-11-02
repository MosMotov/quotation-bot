# Supplier search recall benchmark

Capture a fixed inventory and actual search results without modifying PostgreSQL, creating enquiries,
queueing research, contacting suppliers or sending messages:

```powershell
.\.venv\Scripts\python.exe scripts/supplier_search_benchmark.py tests/fixtures/supplier_benchmark_scenarios.json .tmp/supplier-review-001
```

The output directory must be new. `snapshot.json` contains all current supplier observations, product
facts/evidence and results for each normalized requirement at one timestamp. It uses the current rollout
mode and the application's retrieval/matching functions. `review.json` starts with blank labels for
**every inventory observation**, including those omitted by retrieval. The four initial scenarios cover
the requested printer workload, Dell printers, Razer mouse and paired notebook configurations.

An independent reviewer fills their name and every label in `review.json`:

| Field | Meaning |
|---|---|
| expected_candidate | This supplier observation should remain in consideration for this request, including a plausible product with insufficient evidence. |
| expected_eligible | This offer satisfies the required specifications and existing commercial eligibility rules at the captured time. It does not imply this one supplier can fulfil the complete requested quantity. |
| evidence | Independent source/reference or explicit reason for this label. Do not copy the search engine's decision as the expected answer. |

Keep unresolved labels null until reviewed. A missing fact is not automatically a negative label.
When reviewing, check the selected variant, recommended rather than maximum workload, freshness,
currency, cost, stock, identity mapping and conflicts. Use the snapshot time, not today's stock.
The snapshot contains internal supplier costs; keep it in the project workspace.

```powershell
.\.venv\Scripts\python.exe scripts/supplier_search_benchmark.py --score .tmp/supplier-review-001/snapshot.json .tmp/supplier-review-001/review.json .tmp/supplier-review-001/score.json
```

Scoring refuses an incomplete review, missing reasons, missing/duplicate inventory rows, mismatched cases
or a changed snapshot. Results report candidate recall, eligible recall, omitted observation IDs and
false eligible IDs per case. A zero denominator is null, never an invented 100%. Exit 1 means a reviewed
case has omissions or false eligible results; exit 0 means the supplied reviewed cases pass. Outputs are
created exclusively and never overwrite previous evidence.

This measures normalized-requirement retrieval and eligibility on the captured inventory. It does not
measure Telegram interpretation, whole-market recall, quote allocation or future inventory quality.
Reviewer attribution records a claim, not automated proof that a human reviewed the labels. A capture
with blank labels has **no recall score**. Human review and additional representative cases remain
necessary before using it as the rollout acceptance benchmark.
