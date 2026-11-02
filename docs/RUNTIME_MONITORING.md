# Runtime health and recovery

Start with `start-demo.bat`, or `powershell -NoProfile -ExecutionPolicy Bypass -File .\start-local.ps1` when PostgreSQL is already up. Only PostgreSQL runs in Docker. The app, mock quotation and three workers run from the Windows `.venv`, supervised by the local launcher.

The dashboard shows each worker's heartbeat status. `/health` checks the API and database; `/health/workers` returns JSON with service status, live/recent instances, PID, heartbeat age, progress age, current activity and counters. Its top-level status is `degraded` if a required worker is not healthy. `/metrics` exposes Prometheus text metrics for worker status, cycle/error/work counts, retailer cache/browser counts, recovered leases, queue depth by status and oldest pending job age. Counters reset when an instance restarts; worker start time is provided.

| State | Meaning |
| --- | --- |
| healthy | Recent heartbeat and polling/processing progress |
| starting | Instance registered; business loop has not entered a cycle yet |
| degraded | A polling/handling cycle failed; successful cycles reset consecutive errors |
| stale | No heartbeat for more than 45 seconds |
| stalled | Heartbeats continue, but progress exceeds the configured threshold |
| stopped | Worker exited its loop normally |
| missing | No heartbeat record exists |

Heartbeat writes run independently every 10 seconds and do not advance progress. Exceptions are recorded by class only. Old instances are retained for seven days and only the latest ten per service are returned. Database monitoring failures are logged and do not interrupt normal worker processing; missing fresh heartbeats remain detectable.

For the job worker, completed-unit counts exclude failed attempts. Idle queue polls update progress but retain the last processing error until a job succeeds; otherwise a pending retry could incorrectly make the worker appear healthy. Gmail/Telegram successful API polls clear polling errors.

Job recovery runs at startup and every 30 seconds, including while another job is being processed. It locks at most 100 expired leases per sweep with `SKIP LOCKED`; active leases survive and exhausted attempts become FAILED. Existing job lease renewal and deduplication remain in force. A failed sweep is retried on the next interval.

| Setting | Default |
| --- | --- |
| JOB_RECOVERY_INTERVAL_SECONDS | 30 |
| WORKER_HEARTBEAT_INTERVAL_SECONDS | 10 |
| JOB_WORKER_STALL_SECONDS | 1800 |
| GMAIL_WORKER_STALL_SECONDS | 300 |
| TELEGRAM_WORKER_STALL_SECONDS | 120 |
| WEB_SEARCH_TIMEOUT_SECONDS | 65 |
| WEB_SEARCH_ARTIFACT_DIR | data/web-search |
| CODEX_WEB_PRODUCT_MODEL | gpt-6-luna |
| CODEX_WEB_PRODUCT_REASONING_EFFORT | high |
| SERPER_TIMEOUT_SECONDS | 20 |

Google discovery uses Serper's JSON API on each request. Set `SERPER_API_KEY` or `SERPER_API_KEY_FILE`; credentials are not exposed in metrics or source artifacts. Missing credentials and provider failures return explicit failure codes without navigating to Google or silently consuming additional retries. Captures and analysis artifacts are saved under the configured directory; historical prices or stock are not reused. Seller-page captures share one lazy browser per process with isolated contexts, serialized operations and a deadline that includes queue time. A disconnected browser is relaunched; normal shutdown closes its resources. The legacy retailer cache and Google browser-session settings do not affect the Serper runtime.

Google results include timing, source links, analysis model and failure warnings. Search counts/errors use the existing `retailer_searches_total`, `retailer_search_errors_total` and `retailer_search_seconds_total` metric names. CLI reports use the same search path as workers:

```powershell
.\.venv\Scripts\python.exe -m app.services.retailer_search --requirements data/spec-mouse-demo.json --report output/new-evidence.html
```

All integration tests must use a database whose name ends in `_test`; the fixture resets that database's public schema. Never point tests at the demo database.
