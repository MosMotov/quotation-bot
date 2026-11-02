# Quotation automation — ติดตั้งบนเครื่องใหม่

ระบบรับ enquiry ผ่าน Gmail/Telegram อ่านข้อความและรูป ค้นหาสินค้า สร้างร่างใบเสนอราคา และให้ทีมอนุมัติผ่าน Telegram มี FastAPI dashboard และ PEAK simulator สำหรับทดสอบ

**แพ็กนี้ไม่มี credential ของผู้พัฒนา** ผู้ clone ต้องสร้างบัญชีและสิทธิ์ของตัวเอง ข้อมูลใน `docs/Sample` สร้างใหม่เพื่อสาธิต ไม่ใช่ข้อมูลลูกค้าหรือผู้ขายจริง

## 1. ให้ AI ติดตั้งให้

Clone repository จากปุ่ม **Code → HTTPS** ของ GitHub แล้วเปิดโฟลเดอร์นั้นใน AI coding agent ที่อ่านไฟล์และรัน PowerShell บน Windows ได้ วางข้อความนี้:

```text
อ่าน AGENTS.md และ README.md ให้ครบ แล้วติดตั้งโปรเจกต์นี้บน Windows เครื่องนี้
ตรวจ prerequisite และ runtime-lock.json ก่อน ใช้ install-local.ps1 และ scripts/setup_local.py
รันเฉพาะ PostgreSQL ใน Docker ส่วน app และ workers ทั้งหมดใช้ Windows .venv
ทำงานติดตั้งและตรวจสอบต่อจนจบ เก็บ credential ในไฟล์ ignored บนเครื่องเท่านั้น
อย่าแสดง secret ในแชท/log อย่าใส่ secret ลง Git อย่าส่งอีเมลหรือสร้างเอกสาร PEAK จริงเพื่อทดสอบ
เมื่อจำเป็นต้องล็อกอินหรือกด consent ให้เปิดหน้าที่เกี่ยวข้องและบอกขั้นตอนที่ฉันต้องทำ
ตรวจ dependency, migration, dashboard, Windows processes และ worker health แยกกัน
รายงานสิ่งที่ผ่านจริงและสิ่งที่ยังรอสิทธิ์บัญชี ห้ามสรุปว่าพร้อมเพียงเพราะ process ยังอยู่
```

AI ติดตั้ง dependency สร้าง config/migration และตรวจระบบได้ เจ้าของบัญชีต้องล็อกอิน Google/Codex, สร้างบอต และกดอนุญาตด้วยตัวเอง หากเครื่องต้องเปิด virtualization/รีสตาร์ต ให้ทำให้เสร็จแล้วสั่ง AI ทำต่อ

## 2. โปรแกรมที่ต้องมี

| โปรแกรม | ติดตั้ง/ตรวจสอบ | ใช้ทำอะไร |
| --- | --- | --- |
| Windows x64 | ใช้ Windows รุ่นที่ Docker Desktop รองรับ | รันบริการทั้งหมดนอกจากฐานข้อมูล |
| Git | [Git for Windows](https://git-scm.com/download/win), `git --version` | clone และอัปเดตโค้ด |
| Python **3.14.5 x64** | [ตัวติดตั้งรุ่นที่ pin](https://www.python.org/downloads/release/python-3145/), `py -3.14 --version` | ต้องตรง `runtime-lock.json`; installer ปฏิเสธเวอร์ชันอื่น |
| Docker Desktop | [ติดตั้งบน Windows](https://docs.docker.com/desktop/setup/install/windows-install/) เปิด Linux containers/WSL2 backend และเปิด Docker Desktop | PostgreSQL 16 เท่านั้น |
| Codex CLI บน Windows | [OpenAI: ติดตั้งและ sign in](https://learn.chatgpt.com/docs/cli), `codex --version` | อ่าน enquiry/รูปและตรวจข้อมูลสินค้า |
| Microsoft Excel desktop | ติดตั้งและเปิดใช้งานด้วยบัญชีของคุณ | export PDF จาก Excel quotation template ผ่าน Windows COM |

Python ที่ pin เป็น baseline ที่ทดสอบไว้ ไม่ใช่คำแนะนำให้แทนรุ่นใหม่ทั้งหมดโดยไม่ตรวจ lock files โครงการนี้ยังไม่มีขั้นตอนติดตั้ง Linux/macOS ที่รับรอง

ติดตั้ง Codex CLI ตามแท็บ Windows ในคู่มือ OpenAI เปิด PowerShell ใหม่ รัน `codex` แล้วเลือก sign in ด้วยบัญชีที่มีสิทธิ์ใช้งาน ต้องใช้ **บัญชี Windows เดียวกับที่รัน workers** การล็อกอินเฉพาะใน WSL ไม่แทนการล็อกอิน native Windows โครงการนี้เรียก Codex CLI ไม่ได้อ่าน `OPENAI_API_KEY` จาก config ของแอป [อ้างอิง OpenAI CLI](https://learn.chatgpt.com/docs/cli)

## 3. Clone และติดตั้ง dependency

แทน `YOUR_REPOSITORY_HTTPS_URL` ด้วย URL ที่คัดลอกจาก repository จริง:

```powershell
git clone YOUR_REPOSITORY_HTTPS_URL quotation
cd quotation
git --version
docker version
docker compose version
py -3.14 --version
codex --version
$pythonPath = py -3.14 -c "import sys; print(sys.executable)"
powershell -NoProfile -ExecutionPolicy Bypass -File .\install-local.ps1 -PythonPath $pythonPath
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe scripts\setup_local.py
```

`install-local.ps1` สร้าง `.venv`, ติดตั้งตาม lock files และ Chromium ของ Playwright ถ้า `.venv` มีอยู่แล้วจะหยุดเพื่อไม่เขียนทับ ให้ AI ตรวจว่าเป็น environment ที่ถูกต้องก่อนตัดสินใจซ่อมหรือสร้างใหม่ ไม่ต้อง activate venv เพื่อรันคำสั่งในคู่มือนี้

`setup_local.py` สร้าง `.env` สำหรับ Docker และ `.env.local` สำหรับแอป ใช้ **รหัส PostgreSQL สุ่มใหม่ต่อเครื่อง** และสร้าง `secrets/` สคริปต์ไม่แสดงรหัสและไม่เขียนทับ config เดิม ห้ามรันสคริปต์นี้บนเครื่องที่มีฐานข้อมูลเก่าแล้วแทนที่ config: การเปลี่ยน POSTGRES_PASSWORD ไม่เปลี่ยนรหัสใน volume เดิม

เปิด `.env.local` ด้วย editor ในเครื่องเพื่อใส่ค่าด้านล่าง อย่าวางไฟล์ config หรือ secret ลงในแชทกับ AI

## 4. รายการ credential และที่เก็บ

| ค่า | ได้จากไหน | ใส่ไว้ที่ไหน |
| --- | --- | --- |
| `POSTGRES_PASSWORD`, `DATABASE_URL` | `scripts/setup_local.py` สร้างและจับคู่ให้อัตโนมัติ | `.env` และ `.env.local` |
| `TELEGRAM_BOT_TOKEN` | Telegram **@BotFather → /newbot** | `.env.local` |
| `TELEGRAM_ALLOWED_USER_ID`, `TELEGRAM_ALLOWED_CHAT_ID` | ข้อความ private ของเจ้าของผ่าน helper ในข้อ 5 | `.env.local` |
| `GMAIL_CLIENT_ID` | Google Cloud → Google Auth Platform → Clients | `.env.local` หรือไฟล์ UTF-8 แยกตามข้อ 6 |
| `GMAIL_CLIENT_SECRET` | OAuth client เดียวกับ Client ID | `.env.local` หรือ `GMAIL_CLIENT_SECRET_FILE` |
| `GMAIL_REFRESH_TOKEN` | OAuth Playground ที่ใช้ client ของคุณ | `.env.local` หรือ `GMAIL_REFRESH_TOKEN_FILE` |
| `GMAIL_EXPECTED_EMAIL` | กล่องเมลที่คุณยินยอมให้ระบบอ่าน | `.env.local` |
| `SERPER_API_KEY` | บัญชีของคุณที่ [Serper](https://serper.dev/) | `secrets/serper-api-key.txt` และตั้ง `SERPER_API_KEY_FILE` |
| `PEAK_CONNECT_ID`, `PEAK_CONNECT_KEY` | PEAK ออก credential สำหรับการเชื่อมต่อ API | `.env.local`; ไม่ต้องใช้ใน PEAK_MOCK |
| `PEAK_USER_TOKEN` | เจ้าของกิจการอนุญาตการเชื่อมต่อ PEAK | `.env.local`; ไม่ต้องใช้ใน PEAK_MOCK |
| Codex authentication | sign in ผ่าน `codex` บน Windows | Codex จัดการเองนอก repository ห้ามคัดลอก auth ของคนอื่น |

`.env` เก็บเฉพาะค่า PostgreSQL ส่วน `.env.local` มีค่าของแอปทั้งหมด แอปโหลด `.env.local` ทับ `.env` และ **environment variables ของ process ทับทั้งสองไฟล์** หากแก้ไฟล์แล้วไม่เปลี่ยน ให้ตรวจชื่อ environment variable ที่ค้างอยู่โดยไม่พิมพ์ค่าลับ

ไฟล์ที่ลงท้าย `_FILE` ต้องมี **ค่า secret ตัวเดียว** เป็น UTF-8 ไม่ใช่ JSON download ทั้งก้อน ตั้งค่าตัวแปร inline ว่างเมื่อเลือกใช้ไฟล์ และอย่าเติม `"` รอบค่าภายในไฟล์ secret ใส่ path เช่น `./secrets/gmail-client-secret.txt` ห้ามใช้ path ของเครื่องผู้พัฒนา

## 5. สร้าง Telegram bot และกำหนดเจ้าของ

1. เปิด Telegram หา **@BotFather** บัญชีทางการ ส่ง `/newbot` ตั้งชื่อและ username ตามขั้นตอน คัดลอก bot token เก็บใน `.env.local` ช่อง `TELEGRAM_BOT_TOKEN` [Telegram: สร้างบอต](https://core.telegram.org/bots)
2. ขณะยังไม่เริ่ม worker รัน helper ด้านล่าง ใส่ token ที่ prompt ซึ่งซ่อนการพิมพ์ แล้วส่ง `/start` ใน **private chat กับบอตที่เพิ่งสร้าง** ภายใน 45 วินาที

   ```powershell
   .\.venv\Scripts\python.exe scripts\telegram_owner.py
   ```

3. helper แสดงเฉพาะ `TELEGRAM_ALLOWED_USER_ID` และ `TELEGRAM_ALLOWED_CHAT_ID` นำคู่ ID ของเจ้าของใส่ `.env.local` ถ้าไม่พบข้อความ ให้ส่งใหม่แล้วรันซ้ำ ใช้บอตใหม่เฉพาะ installation นี้เพื่อไม่ให้ poller ชนเครื่องอื่น ห้ามใช้ webhook และ polling พร้อมกัน [Telegram Bot API](https://core.telegram.org/bots/api#getupdates)
4. ให้ owner ID เป็นบัญชีคุณ และ chat ID เริ่มต้นเป็น private chat ของคุณ ไม่ใช้ `0` ไม่ใส่ bot ID แทน user ID
5. หลังระบบเริ่มได้ สร้างกลุ่มเชิญบอตและทีม เจ้าของส่ง `/setgroup` ภายในกลุ่ม Reply ข้อความเพื่อนด้วย `/allow` จึงให้สิทธิ์กดเลือกสินค้า/Approve ได้ `/team` ดูสมาชิกและ `/revoke` ถอนสิทธิ์ การเข้าเป็นสมาชิกกลุ่มอย่างเดียวไม่ให้สิทธิ์
6. ต้องการให้วิเคราะห์ข้อความ/รูปทั่วไปในกลุ่ม: ที่ @BotFather ส่ง `/setprivacy` เลือกบอต → **Disable** แล้วนำบอตออกและเพิ่มเข้ากลุ่มใหม่ตามคำแนะนำ BotFather ตรวจว่าบอตได้รับข้อความธรรมดาจริง [Privacy mode](https://core.telegram.org/bots/features#privacy-mode)

เฉพาะเจ้าของจัดการสมาชิก เปลี่ยนกลุ่ม และต่ออายุ Gmail ได้ ทีมตอบคำถาม enquiry ด้วย **Reply ที่คำถามบอต** เพื่อให้ต่อบริบทเดิมได้แน่นอน

## 6. Google Cloud, Gmail OAuth และ refresh token ครั้งแรก

โค้ดรับอีเมลปัจจุบันรองรับ **Gmail API** บัญชี Outlook/Microsoft 365 ต้องเพิ่ม provider ก่อน การใส่อีเมล Outlook ใน config ไม่ทำให้รองรับอัตโนมัติ

### สร้าง OAuth client

1. เปิด [Google Cloud Console](https://console.cloud.google.com/) ด้วยบัญชีที่มีสิทธิ์สร้าง project สร้าง project สำหรับ installation นี้และเลือก project ให้ถูก
2. ไป **APIs & Services → Library → Gmail API → Enable** ไม่ต้องสร้าง service account และไม่ใช้ API key แทน OAuth [Gmail setup](https://developers.google.com/workspace/gmail/api/quickstart/python)
3. ไป **Google Auth Platform → Branding** กรอก App name, support email และ developer contact ที่ระบบบังคับให้ครบ
4. ที่ **Audience** ใช้ External / Testing สำหรับการทดสอบ เพิ่มอีเมล **กล่องรับเมลของระบบ** ใน Test users
5. ที่ **Data Access** เพิ่ม scope `https://www.googleapis.com/auth/gmail.readonly`
6. ที่ **Clients → Create client → Web application** เพิ่ม **Authorized redirect URI** เป็น `https://developers.google.com/oauthplayground` ตรงทุกตัว **ไม่มี slash ต่อท้าย** ช่อง JavaScript origins ไม่ใช่ช่องแทน redirect URI
7. คัดลอก Client ID และ Client secret ของ client นี้ ลง `.env.local` ที่ `GMAIL_CLIENT_ID` และ `GMAIL_CLIENT_SECRET` หากดาวน์โหลด JSON ให้เก็บใน `secrets/` และแยกเฉพาะค่าที่ต้องใช้ โค้ดไม่อ่าน JSON ทั้งก้อนผ่าน `_FILE`

### ขอ token ครั้งแรกก่อนเริ่ม services

1. เปิด [OAuth Playground](https://developers.google.com/oauthplayground/) คลิกเฟือง ตั้ง **Use your own OAuth credentials** ใส่ Client ID/secret เดียวกับ config, Access type **Offline**, Force prompt **Consent**
2. ที่ Step 1 ใส่ scope `https://www.googleapis.com/auth/gmail.readonly` แล้วกด Authorize APIs
3. เลือก **บัญชีกล่องเมลที่จะให้ระบบอ่าน** และอนุญาต สำหรับแอปของตัวเองใน Testing อาจมีหน้าแอปยังไม่ verified ให้ตรวจชื่อ client/project ให้ตรงก่อนทำต่อ
4. กลับ Step 2 กด **Exchange authorization code for tokens** คัดลอก **Refresh token** ลง `GMAIL_REFRESH_TOKEN` ห้ามใส่ Access token แทน หากไม่มี refresh token ให้ตรวจ Offline/Consent และใช้ OAuth client ของคุณเอง
5. ตั้ง `GMAIL_EXPECTED_EMAIL` เป็นกล่องเมลเดียวกัน, `GMAIL_USER_ID=me`, `GMAIL_QUERY=in:inbox` และเก็บ `GMAIL_MANAGED_TOKEN_FILE=./secrets/gmail-managed-token.json` ไว้

ขั้นตอน Playground อ้างอิง [Google OAuth Playground](https://developers.google.com/oauthplayground/) การใช้ External/Testing กับ Gmail scope ทำให้ refresh token อายุ **7 วัน** ส่วน refresh token อาจถูก revoke ด้วยเหตุอื่นได้ด้วย [Google token expiration](https://developers.google.com/identity/protocols/oauth2#expiration)

### ต่ออายุภายหลังจากมือถือผ่าน Telegram

เมื่อระบบรันแล้ว เจ้าของส่ง `/gmail_reconnect your-mailbox@example.com` ใน **private chat กับบอต** แทนอีเมลด้วยกล่องเมลจริง กดลิงก์ Google และอนุญาต จากหน้าที่ redirect ไป Playground ให้ copy **URL ทั้งบรรทัด** ที่มี code/state กลับส่งให้บอตภายใน 10 นาที รอบนี้ **ไม่กด Exchange ใน Playground** เพราะบอตแลกรหัสให้เอง ไม่ต้องมี public HTTPS URL

URL นี้มีรหัสอนุญาตชั่วคราว ส่งเฉพาะแชทส่วนตัวกับบอต บอตพยายามลบข้อความหลังรับแล้ว โทเคนใหม่เก็บใน `secrets/gmail-managed-token.json` และ Gmail worker โหลดใหม่อัตโนมัติ ห้ามตั้ง `GMAIL_REFRESH_TOKEN` เป็น Windows environment override เพราะ flow ต่ออายุจะขอให้เอา override ออกก่อน ใช้ `/gmail_cancel` ยกเลิก ดูรายละเอียด [Telegram/Gmail workflow](docs/TELEGRAM_TEAM_AND_GMAIL.md)

## 7. ค้นหาสินค้าบนเว็บด้วย Serper

สมัคร/เข้าสู่ระบบ [serper.dev](https://serper.dev/) ด้วยบัญชีของคุณ เปิด dashboard/API key คัดลอก key ลงไฟล์ `secrets/serper-api-key.txt` ตั้ง `.env.local`:

```dotenv
SERPER_API_KEY=
SERPER_API_KEY_FILE=./secrets/serper-api-key.txt
```

ตรวจ quota ของบัญชีก่อนใช้งาน การค้นหาผ่าน Serper และการเปิดเว็บด้วย Playwright เป็นคนละขั้น: ต้องติดตั้ง Chromium ด้วย เว็บที่ปิดกั้นหรือข้อมูลกำกวมอาจตรวจยืนยันสินค้าไม่ได้ ระบบไม่รับรองว่าค้นเจอครบทุกชิ้น ดู [Retailer search](docs/RETAILER_SEARCH.md)

config ตัวอย่างใช้ `CODEX_ENQUIRY_MODEL=gpt-6.1-sol` และ `CODEX_WEB_PRODUCT_MODEL=gpt-6-luna` ตาม baseline ของโครงการ บัญชีใหม่ต้องมีสิทธิ์เรียกชื่อโมเดลเหล่านี้ ให้ AI ทดสอบงานจำลองสั้น ๆ ก่อน หากบัญชีไม่มีสิทธิ์ ให้รายงานและขอเลือกโมเดลที่ใช้งานได้ก่อนเปลี่ยน config อย่าเปลี่ยนชื่อโมเดลเงียบ ๆ

## 8. PEAK และข้อมูลกิจการ

**ติดตั้งครั้งแรกใช้ `QUOTATION_PROVIDER=PEAK_MOCK`** พร้อม `QUOTATION_PROVIDER_URL=http://127.0.0.1:8010` ไม่ต้องขอ PEAK secret เพื่อทดสอบ simulator

หากจะเชื่อมกิจการจริง:

1. ให้เจ้าของติดต่อ/สมัครเชื่อมต่อผ่าน [PEAK Developers](https://www.peakaccount.com/developers) เพื่อรับ connectId, credential และ Application Code ที่ตรง environment ของกิจการ
2. สำหรับเอกสาร API ปัจจุบันที่ใช้ **password**: ใส่ connectId ใน `PEAK_CONNECT_ID`, ใส่ password ที่ PEAK ออกให้ใน `PEAK_CONNECT_KEY` และตั้ง `PEAK_TOKEN_CREDENTIAL_FIELD=password` ตัว adapter รองรับชื่อ field นี้ อย่าใส่ Application Code แทน password หาก PEAK ออก credential แบบ connectKey ให้ตั้ง field เป็น `connectKey` ตามสัญญา API นั้น [Client Token guide](https://developers.peakaccount.com/reference/peak-api-client-token-guide)
3. เจ้าของกิจการเข้า PEAK → ตั้งค่าเชื่อมต่อแอปพลิเคชันภายนอก ใส่ Application Code และยืนยัน consent ตาม flow ของ PEAK จากนั้นนำ **User Token ของกิจการนั้น** ใส่ `PEAK_USER_TOKEN` [User Token guide](https://developers.peakaccount.com/reference/peak-api-user-token-guide)
4. ตั้ง `PEAK_ACCOUNT_KEY` เป็นชื่อแยกบัญชีที่คุณกำหนดเอง เช่น `my-company-production` ค่านี้ไม่ใช่ secret ที่ PEAK ออกให้ ตั้ง `PEAK_ENVIRONMENT=PRODUCTION`, `PEAK_API_BASE_URL=https://api.peakaccount.com`, `PEAK_AUTO_CREATE_IDENTITIES=false` และเปลี่ยน `QUOTATION_PROVIDER=PEAK` เมื่อพร้อมใช้จริงเท่านั้น
5. ต้องนำเข้า contact/product mappings ของกิจการเองก่อนสร้างเอกสารจริง ข้อมูล demo ไม่ใช่ PEAK IDs จริง ให้ใช้ขั้นตอน UAT ของโครงการตรวจ mapping กับบัญชี UAT แยกก่อน ดูคำสั่ง `.\.venv\Scripts\python.exe -m app.peak_uat --help` ห้ามทดสอบสร้างเอกสาร production โดยไม่ได้รับคำสั่งจากเจ้าของ

ไฟล์ `.env.uat.example` เป็น template แยกสำหรับ PEAK UAT **อย่า copy ทับ config ทั้งไฟล์** UAT ใช้ host `https://peakengineapidev.azurewebsites.net` และ credential UAT ของคุณ ตรวจ API contract/สิทธิ์ของบัญชีจริงก่อนเรียก ถ้า PEAK เปลี่ยน schema ต้องตรวจ adapter ก่อน

ถ้าต้องการหัวเอกสารของคุณ ตั้ง `QUOTATION_SELLER_PROFILE_FILE=./secrets/seller-profile.json` สร้าง JSON ที่มี `name`, `address`, `tax_number`, `branch`, `phone`, `email` ของกิจการเอง ห้ามเผยแพร่ไฟล์นี้ แค็ตตาล็อก/stock/ลูกค้าจริงนำเข้าภายหลังใน installation ส่วนตัวตาม [โครงสร้างระบบ](docs/ARCHITECTURE_AND_LIMITATIONS.md)

## 9. เริ่มระบบและตรวจให้ครบ

สคริปต์เริ่มระบบจะเปิด **ทุก worker รวม Telegram/Gmail** จึงต้องตั้ง credential ข้อ 5–6 ให้ครบก่อน Serper ต้องมีเมื่อทดสอบค้นเว็บ ส่วน PEAK จริงเป็นทางเลือก

```powershell
.\start-demo.bat
docker compose ps
powershell -NoProfile -ExecutionPolicy Bypass -File .\check-system.ps1
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod http://127.0.0.1:8000/health/workers
Get-CimInstance Win32_Process |
  Where-Object { $_.ExecutablePath -eq "$PWD\.venv\Scripts\python.exe" } |
  Select-Object ProcessId, ExecutablePath, CommandLine
```

เปิด [Dashboard](http://127.0.0.1:8000/dashboard) ตรวจ PostgreSQL healthy, app/mock ports 8000/8010 และ job/Telegram/Gmail worker healthy หลังรอ polling/heartbeat หนึ่งรอบ ตรวจว่าทั้งห้าบริการเป็น process ของ Windows จาก `.venv` มี supervisor เพิ่มได้ Dashboard ไม่มีระบบล็อกอิน ให้ใช้บน localhost; ไม่เปิด port ต่อสาธารณะ

**ห้าม `docker compose up` แบบไม่ระบุบริการ และห้ามเปิด profiles เพื่อรัน app/workers** ถ้าฐานข้อมูลรันแล้ว เริ่มเฉพาะ native services ด้วย:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-local.ps1
```

ทดสอบจาก Telegram ด้วยข้อความ “ขอราคาเมาส์ Logitech M185 จำนวน 2 ตัว” และภาพที่มีคำขอเดียวกัน ทดลองไม่ใส่จำนวนแล้ว Reply คำถามด้วย “2 ตัว” ตรวจว่าต่อบริบทเดิมได้ ให้หยุดก่อน Approve หากไม่ต้องการสร้างใบเสนอราคา ทดสอบรับ Gmail ด้วยอีเมลจำลองที่ส่งเข้ากล่องเมลของคุณเองแล้วตรวจ dashboard/worker health

หยุดทั้งหมดด้วย `.\stop-demo.bat`; หยุดเฉพาะ Windows services ด้วย `powershell -NoProfile -ExecutionPolicy Bypass -File .\stop-local.ps1` เครื่องต้องเปิดอยู่เพื่อรับข้อความและอีเมลจากมือถือ ไม่ต้องมี public URL สำหรับ polling และ Gmail reconnect แบบนี้

## 10. ทดสอบโค้ดและแก้ปัญหา

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit -q
```

Integration tests ต้องใช้ฐานข้อมูล **ลงท้าย `_test` เท่านั้น** และจะสร้าง schema ใหม่ สร้าง `DATABASE_URL` ของ test โดยเปลี่ยนชื่อ database ท้าย URL จาก config ส่วนตัวเป็น `quotation_test` ใน process ทดสอบ ห้ามใช้ production DB และห้ามพิมพ์ URL ที่มี password ลง log ฐานข้อมูล test ถูกสร้างอัตโนมัติเมื่อ PostgreSQL volume ใหม่เริ่มครั้งแรก จากนั้นรัน `.\.venv\Scripts\python.exe -m pytest` ใน process ที่ตั้ง test URL แล้ว

คำสั่งนี้อ่าน credential ในเครื่อง เปลี่ยนเฉพาะชื่อฐานข้อมูล และส่งค่าให้ process ทดสอบโดยไม่พิมพ์ URL:

```powershell
@'
import os, subprocess, sys
from app.config import Settings
from sqlalchemy.engine import make_url
url = make_url(Settings().database_url).set(database="quotation_test")
os.environ["DATABASE_URL"] = url.render_as_string(hide_password=False)
raise SystemExit(subprocess.call([sys.executable, "-m", "pytest"]))
'@ | .\.venv\Scripts\python.exe -
```

| อาการ | ตรวจและแก้ |
| --- | --- |
| Docker daemon ไม่พร้อม | เปิด Docker Desktop รอ `docker version` เห็น Server และ Linux engine |
| Python version ไม่ตรง | ใช้ Python 3.14.5 x64 และส่ง executable ที่ถูกให้ `-PythonPath` |
| Gmail `redirect_uri_mismatch` | URI ของ OAuth **Web application** ต้องตรง Playground และไม่มี slash ท้าย |
| Gmail `invalid_grant` | ต่ออายุผ่าน private `/gmail_reconnect` และตรวจบัญชี/Test users |
| worker บอก missing secret | เติม credential ของคุณใน `.env.local` หรือ `_FILE`; ตรวจ process overrides |
| Telegram 409 conflict | มี worker อีกเครื่อง/poller หรือ webhook ใช้ bot token เดียวกัน ให้หยุดตัวที่ซ้ำ |
| บอตไม่เห็นรูป/ข้อความกลุ่ม | Disable Privacy ใน BotFather, เพิ่มบอตเข้ากลุ่มใหม่ และ `/allow` ผู้ส่ง |
| Codex ไม่เจอ/ไม่มีสิทธิ์ | เปิด PowerShell ใหม่ ตรวจ `Get-Command codex`, sign in native Windows และสิทธิ์โมเดล |
| Serper 401/429 | ตรวจ API key/quota; ไม่ใช่ Gmail refresh token |
| port 5432/8000/8010 ถูกใช้ | ให้ AI ระบุ process ที่ใช้ก่อน อย่าฆ่า process ของโปรเจกต์อื่น |
| DB password ไม่ตรงหลังแก้ config | ตรวจ `.env`, `.env.local`, overrides กับรหัสฐานข้อมูลเดิม ไม่ลบ volume เพื่อแก้โดยอัตโนมัติ |
| PDF export จาก workbook ไม่ผ่าน | ตรวจ Excel desktop เปิดได้จริง บัญชี Windows และสิทธิ์ไฟล์ output |

Logs อยู่ใน `data/logs/` ให้ตรวจบนเครื่องและปิดบังข้อมูลส่วนตัวก่อนแชร์ Backup/restore: [LOCAL_MAINTENANCE](docs/LOCAL_MAINTENANCE.md), monitoring: [RUNTIME_MONITORING](docs/RUNTIME_MONITORING.md)

## 11. ไฟล์ที่เผยแพร่และการอัปเดต

`.gitignore` กัน `.env`, `.env.local`, `secrets/`, `data/`, logs, backups, output และ `.venv` ไฟล์ `.env*.example` มีแต่ช่องว่าง/ค่าทั่วไป ไม่ใส่ credential จริงแม้ชั่วคราว ไฟล์ tests อาจใช้ credential ปลอมเพื่อทดสอบ ไม่ใช้เชื่อมบัญชีจริง

`STAGING_MANIFEST.json` บันทึก SHA-256 ของไฟล์ที่เตรียมเผยแพร่และรายการที่ตัดออก ไม่รวม checksum ของตัวเอง ต้นฉบับเอกสารธุรกิจ/ภาพลูกค้าและ tests ที่พึ่งข้อมูลเหล่านั้นถูกตัดออก ใช้ synthetic samples แทน การ clone จึงไม่ดึงข้อมูลกิจการเดิมมาด้วย

ก่อนอัปเดต backup ตามคู่มือ หยุด Windows services, `git pull`, ตรวจ lock files/migrations แล้วติดตั้ง dependency ที่เปลี่ยนก่อนเริ่มใหม่ ห้าม commit private config และห้ามใช้ `reset-demo.bat` เพื่ออัปเดต: reset ล้างข้อมูลเดิม
