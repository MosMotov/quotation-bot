import json
import re
from datetime import datetime
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor, as_completed
from time import monotonic

from sqlalchemy import distinct, func, select, text as sql_text

from app.domain.enums import EnquiryStatus
from app.domain.matching import missing_requirement_fields
from app.domain.schemas import RequirementSet
from app.persistence.models import CatalogueProduct, ComparisonCandidate, EnquiryItem, EnquiryRequirement, WebSupplierOffer, WorkflowEvent
from app.config import get_settings
from app.domain.peak import tax_totals
from app.domain.web_stock import only_in_stock
from app.services.mobile_links import management_link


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
              "cable_length_m": "ความยาวสาย (เมตร)", "connector_type": "หัวต่อ", "quantity_unit": "หน่วยบรรจุ",
              "monthly_print_volume": "ปริมาณพิมพ์ต่อเดือนต่อเครื่อง",
              "category": "ประเภทสินค้า", "budget": "งบรวม", "os_edition": "ระบบปฏิบัติการ",
              "included_warranty_years_min": "ประกัน", "model": "รุ่น", "model_year": "ปีรุ่น",
              "storage_capacity_gb": "ความจุ", "color": "สี", "regional_variant": "ตลาด",
              "screen_size_inches": "จอ", "keyboard_layout": "คีย์บอร์ด", "gpu_model": "GPU"}
    key = key.removeprefix("extra_constraints.")
    return labels.get(key, key.replace("_", " "))


def supplier_leads(session, comparison_id):
    return session.execute(sql_text("""
        SELECT sku, supplier, missing FROM supplier_specification_leads
        WHERE comparison_id = :comparison
        ORDER BY matched DESC, jsonb_array_length(missing), sku, supplier LIMIT 3
    """), {"comparison": comparison_id}).mappings().all()


def supplier_lead_gaps(lead):
    return ", ".join(f"{evidence_label(check['requirement'])} {check['requested']}" for check in lead['missing'])


def supplier_stock_leads(session, comparison_ids):
    if not comparison_ids:
        return []
    return session.execute(sql_text("""
        SELECT item.line_no, item.quantity, c.sku_normalized AS sku, s.code AS supplier,
               p.product_name AS title, c.stock_qty
        FROM comparison_candidates c
        JOIN comparisons co ON co.id = c.comparison_id
        JOIN enquiry_items item ON item.id = co.enquiry_item_id
        JOIN catalogue_products p ON p.id = c.catalogue_product_id
        JOIN catalogue_versions v ON v.id = co.catalogue_version_id AND v.is_current
        JOIN supplier_observations o ON o.id = c.supplier_observation_id
        JOIN supplier_imports i ON i.id = o.supplier_import_id AND i.is_current
        JOIN suppliers s ON s.id = c.supplier_id AND s.is_active
        WHERE c.comparison_id = ANY(:ids) AND item.quantity > 0
          AND (c.stock_qty IS NULL OR (c.stock_qty >= 0 AND c.stock_qty < item.quantity))
          AND c.validation_details_json->>'specification_status' = 'pass'
          AND c.validation_details_json->'product_option' IS NULL
          AND c.rejection_codes_json <@ '["UNKNOWN_STOCK","INSUFFICIENT_STOCK"]'::jsonb
        ORDER BY item.line_no, c.stock_qty DESC NULLS LAST, c.sku_normalized, s.code, c.id
    """), {"ids": comparison_ids}).mappings().all()


def supplier_code_suggestions(session, requirements):
    code = requirements.exact_sku
    if not code or not re.fullmatch(r"(?=.*[0-9])[A-Za-z0-9./#_+ -]{4,100}", code.strip()):
        return []
    from app.services.decisions import EnquiryDecisionService
    from app.persistence.models import CatalogueVersion
    version = session.scalar(select(CatalogueVersion.id).where(CatalogueVersion.is_current.is_(True)))
    if version is None or EnquiryDecisionService._query_catalogue(session, version, requirements):
        return []
    return session.execute(sql_text("""
        SELECT DISTINCT s.code AS supplier, p.sku_normalized AS sku
        FROM supplier_products p
        JOIN suppliers s ON s.id = p.supplier_id AND s.is_active
        JOIN supplier_observations o ON o.id = p.latest_observation_id
        JOIN supplier_imports i ON i.id = o.supplier_import_id AND i.is_current
        JOIN catalogue_knowledge_links l ON l.product_id = p.product_id
        JOIN catalogue_products c ON c.id = l.catalogue_product_id
        WHERE p.mapping_status = 'MATCHED' AND c.catalogue_version_id = :version AND c.lifecycle = 'Active'
          AND translate(p.sku_normalized, ' -', '') = :code
          AND (:brand = '' OR lower(c.brand) = :brand)
        ORDER BY sku, supplier LIMIT 3
    """), {"version": version, "code": re.sub(r"[ -]", "", code.upper()),
           "brand": (requirements.brand or "").strip().lower()}).mappings().all()


def offer_evidence_lines(offer):
    lines = []
    for check in offer.get("checks", []):
        if check.get("status") in {"unverified", "mismatch"} and check.get("evidence"):
            label = evidence_label(check.get("requirement", ""))
            lines.append(f"- ต้องตรวจ {label}: {compact(check['evidence'], 500)}")
    return lines


def compact_web_offer(offer, quantity):
    data = offer.evidence_json
    stock = data.get("stock_status")
    count = data.get("stock_count")
    if stock == "out_of_stock":
        availability = "ร้านแจ้งหมด"
    elif stock == "in_stock" and isinstance(count, int):
        availability = f"ร้านแจ้ง {count} ชิ้น" + (" · ต้องเช็กจำนวน" if quantity and count < quantity else "")
    elif stock == "in_stock":
        availability = f"มีสินค้า · เช็กว่าครบ {quantity} ชิ้น" if quantity else "มีสินค้า · เช็กจำนวน"
    else:
        availability = "เช็กสต็อก"
    gaps = [evidence_label(key) for key in data.get("unverified", []) if key not in {"quantity", "stock_status"}]
    price = f"เว็บ ฿{money(offer.unit_cost_thb)}/ชิ้น" if offer.unit_cost_thb else "เช็กราคา"
    suffix = f" · เช็ก{', '.join(gaps[:2])}" if gaps else ""
    host = offer.supplier.removeprefix("www.")
    store = {"jib.co.th": "JIB", "advice.co.th": "Advice", "bnn.in.th": "BaNANA",
             "itcity.in.th": "IT City", "addin.co.th": "Add In"}.get(host, host)
    return f"{compact(store, 45)} · {price} · {availability}{suffix}"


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

    def compact_summary(self, results):
        from app.domain.catalogue_contract import category_key
        from app.services.google_product_search import THAI_RETAIL_CATEGORIES
        from app.services.research_queue import research_state
        from app.services.thai_market import thai_web_offers

        enquiry_id = results[0].enquiry_id
        result_by_item = {row.enquiry_item_id: row for row in results}
        blocks, buttons, exposed = [f"คำขอ #{enquiry_id} · {len(results)} รายการ"], [], []
        settings = get_settings()
        with self.factory() as session:
            items = session.execute(select(EnquiryItem, EnquiryRequirement.raw_extraction_json["requirements"],
                EnquiryRequirement.raw_extraction_json["supplier_search"]["status"].astext,
                EnquiryRequirement.raw_extraction_json["supplier_knowledge_research"],
                EnquiryRequirement.raw_extraction_json["catalogue_only_sku"].astext)
                .outerjoin(EnquiryRequirement, EnquiryRequirement.enquiry_item_id == EnquiryItem.id)
                .where(EnquiryItem.id.in_(result_by_item)).order_by(EnquiryItem.line_no)).all()
            offers_by_item = {}
            for offer in session.scalars(select(WebSupplierOffer).where(
                    WebSupplierOffer.enquiry_item_id.in_(result_by_item), WebSupplierOffer.is_current.is_(True))
                    .order_by(WebSupplierOffer.id)):
                offers_by_item.setdefault(offer.enquiry_item_id, []).append(offer)
            stock_by_line = {}
            comparisons = [row.comparison_id for row in results if row.comparison_id]
            for lead in supplier_stock_leads(session, comparisons):
                stock_by_line.setdefault(lead["line_no"], lead)
            selected_stock = dict(session.execute(select(ComparisonCandidate.comparison_id, func.sum(ComparisonCandidate.stock_qty))
                .where(ComparisonCandidate.comparison_id.in_(comparisons), ComparisonCandidate.is_selected.is_(True))
                .group_by(ComparisonCandidate.comparison_id)).all())
            option_counts = dict(session.execute(select(ComparisonCandidate.comparison_id,
                    func.count(distinct(ComparisonCandidate.catalogue_product_id)))
                .where(ComparisonCandidate.comparison_id.in_(comparisons), ComparisonCandidate.is_eligible.is_(True),
                       ComparisonCandidate.validation_details_json.has_key("product_option"))
                .group_by(ComparisonCandidate.comparison_id)).all())
            for item, req, search_state, research, catalogue_sku in items:
                result = result_by_item[item.id]
                requirements = RequirementSet.model_validate(req) if req else None
                title = product_title(requirements) if requirements else item.exact_sku
                if requirements and requirements.category and title in {requirements.brand, requirements.category}:
                    label = THAI_RETAIL_CATEGORIES.get(category_key(requirements.category), requirements.category)
                    title = f"{label} {requirements.brand}" if requirements.brand else label
                line = item.line_no
                primary = f"{line}. {compact(title or 'สินค้า', 80)} ×{item.quantity or '?'}"
                shop_offers = thai_web_offers(offers_by_item.get(item.id, []))
                if result.status == EnquiryStatus.OFFER_SELECTED:
                    _, total = tax_totals(result.line_total, settings.peak_tax_status, settings.peak_vat_type)
                    suppliers = ", ".join(f"{row.supplier_code} ×{row.quantity}" for row in result.allocations)
                    text = f"✅ {result.sku_normalized} · {compact(suppliers or result.supplier_code or 'Supplier', 65)} · ฿{money(total)} รวม"
                    stock = selected_stock.get(result.comparison_id)
                    if stock is not None:
                        text += f" · สต็อก {stock}"
                    action = (f"o:{result.comparison_id}:0" if option_counts.get(result.comparison_id, 0) > 1
                              else f"c:{result.comparison_id}:u")
                    buttons.append([(f"{line}. เลือกสินค้า", action)])
                    exposed.append((f"enquiry:{enquiry_id}:confirm:{line}:comparison:{result.comparison_id}", "ENQUIRY", enquiry_id))
                elif result.status == EnquiryStatus.NEEDS_CLARIFICATION:
                    missing = missing_requirement_fields(requirements) if requirements else []
                    fields = ", ".join(evidence_label(field) for field in missing if field != "clarification_questions")
                    text = "⚠️ ขอข้อมูลเพิ่ม" + (f" · ระบุ{fields}" if fields else "")
                elif line in stock_by_line:
                    lead = stock_by_line[line]
                    count = lead["stock_qty"] if lead["stock_qty"] is not None else "ไม่ระบุ"
                    text = f"☎️ {lead['supplier']} · {lead['sku']} · ร้านแจ้ง {count} · เช็กว่าครบ {item.quantity} ชิ้น"
                elif shop_offers:
                    best = shop_offers[0]
                    text = f"🌐 {compact(best.product, 75)} · {compact_web_offer(best, item.quantity)}"
                elif catalogue_sku:
                    text = f"☎️ มีรุ่น {catalogue_sku} ในแค็ตตาล็อก · รอราคาและสต็อก"
                elif search_state == "FAILED":
                    text = "⚠️ ค้นเว็บไม่สำเร็จ"
                elif research and research_state(session, research)["status"] in {"PENDING", "REVIEW_REQUIRED"}:
                    text = "⏳ กำลังตรวจหลักฐานสินค้า"
                else:
                    text = "— ยังไม่พบข้อเสนอ"
                blocks.append(primary + "\n" + text)
                if shop_offers and result.status != EnquiryStatus.OFFER_SELECTED:
                    if len(shop_offers) == 1:
                        offer = shop_offers[0]
                        buttons.append([(f"{line}. เพิ่มจากเว็บ", f"w:{offer.id}:a"), (f"{line}. เปิดร้าน", offer.url)])
                        exposed.append((f"enquiry:{enquiry_id}:web-offer:{offer.id}", "WEB_OFFER", offer.id))
                    else:
                        buttons.append([(f"{line}. ดู {len(shop_offers)} ร้าน", f"v:{item.id}:0")])
        return blocks, buttons, exposed

    def iter_ready(self, results, *, check_active=lambda: None):
        submitted = monotonic()
        def build_item(result):
            check_active()
            started = monotonic()
            parts, controls = self.build([result], check_active=check_active)
            return parts, controls, {"queue_seconds": round(started - submitted, 3),
                "work_seconds": round(monotonic() - started, 3)}
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = {pool.submit(build_item, result): result for result in results}
            for future in as_completed(pending):
                check_active()
                parts, controls, timing = future.result()
                yield pending[future], parts, controls, timing

    def _persisted_requirements(self, enquiry_id):
        with self.factory() as session:
            fields = ("category", "installed_ram_gb_min", "ssd_gb_min", "os_edition",
                      "included_warranty_years_min", "cpu_family", "brand", "screen_size_inches", "budget")
            rows = session.execute(
                select(EnquiryItem.line_no, EnquiryItem.request_type, EnquiryItem.exact_sku, EnquiryItem.quantity,
                    *(getattr(EnquiryRequirement, name) for name in fields),
                    EnquiryRequirement.extra_constraints_json.label("extra_constraints"),
                    EnquiryRequirement.raw_extraction_json["requirements"].label("parsed")).outerjoin(
                    EnquiryRequirement, EnquiryRequirement.enquiry_item_id == EnquiryItem.id)
                .where(EnquiryItem.enquiry_id == enquiry_id)
                .order_by(EnquiryItem.line_no)
            ).mappings().all()
            requirements = []
            for row in rows:
                parsed = row["parsed"]
                if not isinstance(parsed, dict):
                    parsed = {key: row[key] for key in ("request_type", "exact_sku", "quantity", *fields, "extra_constraints")}
                requirements.append({"line_no": row["line_no"], **{
                    key: value for key, value in parsed.items()
                    if value is not None and value != {} and key != "raw_extraction"
                }})
        if not rows:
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
                stock_leads = supplier_stock_leads(session, [result.comparison_id]) if result.comparison_id else []
                leads = supplier_leads(session, result.comparison_id) if (
                    result.comparison_id and result.status == EnquiryStatus.NO_VALID_OFFER) else []
                code_hints = supplier_code_suggestions(session, requirements) if (
                    result.status == EnquiryStatus.NO_VALID_OFFER and requirements.request_type.value == "EXACT_SKU" and not leads) else []
                selected_title = (product.product_name or " ".join(v for v in (product.brand, product.model) if v)) if product else None
            prefix = f"\n{item.line_no}. {selected_title or product_title(requirements)} ×{item.quantity or '?'}\n"
            scope = "\n" + "\n".join(requirement_lines(requirements))
            stock_message = None
            if stock_leads:
                stock_lines = []
                for lead in stock_leads[:3]:
                    stock = f"{lead['stock_qty']} หน่วย" if lead['stock_qty'] is not None else "ไม่ระบุจำนวน"
                    title = compact(lead["title"], 100) + " · " if lead["title"] else ""
                    stock_lines.append(f"- {lead['supplier']} · {title}SKU {lead['sku']} · สต็อกที่แจ้ง {stock}")
                if len(stock_leads) > 3:
                    stock_lines.append(f"ดูทั้ง {len(stock_leads)} รายการ: "
                        + management_link(get_settings().app_base_url, f"/enquiries/{item.enquiry_id}#supplier-stock"))
                stock_message = prefix + f"พบสินค้าตรงสเปกใน supplier · ติดต่อร้านเพื่อยืนยันจำนวน {item.quantity} หน่วย\n" + "\n".join(stock_lines)
            if raw.get("unmapped_supplier_count", 0):
                lines.append(prefix + f"- มี {raw['unmapped_supplier_count']} รายการ supplier ที่ยังยืนยันรุ่นไม่ได้ เก็บไว้ตรวจต่อ ยังไม่นับเป็นสินค้าที่ตรงคำขอ"
                    + "\n- ตรวจรายการ: " + management_link(get_settings().app_base_url, "/supplier-mappings"))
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
                if stock_message:
                    lines.append(stock_message)
                continue
            if stock_message:
                lines.append(stock_message)
            if missing_requirement_fields(requirements):
                lines.append(
                    prefix
                    + "- ⚠️ ต้องการข้อมูลเพิ่ม (Needs clarification)" + scope + "\n- ต้องยืนยัน: "
                    + compact(result.explanation, 1200)
                )
                continue
            if leads:
                suggestions = []
                for lead in leads:
                    gaps = supplier_lead_gaps(lead)
                    suggestions.append(f"- {lead['supplier']} · {lead['sku']} · ต้องตรวจ {compact(gaps, 250)}")
                lines.append(prefix + "รุ่นใน supplier ที่รอตรวจสเปกเพิ่มเติม\n" + "\n".join(suggestions))
            if code_hints:
                lines.append(prefix + "รหัสใน supplier ที่เว้นวรรคหรือใส่ขีดต่างจากที่ขอ กรุณาตรวจรหัสก่อนสั่ง\n"
                    + "\n".join(f"- {hint['supplier']} · {hint['sku']}" for hint in code_hints))
            search = raw.get("supplier_search")
            outcomes = raw.get("supplier_specification_outcomes", {})
            if outcomes and not raw.get("catalogue_only_sku"):
                lines.append(prefix + f"- ผลตรวจสเปก supplier: ตรง {outcomes['matched_products']} รุ่น; "
                    + f"ไม่ตรง {outcomes['contradicted_products']} รุ่น; หลักฐานยังไม่ครบ {outcomes['unverified_products']} รุ่น"
                    + "\n- รุ่นที่สเปกตรงยังต้องผ่านราคา งบ จำนวน และอายุข้อมูลสต็อกก่อนเลือกข้อเสนอ")
            second = raw.get("supplier_second_pass", {})
            if second.get("status") == "PARTIAL":
                lines.append(prefix + f"- ยังมีสินค้า supplier อีก {second['remaining_products']} รุ่นที่ไม่ได้ตรวจในรอบขยาย จึงยังสรุปว่าค้นครบไม่ได้")
            from app.services.research_queue import research_state
            with self.factory() as session:
                research = research_state(session, raw.get("supplier_knowledge_research", {}))
            if research["status"] in {"PENDING", "REVIEW_REQUIRED"}:
                expired = research.get("wait_until") and self.clock.now() >= datetime.fromisoformat(research["wait_until"])
                message = (f"กำลังค้นและอ่าน datasheet ของสินค้า supplier ({research['pending_jobs']} งานคงเหลือ)"
                    if research["status"] == "PENDING" else f"พบสเปกจาก datasheet รอตรวจยืนยัน {research['review_count']} ข้อในหน้า Knowledge")
                lines.append(prefix + "- " + message + scope + ("\n- ครบเวลารอเบื้องต้นแล้ว จะแสดงทางเลือกจากเว็บเพิ่ม โดยยังเก็บสินค้า supplier ไว้ตรวจต่อ"
                    if expired else "\n- ยังไม่ได้สรุปว่าสินค้า supplier ไม่ผ่าน และยังไม่ค้นสินค้าภายนอก")
                    + "\n- ตรวจหลักฐานและสถานะ: " + management_link(get_settings().app_base_url, "/knowledge"))
                if not expired:
                    continue
            if research["status"] == "FAILED":
                lines.append(prefix + "- ค้นข้อมูล supplier ได้ไม่ครบ บางงานไม่สำเร็จ จะแสดงสินค้าภายนอกเพิ่มเติมโดยยังไม่ตัดสินค้า supplier ทิ้ง")
            fresh_search = search is None
            if search is None:
                from app.services.search_metrics import external_search_reason
                with self.factory() as session:
                    metrics = session.scalar(select(WorkflowEvent.payload_json).where(
                        WorkflowEvent.entity_type == "COMPARISON",
                        WorkflowEvent.entity_id == result.comparison_id,
                        WorkflowEvent.event_type == "SUPPLIER_SEARCH_METRICS")
                        .order_by(WorkflowEvent.id.desc()).limit(1))
                reason = external_search_reason(metrics)
                search_options = {}
                from app.services.google_supplier_search import GoogleSupplierSearch
                if isinstance(self.supplier_search, GoogleSupplierSearch):
                    from app.services.sourcing_knowledge import supplier_knowledge_pages, supplier_model_matches
                    search_options = {"knowledge_pages": (() if requirements.exact_sku or requirements.extra_constraints.get("model") else
                        supplier_knowledge_pages(self.factory, requirements, result.comparison_id)),
                        "supplier_lookup": lambda candidates: supplier_model_matches(self.factory, candidates)}
                search = (
                    self.supplier_search.search(requirements, **search_options)
                    if self.supplier_search
                    else {
                        "status": "FAILED",
                        "offers": [],
                        "error": "Supplier search is not configured",
                    }
                )
                search = {**search, "searched_at": self.clock.now().isoformat(),
                    "fallback_reason": reason, "provider_configured": self.supplier_search is not None}
                check_active()
                with self.factory.begin() as session:
                    stored = session.get(EnquiryRequirement, record.id)
                    stored.raw_extraction_json = {
                        **stored.raw_extraction_json,
                        "supplier_search": search,
                    }
                    from app.services.jobs import DurableJobQueue
                    from app.services.supplier_recovery import schedule_supplier_recovery
                    recovery = schedule_supplier_recovery(session, DurableJobQueue(self.factory, self.clock), item.id, search)
                    if recovery:
                        search = {**search, "supplier_recovery": recovery}
                        stored.raw_extraction_json = {**stored.raw_extraction_json, "supplier_search": search}
                    if self.supplier_search is not None:
                        session.add(WorkflowEvent(entity_type="ENQUIRY_ITEM", entity_id=item.id,
                            event_type="EXTERNAL_SUPPLIER_SEARCH", actor_type="SYSTEM",
                            created_at=self.clock.now(), payload_json={"reason": reason,
                                "comparison_id": result.comparison_id, "status": search["status"]}))
            search = only_in_stock(search)
            supplier_matches = search.get("supplier_model_matches", [])
            if supplier_matches:
                labels = list(dict.fromkeys(f"{row['model']} (SKU {row['sku']})" for row in supplier_matches))
                lines.append(prefix + "- ค้นชื่อรุ่นกลับใน supplier พบ: " + compact("; ".join(labels), 800)
                    + "\n- เก็บไว้ตรวจเทียบรุ่น สเปก และข้อเสนอ ยังไม่ถือว่าผ่านเงื่อนไขโดยอัตโนมัติ")
                if search.get("supplier_recovery", {}).get("reevaluation_job_id"):
                    lines.append("- ส่งกลับเข้าคิวตรวจหลักฐานและประเมินข้อเสนอ supplier ด้วยเงื่อนไขเดิมแล้ว")
            database_status = (
                "มีสินค้าใน database แต่ไม่มีข้อเสนอผ่านเงื่อนไข"
                if raw.get("database_product_count", 0)
                else "ไม่พบใน database"
            )
            if raw.get("catalogue_only_sku"):
                database_status = (f"พบ {raw['catalogue_only_sku']} ตรงรหัสและสเปกในแค็ตตาล็อก "
                                   "รอราคาและสต็อกจาก supplier")
            if stock_leads:
                database_status = "พบรุ่นตรงสเปกใน supplier รอร้านยืนยันจำนวน"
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
                    and (search.get("discovery_source") in {"google", "retailer"} or urlsplit(offer["url"]).hostname in RETAILER_HOSTS)]
                snapshots = (web_service.replace(item.id, discoveries) if fresh_search else
                    [web_service.record(item.id, offer) for offer in discoveries])
                details = []
                for offer in search["offers"]:
                    certainty = offer_certainty(offer)
                    stock_count = offer.get("stock_count")
                    stock_note = None
                    if item.quantity and isinstance(stock_count, int) and stock_count < item.quantity:
                        stock_note = f"- ติดต่อร้านเพื่อยืนยันจำนวน: ต้องการ {item.quantity} หน่วย ร้านแจ้ง {stock_count} หน่วย"
                    elif item.quantity and stock_count is None and offer.get("stock_status") == "in_stock":
                        stock_note = f"- ร้านแจ้งว่ามีสินค้า โทรยืนยันว่าครบ {item.quantity} ชิ้น"
                    details.append(
                        "\n".join([
                            f"\nแหล่งสินค้า: {compact(offer['supplier'], 80)}",
                            f"- สินค้า: {compact(offer['product'], 250)}",
                            *([f"- สรุปสินค้า: {compact(offer['summary'], 800)}"] if offer.get("summary") else []),
                            f"- ราคาตามหน้าเว็บ: {compact(offer['price_text'] or 'ไม่ระบุ', 200)}",
                            f"- สต็อกตามหน้าเว็บ: {compact(offer['stock_text'] or 'ไม่ระบุ', 200)}",
                            *([stock_note] if stock_note else []),
                            f"- {certainty}",
                            *offer_evidence_lines(offer),
                            f"- ตรวจเว็บเมื่อ: {offer.get('checked_at') or search.get('searched_at', 'ไม่ระบุ')}",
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
                        + management_link(get_settings().app_base_url, f"/enquiries/{item.enquiry_id}#web-offers"))
            elif search["status"] == "NOT_FOUND":
                lines.append(
                    prefix
                    + f"- {'🌐' if stock_leads else '❌'} {database_status}; ไม่พบข้อเสนอที่ผ่านเงื่อนไขจากเว็บ supplier ไทย (No valid offer)"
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
