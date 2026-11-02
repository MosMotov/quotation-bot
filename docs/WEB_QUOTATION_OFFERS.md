# Combining retailer offers with catalogue items

Open the enquiry link included with web search results. Review the retailer URL, checked time, numeric unit cost, stock, specification checks, source excerpt and available screenshot. Confirm the requested quantity and cost. Add a confirmation note for unknown stock quantity or unresolved specifications.

In **สร้างใบเสนอราคารวม**, select the catalogue and confirmed web offers to include, then create the draft. One source is allowed per enquiry item. Alternatively select catalogue lines in Telegram, confirm the web line on the enquiry page, and use the Telegram combined quotation button. Draft creation persists the same selection for both interfaces.

The system applies the existing markup and tax rules to all lines. PDF/Excel downloads and version approval are available on the quotation page. Approval enqueues the existing PEAK provider workflow. PEAK mock maps web reference codes automatically. Real PEAK uses an existing product mapping when present; otherwise it sends the approved description, quantity, selling price and VAT without `productId`. Catalogue and web lines do not require product setup in PEAK. Customer contact mapping remains required in Production. UAT's explicitly enabled identity provisioning remains unchanged.

Web evidence expires after 30 minutes for confirmation and draft creation. Refresh runs the deterministic retailer search and new evidence must be confirmed again. Unavailable products, missing numeric prices, specification mismatches, insufficient stock and changed requirements cannot be selected. Unknown quantities require operator confirmation, not an inferred stock number. Repeated web products across lines require a displayed stock count sufficient for the total quantity.

Quotation lines retain their web snapshot reference. Archived proof remains accessible at `/web-offers/{id}` after search refresh; historical evidence is not represented as current availability. Web offers never become catalogue products or supplier inventory observations.

Confirmation actor, time and note are immutable. Repeating the same confirmation is idempotent; changing confirmation requires a new retailer snapshot.

## Activation and validation

Migration: `b4e89d760a21`, following worker heartbeat migration `f6a2b981c430`. Start the native Windows runtime using `start-demo.bat` or `start-local.ps1`; PostgreSQL alone runs in Docker. Startup applies migrations.

Integration tests: `tests/integration/test_web_quotations.py` and `tests/integration/test_combined_quotations.py`. Run only against a database ending `_test`; the fixture recreates its public schema. Focused dependency-light tests cover evidence eligibility, expiry/tampering, HTML escaping and callback parsing.
