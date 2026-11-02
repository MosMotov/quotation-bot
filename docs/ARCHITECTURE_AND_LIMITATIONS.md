# Architecture and Limitations

## Runtime shape

- FastAPI provides the operations UI and health endpoint.
- PostgreSQL is the source of truth for imports, comparisons, quotations, approvals, workflow events, audits, and durable jobs.
- `job-worker` claims work with PostgreSQL `FOR UPDATE SKIP LOCKED`. A lease makes interrupted `RUNNING` jobs recoverable after restart.
- Job dedupe keys, Telegram notification keys, Gmail provider message IDs, quotation request IDs, import hashes, and external-provider idempotency keys protect separate side-effect boundaries.
- Gmail and Telegram remain adapters. Business decisions and quotation versioning stay in services backed by PostgreSQL.
- The mock quotation service is intentionally separate and stores its own SQLite data. `SAVE_THEN_TIMEOUT` demonstrates lookup and reconciliation after a lost response.

## Catalogue and offer data

- Catalogue versions are immutable. One completed version is explicitly current; publication and effective timestamps avoid treating the highest database ID as a business decision.
- Typed product fields cover deterministic matching. Optional category-specific workbook columns are stored separately in versioned `attributes_json`; `raw_values_json` remains unmodified source evidence.
- Email analysis receives current catalogue values and additional attribute keys/value samples. Parser normalization, database category filters, domain matching and retailer query mapping share the generic notebook category vocabulary. Generic requests include known Business/Gaming notebook subcategories; explicit subcategory requirements stay specific.
- Specification enquiries require quantity and category; other typed filters apply only when requested. Additional catalogue attributes support exact matching, including GPU formatting normalization. Unknown fields and comparison/range expressions require review; missing or mismatched product attributes cannot qualify. CPU generations and OS editions are never inferred from a different catalogue value.
- Supplier observations are immutable snapshots. Comparisons use the newest source timestamp per supplier/SKU while preserving superseded rows for audit and conflict handling.
- Screen size is stored as decimal inches. Legacy nonnumeric screen text is retained in attributes during migration rather than discarded.
- Customer budget is a maximum customer-facing line total after the injected pricing policy, never a supplier-cost threshold.

## Retry policy

Infrastructure failures retry with bounded delays of 1, 5, 15, then 60 seconds until `max_attempts`. Domain failures are terminal. Stale worker leases return to `PENDING`; workflow and audit events retain each transition.

## Data and secrets

Only PostgreSQL runs in Docker. The app, mock quotation API, and all workers run as Windows processes; their logs and generated files live beneath `data/`. Gmail credentials can be read from the ignored `.env` or files in `secrets/`. `.env`, `.env.local`, `data/`, and `secrets/` must not be committed.

## Known limitations

- The web interface is a localhost operator tool with no web authentication. Telegram supports an owner-managed team in one configured work group; membership and Gmail reconnection remain owner-only.
- Gmail uses polling rather than push notifications.
- Telegram long polling and Gmail polling require real external credentials for live acceptance.
- HTML-to-text conversion is intentionally simple and does not preserve rich layout.
- Flexible catalogue attributes are stored and audited but do not become matching constraints until a typed rule is implemented for that attribute.
- The mock quotation service is not a production accounting or ERP integration.
- Reset deletes local demo state. Back up anything that must be retained.
