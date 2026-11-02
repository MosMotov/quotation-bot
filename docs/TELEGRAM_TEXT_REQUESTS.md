# Quotation requests from Telegram text and images

Authorized operators can type a quotation/product-price request, paste a customer email, send a photo/screenshot, or attach an image file to the bot. Captions and visible image text are interpreted together. Commands are unnecessary. The bot stores the message once and queues a durable `PROCESS_TELEGRAM_TEXT` job while polling continues. Examples:

- ขอใบเสนอราคาเมาส์ไร้สาย Logitech M185 จำนวน 2 ชิ้น
- ช่วยหาราคาโน้ตบุ๊ก RAM 16GB SSD 512GB จำนวน 3 เครื่อง งบรวม 90,000 บาท
- Pasted email text with product identifiers/specifications and per-line quantities.

Each interpreted message starts a new local `codex exec --ephemeral` run, using the configured enquiry model/effort, an isolated temporary directory, read-only permissions, disabled shell/web search and a validated JSON schema. No CLI session is resumed. Credentials are excluded from the process environment. The model returns intent, requirements and quoted visual evidence; supplier offers, price calculations, stock validation, persistence and quotation generation use backend services. Its output is not a general-purpose action plan. Exact SKUs must appear as complete identifiers in source text, a stored reference, or indexed image transcript and evidence. Dot/slash suffixes must not be silently truncated.

The current catalogue context is loaded for interpretation. If quantity or another mandatory field is missing, or any important clarification remains unresolved, the bot asks before selecting a product or sourcing. It never silently assumes one unit or substitutes a product for an unknown previous model. Reply to the question with text or a clearer image to provide missing details. A reply to a prior sourcing message can also reference that enquiry. Persisted requirements, original customer text, pending questions and validated original images supply the next turn's context; previous assistant claims about prices or stock are not supplier evidence.

Without an explicit reply, only a single clarification request from the last 24 hours can supply context. Multiple pending requests are not arbitrarily merged. A new independent product request does not inherit or resolve another request's missing fields. Follow-up requirements create a new enquiry for review; existing quotation drafts are not silently changed. Existing seller-selection and quotation approval buttons remain authoritative.

Complete requests follow the existing database-first sourcing workflow, followed by Google/Serper when no eligible database offer exists. The operator gets readable requirements, evidence, seller cards and the same quotation/PDF controls. A completed sourcing summary must be delivered before its database offer can be selected. Interpretation alone never creates or approves a quotation. Repeated updates and delivery retries reuse the stored plan/enquiry and cached search result instead of repeating successful model/search work.

Unrelated/random text receives a short explanation of supported quotation tasks. It does not query suppliers or produce invented products. Supplier uploads continue to work; **a supplier name is accepted only by replying to the exact outstanding naming prompt**. A plain text message can no longer accidentally name a supplier.

Scope: text and image product sourcing and quotation requests, up to 20 product lines per message. PNG, JPEG, WebP and GIF images are byte-validated; each image is limited to 20 MB, with at most 10 images and 40 MB across the referenced conversation. Corrupt/unreadable images require a replacement instead of invented specifications. Send additional images using Reply to keep them in the same request. Excel/CSV documents remain supplier imports. Voice, video and PDF enquiry extraction are not supported by this change.

Every received authorized text/image is classified as a request, unclear, or unrelated. An unrelated greeting or picture does not start sourcing or consume another pending request. In groups the bot must receive the message: disable Group Privacy using BotFather when normal group messages should be visible, or address/reply to the bot. Only the owner manages team permissions.

Ambiguous line references require clarification. Seller selection, quotation creation and approval use buttons; arbitrary natural-language database edits, commands and general chat are unsupported. A CLI/dependency failure is retried through the durable queue and reported explicitly after exhaustion.

State is stored in `telegram_text_requests`; migration `c3f817d920ab` adds the image manifest to the existing table. Validated originals remain under the Telegram data directory for retries and follow-ups. Restart native Windows services with `stop-local.ps1`, then `start-local.ps1`; PostgreSQL alone stays in Docker.
