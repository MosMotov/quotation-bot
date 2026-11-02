# Supplier knowledge rollout controls

Configure native Windows services through the project environment, then restart them using the repository runtime scripts. Settings are cached per process; editing the environment does not interrupt an already-running operation. PostgreSQL stays in Docker. Keep `PEAK_MOCK`.

| Mode | Customer decision | Background enrichment |
| --- | --- | --- |
| `off` (default) | Catalogue-only specifications and original supplier SKU matching | No new research jobs; queued discovery/capture jobs refuse execution |
| `shadow` | Catalogue-only result; enhanced result recorded separately | Import/batch research can build the knowledge corpus; customer enquiry evaluation itself does not enqueue gap research |
| `active` | Verified knowledge, supplier identity mappings and unresolved supplier coverage participate | Import/batch research and enquiry-gap research enabled |

`SUPPLIER_KNOWLEDGE_CATEGORIES=Printer` limits the mode to printers. Use a comma-separated list for more categories; an empty value applies globally. Matching uses the existing category rules, including Notebook/Laptop aliases and notebook subcategories. Categories outside the allowlist behave as `off`.

Example staging configuration:

```dotenv
SUPPLIER_KNOWLEDGE_MODE=shadow
SUPPLIER_KNOWLEDGE_CATEGORIES=Printer
```

After backup/migration/backfill validation, run bounded enrichment in shadow mode and inspect the recorded comparisons before switching that category to `active`. The enhanced comparison uses already verified facts; it does not pretend unverified or missing facts pass. Shadow snapshots contain status, candidate observation IDs, eligible product IDs, selected product and allocation quantities/costs, and are retained in `SUPPLIER_KNOWLEDGE_SHADOW` workflow events with catalogue version ID. The latest requirement record also includes `supplier_knowledge_rollout`. The baseline is the current catalogue-only matching path, not an executable copy of a historical application release.

Rollback: set the mode to `off` and restart native services. No knowledge table, document, assertion, mapping, quotation or approval is deleted. Confirmed identity conflicts/manual unmapping continue to veto unsafe same-SKU matches even in baseline mode. A pending offer requiring supplementary evidence is revalidated at quotation creation and fails if it is no longer eligible. Existing immutable quotation versions remain intact.

If jobs were attempted while disabled, they are terminal domain failures rather than network retries. After re-enabling, schedule a new bounded enrichment revision (`--revision` on `app.services.research_queue`) to retry them. Do not delete jobs or evidence to reset state.

The feature flags control knowledge use/research, not the parser improvements, supplier import history, manual knowledge review or the product-option UI. Imports can still maintain identity records while the matching feature is off. Tests explicitly enable active mode; real deployments default to off.

Broad source categories remain candidates for more specific requests: for example `Accessory` for `Mouse`, and `Unclassified` for a specified category. They require `product_type` evidence to pass. Catalogue product_type can be used in all modes; supplementary verified facts require active mode. Research may inspect a parent/unclassified category when it could contain a product in the allowlist (Mouse allows investigating Accessory), without activating all parent-category customer enquiries. Quotation revalidation uses the requested category's mode.

Validation: synthetic printer enquiry (3000 pages/month/device, quantity 2) differs in shadow mode, becomes eligible in active mode, loses eligibility outside its category/off, and becomes eligible again after re-enabling without re-fetching evidence. Off-mode workers do not call search/capture. Live-data shadow comparison and staged activation have not yet been performed.

Live checkpoint, 2026-10-30: the historical validation statement above is superseded by the 25-scenario clone shadow report and live Printer/Mouse activation recorded in `SUPPLIER_FIRST_IMPLEMENTATION_STATUS.md`. Live migration/backfill preserved original business rows. Five-printer enrichment is running; global activation and whole-catalogue batch launch remain outstanding. Keep PEAK_MOCK. Native HTTPS capture uses truststore system certificate validation, with no insecure fallback; previously failed TLS jobs were explicitly retried after the native-service restart.

Subsequent checkpoint: the five-printer pilot settled, real enriched inventory passed normalized enquiry-to-preview/approval validation in an isolated live-data clone, and knowledge activation now applies globally (`SUPPLIER_KNOWLEDGE_CATEGORIES=`). All 1,324 distinct current identities were scheduled in batches of 100 under revision `whole-catalogue-20261030-v1`; background completion remains pending. See `.tmp/whole-catalogue-enrichment.json` and the implementation status for evidence and limitations. Rollback remains mode `off` plus native-service restart; the category-limited configuration is separately preserved as `pre-global.env.local`.

## Bounded enquiry wait

`SUPPLIER_RESEARCH_WAIT_SECONDS` defaults to 90 (allowed range 0–3600). When no supplier offer is yet eligible and research is queued, the enquiry item retains an absolute `wait_until` and a deduplicated, delayed reevaluation job. Reevaluation does not extend the original deadline. Setting zero allows immediate external alternatives while supplier research continues.

Before the deadline, pending research/manual evidence review receives priority. After it, the report may search external alternatives while explicitly retaining unresolved supplier candidates and their pending/review counts. Existing research jobs and evidence are not cancelled or marked failed. Evidence arriving later can still make the supplier offer eligible. Closed, already quoted, or already resolved items do not receive a deadline-triggered reevaluation.

The delay is durable queue scheduling, not an in-process sleep. It survives native-service restart and has priority over bulk enrichment when claimable. It does not preempt an operation already executing, so 90 seconds is the research waiting threshold, not a guaranteed end-to-end response time. Report rendering also checks the persisted deadline independently. Historical coverage without a deadline uses the original discovery-job creation time for the report fallback; existing open enquiries need a scheduled deadline if they were created before this version and have never been reevaluated.
