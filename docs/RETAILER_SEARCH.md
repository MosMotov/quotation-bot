# Google product search through Serper

The database is searched first. Items without eligible database offers use `GoogleSupplierSearch` in both the Windows worker and web review page. The CLI calls the same service.

A Python script sends the product query to Serper's Google Search API, receives JSON results, and opens the discovered seller links with Playwright. There is no retailer allowlist or `site:` restriction: Shopee, JIB, Advice, BaNANA and other public sellers can appear. The runtime does not open Google search pages or depend on a manually verified Google browser session.

## Credentials

Create a Serper account and obtain the API key from its [dashboard/playground](https://serper.dev/playground). Set this in the ignored `.env.local` file:

```dotenv
SERPER_API_KEY=your-key
SERPER_TIMEOUT_SECONDS=20
```

Alternatively, put only the key in a private UTF-8 text file under the ignored `secrets/` directory and configure `SERPER_API_KEY_FILE=./secrets/serper-api-key.txt`. Leave `SERPER_API_KEY` empty when using a key file. Key files are read on every search. Changes to `.env.local` require restarting the Windows services with `stop-local.ps1`, then `start-local.ps1`; PostgreSQL stays in Docker.

The key is sent only in the `X-API-KEY` header to `https://google.serper.dev/search`. It is never passed to seller browsers, Codex, search result artifacts or frontend HTML. Provider error bodies are not echoed. There is no automatic subscription, plan purchase or retry that consumes additional queries.

## CLI

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
.\.venv\Scripts\python.exe -m app.services.retailer_search --exact-sku M185 --quantity 2 --budget 1000 --report output/google-m185.html
```

`--requirements requirements.json` accepts the complete RequirementSet, including extra constraints. Other options include `--category`, `--brand`, `--cpu`, `--min-ram`, `--min-ssd`, `--os-edition`, `--min-warranty` and `--screen-size`. Budget is the total for all units. `--max-details` limits results opened (default 6 in the CLI, 8 in the runtime; maximum 30). `--timeout` bounds discovery and capture; Codex has a separate timeout. `--stores` is removed.

Stdout is JSON. Check `status`: missing credentials and API errors are `FAILED`, not an empty successful search. An explicit empty `organic` result list is `NOT_FOUND`. `--report` writes a new HTML evidence report without overwriting existing files.

## Discovery and capture

Serper receives a POST JSON request containing only the product query, Thailand locale (`gl=th`, `hl=th`), result limit and page number. Customer details and email text are not included. Google organic results are normalized to title, public source URL and snippet. Invalid/private links are rejected and duplicate URLs are removed. No API key is placed in the request URL. Redirects from the API are refused so credentials are not forwarded.

Each search saves a unique directory under `data/web-search/`: `discovery.json` contains normalized Serper results, numbered `.html` files contain full rendered seller pages, `capture.json` contains full captured text and JSON-LD, and `result.json` contains product analysis. Seller pages above 8 MB are rejected. Three product pages are captured concurrently, in isolated browser contexts with service workers and downloads disabled. Private/local navigation destinations and nonstandard ports are blocked, including redirects and subresources.

## Codex analysis and results

Codex CLI receives up to four captured pages per batch, each bounded to 36,000 text characters and 16,000 JSON-LD characters. Complete captures remain on disk. The model does not search, browse or scrape. The explicit default is `gpt-6-luna` with `high` reasoning, selected for focused extraction and structured summaries per [OpenAI guidance](https://learn.chatgpt.com/docs/models). Execution uses an isolated temporary directory, read-only sandbox, disabled web search and shell tool, no user configuration, no persistent thread, and a structured output schema. Unexpected tool-use events are rejected.

The model identifies product pages, summarizes each item in Thai and compares every requirement. Scripts validate verbatim source evidence, numeric THB unit prices, published stock counts, requested quantity and total budget. Missing facts remain unverified. Source URLs come from discovery/capture, never model output.

Only captured single-product pages with evidence-backed matches for product identity and any requested category, brand and exact SKU enter the response. Other specifications, price and stock may remain unverified and are reported explicitly. Unreadable pages and failed analyses are excluded; incomplete searches report a warning or failure. Raw discovery and captures remain in the local artifacts. Quotation confirmation still requires a verified numeric price, current stock evidence, no known mismatch and explicit user review under the existing 30-minute evidence policy.

## Telegram quotation selection

After the search summary, each current seller offer has its own Telegram card with product, cost, requested quantity, stock evidence and uncertainty. Eligible offers expose **ตรวจและเลือกร้านนี้**. This opens the price/specification review, including the calculated selling price and VAT. The final **ยืนยันตรวจครบ** button records the operator's explicit review of price, specifications, unresolved evidence and availability for the requested quantity.

The operator can choose another seller, remove an item and combine web offers with database selections using **สร้างใบเสนอราคารวมรายการที่เลือก**. Selection alone does not create or approve a quotation. The normal draft preview, PDF and approval buttons follow quotation creation. Only one source per enquiry item is selected; switching between database and web sources replaces that item's prior selection.

Unknown price/availability, known mismatches, insufficient stock and expired or superseded evidence cannot be selected. Their source links remain visible. Evidence is checked again on review, confirmation and quotation creation. A confirmation callback without a delivered Telegram review is rejected. Existing website confirmations remain immutable when their offers are selected from Telegram.

## Failure codes

| Code | Meaning | Action |
| --- | --- | --- |
| SERPER_NOT_CONFIGURED | No usable key or key file | Set credentials and restart services if `.env.local` changed |
| SERPER_AUTH_FAILED | Key rejected | Update the Serper API key |
| SERPER_QUOTA_EXHAUSTED | Credits or quota exhausted | Review the Serper account; no plan is bought automatically |
| SERPER_RATE_LIMITED | Provider rate limit | Retry later |
| SERPER_TIMEOUT / SERPER_UNAVAILABLE | Provider or network problem | Check connectivity and retry later |
| SERPER_INVALID_RESPONSE | Malformed response or no usable public links | Review provider status; source data is not fabricated |

Seller pages can still require login or deny automated access; those pages are excluded. Results are bounded; they do not claim complete coverage or the lowest market price. Old retailer adapters and the manual Google-session diagnostic remain available for historical tools/tests but are not called by the runtime.

Settings:

```dotenv
SERPER_API_KEY=
SERPER_API_KEY_FILE=
SERPER_TIMEOUT_SECONDS=20
CODEX_WEB_PRODUCT_MODEL=gpt-6-luna
CODEX_WEB_PRODUCT_REASONING_EFFORT=high
CODEX_TIMEOUT_SECONDS=120
WEB_SEARCH_TIMEOUT_SECONDS=65
WEB_SEARCH_ARTIFACT_DIR=./data/web-search
```
