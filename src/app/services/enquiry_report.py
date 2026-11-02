import json
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select

from app.domain.enums import EnquiryStatus
from app.domain.matching import missing_requirement_fields
from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueProduct, ComparisonCandidate, EnquiryItem, EnquiryRequirement
from app.config import get_settings
from app.domain.peak import tax_totals
from app.domain.web_stock import only_in_stock


def money(value):
    return f"{Decimal(value):,.2f}"


def requirement_description(requirements):
    categories = {"Business notebook": "โน้ตบุ๊กธุรกิจ", "Notebook": "โน้ตบุ๊ก",
                  "Gaming notebook": "โน้ตบุ๊กเกมมิง", "Desktop": "คอมพิวเตอร์ตั้งโต๊ะ"}
    details = []
    if requirements.exact_sku:
        details.append(f"Part number {requirements.exact_sku}")
    for value in (categories.get(requirements.category, requirements.category), requirements.brand, requirements.cpu_family):
        if value:
            details.append(str(value))
    for field, label, unit in (("installed_ram_gb_min", "RAM ≥", "GB"),
                              ("ssd_gb_min", "SSD ≥", "GB"),
                              ("included_warranty_years_min", "ประกัน ≥", "ปี")):
        value = getattr(requirements, field)
        if value is not None:
            details.append(f"{label} {value} {unit}")
    if requirements.os_edition:
        details.append(requirements.os_edition)
    if requirements.screen_size_inches is not None:
        details.append(f"จอ {requirements.screen_size_inches:g} นิ้ว")
    if requirements.budget is not None:
        details.append(f"งบ {money(requirements.budget)} บาท")
    for key, value in requirements.extra_constraints.items():
        label = {"gpu_model": "GPU", "gpu": "GPU", "ram_type": "ชนิด RAM"}.get(key, key.replace("_", " "))
        details.append(f"{label}: {value}")
    return " • ".join(details) or "ยังไม่ระบุสเปกสินค้า"


def compact(value, limit=250):
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def product_title(requirements):
    model = requirements.extra_constraints.get("model")
    title = " ".join(str(v) for v in (requirements.brand, model or requirements.exact_sku) if v)
    return title or requirements.exact_sku or requirements.category or "สินค้าไม่ระบุรุ่น"


def requirement_lines(requirements):
    fields = [
        ("รหัสสินค้า / P/N", requirements.exact_sku),
        ("ประเภท", requirements.category),
        ("CPU", requirements.cpu_family),
        ("RAM ขั้นต่ำ", f"{requirements.installed_ram_gb_min} GB" if requirements.installed_ram_gb_min is not None else None),
        ("SSD ขั้นต่ำ", f"{requirements.ssd_gb_min} GB" if requirements.ssd_gb_min is not None else None),
        ("จอ", f"{requirements.screen_size_inches:g} นิ้ว" if requirements.screen_size_inches is not None else None),
        ("ระบบปฏิบัติการ", requirements.os_edition),
        ("ประกันขั้นต่ำ", f"{requirements.included_warranty_years_min} ปี" if requirements.included_warranty_years_min is not None else None),
        ("งบรวม", f"฿{money(requirements.budget)}" if requirements.budget is not None else None),
    ]
    labels = {"model": "รุ่น", "model_year": "ปีรุ่น", "storage_capacity_gb": "ความจุ",
              "keyboard_layout": "คีย์บอร์ด", "keyboard_language": "ภาษาคีย์บอร์ด",
              "color": "สี", "regional_variant": "ตลาด", "gpu_model": "GPU", "ram_type": "ชนิด RAM",
              "monthly_print_volume": "ปริมาณพิมพ์ต่อเดือนต่อเครื่อง"}
    fields.extend((labels.get(key, key.replace("_", " ")), value)
                  for key, value in requirements.extra_constraints.items() if key != "model")
    return [f"- {label}: {' '.join(str(value).split())}" for label, value in fields if value is not None]


def price_lines(result, settings):
    vat, total = tax_totals(result.line_total, settings.peak_tax_status, settings.peak_vat_type)
    tax_label = "EX VAT" if settings.peak_tax_status == 0 and settings.peak_vat_type == 3 else (
        "INC VAT" if settings.peak_tax_status == 1 and settings.peak_vat_type == 3 else "ไม่มี VAT")
    return [f"- ราคาขายต่อหน่วย: ฿{money(result.unit_selling_price)} {tax_label}",
            f"- รวมรายการ: ฿{money(result.line_total)} {tax_label}",
            f"- VAT: ฿{money(vat)}" + (" (รวมอยู่ในราคา)" if settings.peak_tax_status == 1 and settings.peak_vat_type == 3 else ""),
            f"- ยอดรวม: ฿{money(total)}"]


def offer_certainty(offer):
    mismatched = offer.get("mismatched", [])
    if mismatched:
        return "ไม่ผ่านเงื่อนไข: " + ", ".join(evidence_label(key) for key in mismatched)
    unverified = offer.get("unverified", [])
    if unverified:
        return "ยังยืนยันไม่ได้: " + ", ".join(evidence_label(key) for key in unverified)
    return "ตรงเงื่อนไขตามข้อมูลหน้าเว็บ"


def evidence_label(key):
    labels = {"exact_sku": "รหัสสินค้า / P/N", "quantity": "จำนวน", "brand": "ยี่ห้อ",
              "installed_ram_gb_min": "RAM", "ssd_gb_min": "SSD", "cpu_family": "CPU",
              "category": "ประเภทสินค้า", "budget": "งบรวม", "os_edition": "ระบบปฏิบัติการ",
              "included_warranty_years_min": "ประกัน", "model": "รุ่น", "model_year": "ปีรุ่น",
              "storage_capacity_gb": "ความจุ", "color": "สี", "regional_variant": "ตลาด",
              "screen_size_inches": "จอ", "keyboard_layout": "คีย์บอร์ด", "gpu_model": "GPU"}
    key = key.removeprefix("extra_constraints.")
    return labels.get(key, key.replace("_", " "))


def offer_evidence_lines(offer):
    lines = []
    for check in offer.get("checks", []):
        if check.get("status") in {"unverified", "mismatch"} and check.get("evidence"):
            label = evidence_label(check.get("requirement", ""))
            lines.append(f"- ต้องตรวจ {label}: {compact(check['evidence'], 500)}")
    return lines


def message_parts(lines, limit=3500):
    """Telegram counts UTF-16 units; keep whole item lines when they fit."""
    parts, current = [], ""
    for line in lines:
        while line:
            combined = current + ("\n" if current else "") + line
            if len(combined.encode("utf-16-le")) // 2 <= limit:
                current = combined
                break
            if current:
                parts.append(current)
                current = ""
            elif len(line.encode("utf-16-le")) // 2 > limit:
                end, units = 0, 0
                for character in line:
                    units += 2 if ord(character) > 0xFFFF else 1
                    if units > limit:
                        break
                    end += 1
                parts.append(line[:end])
                line = line[end:]
    if current:
        parts.append(current)
    return parts


class EnquiryReportService:
    def __init__(self, factory, clock, supplier_search=None):
        self.factory = factory
        self.clock = clock
        self.supplier_search = supplier_search

    def _persisted_requirements(self, enquiry_id):
        with self.factory() as session:
            items = session.scalars(
                select(EnquiryItem)
                .where(EnquiryItem.enquiry_id == enquiry_id)
                .order_by(EnquiryItem.line_no)
            ).all()
            requirements = []
            for item in items:
                record = session.scalar(
                    select(EnquiryRequirement).where(
                        EnquiryRequirement.enquiry_item_id == item.id
                    )
                )
                raw = dict(record.raw_extraction_json or {}) if record else {}
                parsed = raw.get("requirements")
                if not isinstance(parsed, dict):
                    parsed = {
                        "request_type": item.request_type,
                        "exact_sku": item.exact_sku,
                        "quantity": item.quantity,
                        **(
                            {
                                name: getattr(record, name)
                                for name in (
                                    "category",
                                    "installed_ram_gb_min",
                                    "ssd_gb_min",
                                    "os_edition",
                                    "included_warranty_years_min",
                                    "cpu_family",
                                    "brand",
                                    "screen_size_inches",
                                    "budget",
                                )
                            }
                            if record
                            else {}
                        ),
                        "extra_constraints": record.extra_constraints_json
                        if record
                        else {},
                    }
                requirements.append({"line_no": item.line_no, **{
                    key: value for key, value in parsed.items()
                    if value is not None and value != {} and key != "raw_extraction"
                }})
        if not items:
            raise ValueError("enquiry has no persisted requirements")
        return requirements

    def query_json_messages(self, enquiry_id: int) -> list[str]:
        serialized = json.dumps(
            {"requirements": self._persisted_requirements(enquiry_id)}, ensure_ascii=False, separators=(",", ":")
        )
        chunks = message_parts([serialized], limit=3200)
        return [
            f"Query JSON ({index}/{len(chunks)}) for enquiry #{enquiry_id}:\n{chunk}"
            for index, chunk in enumerate(chunks, start=1)
        ]

    def requirements_messages(self, enquiry_id):
        blocks = []
        for item in self._persisted_requirements(enquiry_id):
            line_no = item.pop("line_no")
            requirements = RequirementSet.model_validate(item)
            blocks.append("\n".join([
                f"{line_no}. {product_title(requirements)} ×{requirements.quantity or '?'}",
                *requirement_lines(requirements),
                "- สกุลเงินใบเสนอราคา: THB",
                "- เป็นสเปกตามคำขอ ยังไม่ใช่การยืนยันราคาและสต็อก",
                *(["- ยังไม่มีรหัสสั่งซื้อ / configuration P/N ที่ระบุแน่นอน"]
                  if not requirements.exact_sku else []),
            ]))
        chunks = message_parts([block + "\n" for block in blocks], limit=3200)
        return [f"สเปกที่ลูกค้าขอ — คำขอ #{enquiry_id} ({index}/{len(chunks)})\n\n{chunk}"
                for index, chunk in enumerate(chunks, 1)]

    def build(self, results, *, check_active=lambda: None):
        lines = [f"ผลหาแหล่งสินค้า — คำขอ #{results[0].enquiry_id}\n{len(results)} รายการ" if results else "ไม่มีรายการสินค้า"]
        controls = []
        for result in results:
            check_active()
            with self.factory() as session:
                item = session.get(EnquiryItem, result.enquiry_item_id)
                record = session.scalar(
                    select(EnquiryRequirement).where(
                        EnquiryRequirement.enquiry_item_id == item.id
                    )
                )
                raw = dict(record.raw_extraction_json)
                requirements = RequirementSet.model_validate(
                    raw.get("requirements")
                    or {
                        "request_type": item.request_type,
                        "exact_sku": item.exact_sku,
                        "quantity": item.quantity,
                        **{
                            name: getattr(record, name)
                            for name in (
                                "category",
                                "installed_ram_gb_min",
                                "ssd_gb_min",
                                "os_edition",
                                "included_warranty_years_min",
                                "cpu_family",
                                "brand",
                                "screen_size_inches",
                                "budget",
                            )
                        },
                        "extra_constraints": record.extra_constraints_json,
                    }
                )
                selected_candidates = (
                    session.scalars(
                        select(ComparisonCandidate).where(
                            ComparisonCandidate.comparison_id == result.comparison_id,
                            ComparisonCandidate.is_selected.is_(True),
                        ).order_by(ComparisonCandidate.rank_order)
                    ).all()
                    if result.comparison_id
                    else []
                )
                product = session.get(CatalogueProduct, selected_candidates[0].catalogue_product_id) if selected_candidates else None
                selected_title = (product.product_name or " ".join(v for v in (product.brand, product.model) if v)) if product else None
            prefix = f"\n{item.line_no}. {selected_title or product_title(requirements)} ×{item.quantity or '?'}\n"
            scope = "\n" + "\n".join(requirement_lines(requirements))
            if raw.get("unmapped_supplier_count", 0):
                lines.append(prefix + f"- มี {raw['unmapped_supplier_count']} รายการ supplier ที่ยังยืนยันรุ่นไม่ได้ เก็บไว้ตรวจต่อ ยังไม่นับเป็นสินค้าที่ตรงคำขอ"
                    + "\n- ตรวจรายการ: " + get_settings().app_base_url.rstrip("/") + "/supplier-mappings")
            if result.status == EnquiryStatus.OFFER_SELECTED:
                allocation_summary = "; ".join(
                    f"{allocation.supplier_code} ×{allocation.quantity}"
                    for allocation in result.allocations
                )
                if not allocation_summary:
                    allocation_summary = result.supplier_code or "Supplier"
                available_stock = sum(
                    candidate.stock_qty or 0 for candidate in selected_candidates
                )
                supplier_codes = {allocation.supplier_id: allocation.supplier_code for allocation in result.allocations}
                evidence = []
                for candidate in selected_candidates:
                    supplier = supplier_codes.get(candidate.supplier_id, result.supplier_code or "Supplier")
                    date = candidate.source_timestamp.date().isoformat() if candidate.source_timestamp else "ไม่ระบุวันที่"
                    evidence.append(f"- {supplier}: สต็อก snapshot {candidate.stock_qty if candidate.stock_qty is not None else 'ไม่ระบุ'} หน่วย; วันที่ {date}")
                    if candidate.unit_cost_thb is not None:
                        evidence.append(f"- {supplier}: ต้นทุนต่อหน่วย ฿{money(candidate.unit_cost_thb)} (ตามข้อมูลที่นำเข้า)")
                lines.append(prefix + "\n".join([
                    "- ✅ พบใน database; ข้อเสนอผ่านเงื่อนไข",
                    f"- SKU: {result.sku_normalized}",
                    f"- ซัพพลายเออร์ / การจัดสรร: {allocation_summary}",
                    *price_lines(result, get_settings()),
                    *evidence,
                    f"- สต็อกรวมตาม snapshot: {available_stock if selected_candidates else 'ไม่ระบุ'} หน่วย",
                    "- ต้องยืนยันสต็อกปัจจุบัน ระยะเวลาส่งมอบ และอายุราคาอีกครั้ง",
                ]))
                controls.append((item.line_no, result.comparison_id))
                continue
            if missing_requirement_fields(requirements):
                lines.append(
                    prefix
                    + "- ⚠️ ต้องการข้อมูลเพิ่ม (Needs clarification)" + scope + "\n- ต้องยืนยัน: "
                    + compact(result.explanation, 1200)
                )
                continue
            search = raw.get("supplier_search")
            from app.services.research_queue import research_state
            with self.factory() as session:
                research = research_state(session, raw.get("supplier_knowledge_research", {}))
            if research["status"] in {"PENDING", "REVIEW_REQUIRED"}:
                expired = research.get("wait_until") and self.clock.now() >= datetime.fromisoformat(research["wait_until"])
                message = (f"กำลังค้นและอ่าน datasheet ของสินค้า supplier ({research['pending_jobs']} งานคงเหลือ)"
                    if research["status"] == "PENDING" else f"พบสเปกจาก datasheet รอตรวจยืนยัน {research['review_count']} ข้อในหน้า Knowledge")
                lines.append(prefix + "- " + message + scope + ("\n- ครบเวลารอเบื้องต้นแล้ว จะแสดงทางเลือกจากเว็บเพิ่ม โดยยังเก็บสินค้า supplier ไว้ตรวจต่อ"
                    if expired else "\n- ยังไม่ได้สรุปว่าสินค้า supplier ไม่ผ่าน และยังไม่ค้นสินค้าภายนอก")
                    + "\n- ตรวจหลักฐานและสถานะ: " + get_settings().app_base_url.rstrip("/") + "/knowledge")
                if not expired:
                    continue
            if research["status"] == "FAILED":
                lines.append(prefix + "- ค้นข้อมูล supplier ได้ไม่ครบ บางงานไม่สำเร็จ จะแสดงสินค้าภายนอกเพิ่มเติมโดยยังไม่ตัดสินค้า supplier ทิ้ง")
            fresh_search = search is None
            if search is None:
                search = (
                    self.supplier_search.search(requirements)
                    if self.supplier_search
                    else {
                        "status": "FAILED",
                        "offers": [],
                        "error": "Supplier search is not configured",
                    }
                )
                search = {**search, "searched_at": self.clock.now().isoformat()}
                check_active()
                with self.factory.begin() as session:
                    stored = session.get(EnquiryRequirement, record.id)
                    stored.raw_extraction_json = {
                        **stored.raw_extraction_json,
                        "supplier_search": search,
                    }
            search = only_in_stock(search)
            database_status = (
                "มีสินค้าใน database แต่ไม่มีข้อเสนอผ่านเงื่อนไข"
                if raw.get("database_product_count", 0)
                else "ไม่พบใน database"
            )
            if requirements.extra_constraints and result.status == EnquiryStatus.NEEDS_CLARIFICATION:
                database_status += "; ยังยืนยันเงื่อนไขพิเศษไม่ได้"
            warnings = search.get("warnings", [])
            coverage_note = (
                "\n- ขอบเขต/ข้อจำกัด: " + compact("; ".join(warnings), 500)
                if warnings
                else ""
            )
            if search["status"] == "FOUND":
                from app.services.web_offers import WebOfferService, RETAILER_HOSTS
                from app.services.public_web import public_url
                from urllib.parse import urlsplit
                web_service = WebOfferService(self.factory, self.clock)
                discoveries = [offer for offer in search["offers"] if public_url(offer.get("url", ""))
                    and (search.get("discovery_source") == "google" or urlsplit(offer["url"]).hostname in RETAILER_HOSTS)]
                snapshots = (web_service.replace(item.id, discoveries) if fresh_search else
                    [web_service.record(item.id, offer) for offer in discoveries])
                details = []
                for offer in search["offers"]:
                    certainty = offer_certainty(offer)
                    details.append(
                        "\n".join([
                            f"\nแหล่งสินค้า: {compact(offer['supplier'], 80)}",
                            f"- สินค้า: {compact(offer['product'], 250)}",
                            *([f"- สรุปสินค้า: {compact(offer['summary'], 800)}"] if offer.get("summary") else []),
                            f"- ราคาตามหน้าเว็บ: {compact(offer['price_text'] or 'ไม่ระบุ', 200)}",
                            f"- สต็อกตามหน้าเว็บ: {compact(offer['stock_text'] or 'ไม่ระบุ', 200)}",
                            f"- {certainty}",
                            *offer_evidence_lines(offer),
                            f"- ตรวจเว็บเมื่อ: {search.get('searched_at', 'ไม่ระบุ')}",
                            "- ต้องยืนยันระยะเวลาส่งมอบ อายุราคา และเงื่อนไขที่ยังไม่มีหลักฐาน",
                            f"- แหล่งอ้างอิง: {offer['url']}",
                        ])
                    )
                lines.append(
                    prefix
                    + f"- 🌐 {database_status}; พบแหล่งสินค้าจากเว็บ (ยังต้องตรวจหลักฐาน)" + scope + "\n"
                    + "\n".join(details)
                    + coverage_note
                )
                if snapshots:
                    lines.append("เลือกร้านและยืนยันเข้ารวมได้จากปุ่มถัดไปใน Telegram หรือดูหลักฐานทั้งหมด: "
                        + get_settings().app_base_url.rstrip("/") + f"/enquiries/{item.enquiry_id}#web-offers")
            elif search["status"] == "NOT_FOUND":
                lines.append(
                    prefix
                    + f"- ❌ {database_status}; ไม่พบข้อเสนอที่ผ่านเงื่อนไขจากเว็บ supplier ไทย (No valid offer)"
                    + scope
                    + coverage_note
                )
            else:
                lines.append(
                    prefix
                    + f"- ⚠️ {database_status}; ค้นเว็บไม่สำเร็จ (No valid offer)" + scope + "\n- รายละเอียด: "
                    + compact(search.get("error", "กรุณาลองใหม่"))
                    + coverage_note
                )
        lines.append("\nสถานะ: " + (f"มี {len(controls)} รายการผ่านเงื่อนไขในฐานข้อมูล; เลือกรายการก่อนสร้างใบเสนอราคา"
                                      if controls else "ยังไม่มีรายการจากฐานข้อมูลพร้อมเลือก; ตรวจหลักฐานเว็บหรือยืนยันข้อมูลที่ขาด"))
        return message_parts(lines), controls
