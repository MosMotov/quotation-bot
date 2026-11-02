# เครื่องมือดูแลระบบ local

เครื่องมือชุดนี้คงขั้นตอนค้นสินค้า เลือกร้าน คำนวณราคา และอนุมัติใบเสนอราคาเดิม PostgreSQL อยู่ใน Docker และบริการอื่นรันบน Windows จาก `.venv` ตาม AGENTS.md

## ตรวจระบบ

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\check-system.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\check-system.ps1 -Json
```

ตรวจเวอร์ชัน Python/แพ็กเกจ/Chromium, config, สิทธิ์เขียนไฟล์, พื้นที่ดิสก์, PostgreSQL ที่ตรงกับ Docker service ของโครงการ, migration, process Windows และ heartbeat ของ workers รวมถึงการมีอยู่ของ CLI/ค่าการเชื่อมต่อ

คำสั่งไม่เรียก AI ไม่ค้นเว็บ ไม่ส่ง Telegram ไม่สร้างเอกสาร PEAK และไม่แสดงค่า credentials การมีค่า credential ไม่ได้ยืนยันว่าบัญชีภายนอกยังใช้ได้ ค่า `error` ทำให้ exit code เป็น 1 ส่วน `warning` คืน 0 พร้อมรายละเอียด

## สำรองข้อมูล

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\backup-local.ps1
```

ค่าเริ่มต้นเก็บใน `%LOCALAPPDATA%\Quotation\Backups` นอก OneDrive เปลี่ยนที่เก็บได้ เช่น:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\backup-local.ps1 -BackupRoot D:\QuotationBackups
```

- หยุดบริการ Windows ชั่วคราวเพื่อให้ฐานข้อมูลกับไฟล์ตรงกัน และเปิดกลับเฉพาะเมื่อก่อนสำรองมีบริการทำงานอยู่ รวมถึงเมื่อสำรองไม่สำเร็จตามปกติ
- ใช้ startup mutex เดียวกับ start-local เพื่อกันการเปิดบริการระหว่างสำรอง PostgreSQL ยังทำงานอยู่
- เก็บ PostgreSQL custom-format dump, ไฟล์ supplier/catalogue/attachments ที่ฐานข้อมูลอ้างอิง, เอกสารที่สร้างไว้, หลักฐานค้นหา, template/assets, โค้ด migrations และไฟล์ติดตั้ง/ล็อกเวอร์ชัน
- รวม SQLite ของ PEAK simulator เมื่อมีไฟล์อยู่ เก็บ path ของที่จัดเก็บใน manifest
- ไม่คัดลอก `.env.local`, credentials ที่กำหนดเป็นไฟล์, browser session, PostgreSQL data directory, logs, caches หรือ virtual environment URL ของ Alembic ในชุดสำรองถูกเปลี่ยนเป็นตัวอย่างที่ไม่มี credential จริง
- เปรียบเทียบทุกแถวของฐานข้อมูล และคำนวณ checksum ของ dump/ไฟล์ทั้งหมด โฟลเดอร์ `.partial` จะกลายเป็น backup สำเร็จเมื่อครบทุกขั้นตอนเท่านั้น
- ถ้ามีไฟล์อ้างอิงที่หายอยู่ก่อนแล้ว จะบันทึกใน `missing_source_references` เพื่อให้ตรวจสอบ ไม่สร้างไฟล์ปลอมมาทดแทน

ระหว่างสำรองให้พักการแก้โค้ดหรือไฟล์ข้อมูลด้วยตนเอง ฐานข้อมูลขนาดใหญ่ใช้เวลาตรวจหลายร้อยเมกะไบต์ จึงควรสำรองช่วงที่สะดวกพักบริการ หากเครื่องดับกลางทาง ให้เปิดระบบด้วย `start-demo.bat` หลังเครื่องพร้อม

ชุดสำรองมีข้อมูลธุรกิจที่เป็นความลับ ให้จำกัดสิทธิ์เข้าถึงและเก็บสำเนาแยกเครื่อง/ไดรฟ์ที่เข้ารหัสตามนโยบายลูกค้า สำเนาในดิสก์เดียวกันไม่ช่วยเมื่อดิสก์เสีย เก็บ `.env.local` และ credentials แยกไว้ในที่ปลอดภัยเพื่อใช้ตอนกู้เครื่อง ไม่มีการลบ backup เก่าอัตโนมัติ

## กู้คืนแบบแยกจากข้อมูลเดิม

รันจากโฟลเดอร์โครงการที่มี PostgreSQL พร้อมใช้:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\restore-local.ps1 `
  -BackupPath C:\Backups\backup-YYYYMMDDTHHMMSSZ-id `
  -Destination C:\QuotationRecovery\recovery-001 `
  -DatabaseName quotation_restore_recovery_001
```

Destination ต้องเป็นโฟลเดอร์ใหม่ที่อยู่นอกโครงการที่กำลังใช้ ฐานข้อมูลต้องเป็นชื่อใหม่ขึ้นต้น `quotation_restore_` คำสั่งไม่ทับฐานข้อมูลหรือโฟลเดอร์ที่มีอยู่

ก่อนคืนค่าจะตรวจ checksum ทั้งชุด จากนั้นตรวจทุกแถวหลัง pg_restore และตรวจ checksum ไฟล์ที่คัดลอกอีกครั้ง Path สำหรับเข้าถึงไฟล์และ manifest ของ VST จะชี้ไปพื้นที่กู้คืน ส่วนเนื้อหาธุรกิจ ประวัติ หลักฐานที่ผูก hash และ hash ใบเสนอราคายังคงเดิม

เมื่อเสร็จจะมี `restore-report.json` ระบุฐานข้อมูล พื้นที่กู้คืน และ `settings_paths` ที่ต้องใช้ **ฐานข้อมูลที่กู้กลับถูกตั้ง ALLOW_CONNECTIONS=false** จึงยังไม่ให้ workers เชื่อมต่อหรือส่งงานออกเอง ข้อมูลเดิมและบริการเดิมทำงานต่อได้ระหว่างทดสอบกู้คืน

ถ้ากู้ไม่สำเร็จ ฐานข้อมูลใหม่ที่สร้างไปแล้วจะคงถูกปิดการเชื่อมต่อ และพื้นที่ที่ยังทำไม่ครบมี `.restore-incomplete` อย่านำไปใช้งานจริง ให้ตรวจสาเหตุแล้วกู้ไปชื่อ/โฟลเดอร์ใหม่

## เปิดใช้ข้อมูลที่กู้คืนจริง

1. เปิดเอกสารในโฟลเดอร์กู้คืนและอ่าน `restore-report.json` ตรวจจำนวนข้อมูลและไฟล์ที่ขาดก่อน
2. กระทบยอดกับ PEAK สำหรับเอกสารที่สร้างหลังเวลาสำรอง และตรวจงานค้างก่อนเปิด workers เพื่อป้องกันการทำงานซ้ำจาก snapshot เก่า
3. เปิดการเชื่อมต่อเฉพาะฐานข้อมูลที่กู้คืน:

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\activate-restore.ps1 -RestoreDirectory C:\QuotationRecovery\recovery-001
   ```

   คำสั่งตรวจ recovery identity ที่ผูกกับฐานข้อมูลและ checksum ไฟล์ก่อนเปิดการเชื่อมต่อ ไม่เปิดบริการและไม่ส่งงานเอง

4. หยุดบริการ Windows ด้วย `stop-local.ps1` สำรอง `.env.local` เดิมแยกไว้ แล้วเปลี่ยน DATABASE_URL เฉพาะชื่อฐานข้อมูลเป็นค่าจากรายงาน ตั้งที่เก็บไฟล์ตาม `settings_paths` และคืน credentials จากที่เก็บปลอดภัยของลูกค้า
5. ค่า `MOCK_QUOTATION_DB` ของชุดสำรองรุ่นแรกที่ไม่มีใน settings_paths ให้ใช้ path ของ `mock-quotation.sqlite3` ที่คืนมาใน `file_inventory` หากต้องใช้งาน simulator
6. เปิดด้วย `start-demo.bat` หรือ `start-local.ps1` เมื่อ PostgreSQL พร้อม แล้วรัน `check-system.ps1`

เครื่องมือไม่เปลี่ยนค่า DATABASE_URL หรือแทนที่ข้อมูลใช้งานจริงให้อัตโนมัติ

## Logs

เริ่มจาก `start-local.ps1` ตามเดิม ระบบเปิด managed logging ให้แต่ละบริการ:

- `data/logs/<service>.out.log` และ `.err.log` เป็น log ปัจจุบัน
- หมุนไฟล์ตามขนาดเป็น `.1`, `.2` ฯลฯ โดยนับจำนวน UTF-8 bytes รองรับข้อความภาษาไทย
- เก็บ log ก่อนเริ่ม process รอบใหม่เป็นไฟล์ที่มีเวลา/PID ลงท้าย `.previous`
- ค่าเริ่มต้นไฟล์ละ 10 MiB เก็บ size archives 5 ไฟล์ และ session เก่า 5 ไฟล์ต่อ stream โดย session เก่าเกิน 14 วันถูกลบ
- `supervisor.log` จำกัด 10 MiB และเก็บย้อนหลังไม่เกิน 5 session/14 วัน
- ไฟล์ `.bootstrap.log` ใช้เก็บปัญหาก่อน logging เริ่มทำงาน เก็บย้อนหลัง 5 session/14 วัน ใช้ควบคู่กับ log หลักเมื่อ process เปิดไม่สำเร็จ
- ซ่อน credential ที่ตั้งใน config และรูปแบบ Telegram bot token จาก log หลัก ไม่เปิด HTTP request logging ระดับ INFO ของ httpx

ปรับ log หลักใน `.env.local` แล้ว restart:

```dotenv
QUOTATION_LOG_MAX_BYTES=10485760
QUOTATION_LOG_BACKUP_COUNT=5
QUOTATION_LOG_RETENTION_DAYS=14
```

## ติดตั้งเวอร์ชันที่ตรวจแล้ว

ต้องใช้ Windows 64 bit และ Python เวอร์ชันตรง `runtime-lock.json` ปัจจุบันคือ 3.14.5:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install-local.ps1 -PythonPath C:\Path\To\Python314\python.exe
```

`requirements-windows.lock` ล็อก runtime และ test packages ทุกตัว `requirements-build.lock` ล็อก pip/setuptools/wheel ตัวติดตั้งใช้ --no-deps และติดตั้งโครงการแบบไม่สร้าง build environment ที่เปลี่ยนเวอร์ชันเอง Playwright ถูกล็อกและติดตั้ง Chromium revision ที่มากับเวอร์ชันนั้น

ตัวติดตั้งปฏิเสธการทับ environment ที่มีอยู่ ทดสอบติดตั้งแยกได้ด้วย `-EnvironmentPath data\ops-verification\venv` ถ้าจะอัปเกรดให้สำรองก่อน ตรวจใน environment แยก แล้วเปลี่ยนชุดติดตั้งตามแผน ไม่แก้ไฟล์ lock อัตโนมัติระหว่างเปิดระบบ

แหล่งอ้างอิง: [PostgreSQL pg_dump](https://www.postgresql.org/docs/16/app-pgdump.html), [pip repeatable installs](https://pip.pypa.io/en/stable/topics/repeatable-installs/)
