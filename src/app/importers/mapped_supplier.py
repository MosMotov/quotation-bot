"""Read supplier tables without inventing prices, stock or column meanings."""
import csv
import re
from io import StringIO
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from itertools import islice
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook

from app.clock import BANGKOK
from app.domain.schemas import SupplierObservationInput
from app.importers.normalization import json_safe, normalize_sku, observation_hash, parse_supplier_a_timestamp

FIELDS = ("sku", "cost", "stock", "description", "currency", "timestamp", "location")
LABELS = ("รหัสสินค้า", "ต้นทุนต่อหน่วย", "จำนวนสต็อก", "ชื่อสินค้า", "สกุลเงิน", "วันที่ข้อมูล", "คลังสินค้า")
ALIASES = (
    ("sku", "product code", "item code", "part number", "p/n", "รหัสสินค้า", "รหัส", "รหัสสินค้าผู้ขาย"),
    ("cost", "cost thb", "dealer price", "unit cost", "price", "ราคา", "ราคาทุน", "ราคาส่ง", "ราคาต่อหน่วย"),
    ("stock", "qty", "quantity", "available qty", "qty ready", "qty balance", "จำนวน", "คงเหลือ", "จำนวนคงเหลือ", "สต็อก"),
    ("description", "product name", "model description", "ชื่อสินค้า", "รายละเอียด", "รายการสินค้า"),
    ("currency", "money", "สกุลเงิน"),
    ("updated at", "checked on", "date", "วันที่", "วันที่ข้อมูล", "อัปเดตเมื่อ"),
    ("warehouse", "ship from", "location", "คลังสินค้า", "สถานที่"),
)
MAX_ROWS = 100000


def header_key(value):
    return re.sub(r"[\W_]+", "", str(value or "").casefold())


HEADER_KEYS = {field: frozenset(map(header_key, aliases)) for field, aliases in zip(FIELDS, ALIASES)}


def suggest_mapping(headers):
    result = {}
    keys = [header_key(header) for header in headers]
    for field, aliases in HEADER_KEYS.items():
        matches = [i for i, key in enumerate(keys) if key in aliases]
        result[field] = matches[0] if len(matches) == 1 else None
    return result


def sheets(path):
    path = Path(path)
    if path.suffix.lower() == ".csv":
        content = path.read_bytes()
        for encoding in ("utf-8-sig", "cp874"):
            try:
                text = content.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ValueError("อ่าน encoding ของ CSV ไม่ได้ กรุณาบันทึกเป็น UTF-8")
        if "\x00" in text:
            raise ValueError("CSV มีข้อมูลไบนารี กรุณาส่งไฟล์ CSV ที่ถูกต้อง")
        try:
            dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        yield "CSV", csv.reader(StringIO(text, newline=""), dialect)
        return
    try:
        with ZipFile(path) as archive:
            if sum(item.file_size for item in archive.infolist()) > 128 * 1024 * 1024:
                raise ValueError("ไฟล์ Excel ใหญ่เกินขนาดที่อ่านได้ กรุณาแบ่งไฟล์")
        workbook = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    except (BadZipFile, KeyError, OSError) as exc:
        raise ValueError("ไฟล์ Excel ไม่ถูกต้อง กรุณาส่ง .xlsx ที่เปิดอ่านได้") from exc
    try:
        for sheet in workbook:
            yield sheet.title, sheet.iter_rows(values_only=True)
    finally:
        workbook.close()


def inspect_tables(path):
    groups = []
    for name, rows in sheets(path):
        candidates = []
        for number, cells in enumerate(islice(rows, 30), 1):
            headers = [str(v).strip() if v is not None else "" for v in cells]
            while headers and not headers[-1]:
                headers.pop()
            if len(headers) > 200:
                raise ValueError("รองรับไม่เกิน 200 คอลัมน์ต่อชีต")
            if sum(bool(h) for h in headers) < 2:
                continue
            mapping = suggest_mapping(headers)
            score = sum(mapping[field] is not None for field in FIELDS[:3]) * 100
            score += sum(isinstance(v, str) and bool(v.strip()) for v in cells)
            candidates.append((score, -number, headers, mapping))
        if not candidates:
            continue
        score, negative_row, headers, mapping = max(candidates, key=lambda item: item[:2])
        nonempty = [h for h in headers if h]
        if len(nonempty) != len(set(nonempty)):
            raise ValueError(f"ชีต {name} มีชื่อคอลัมน์ซ้ำ กรุณาแก้ชื่อคอลัมน์ก่อนส่ง")
        group = next((g for g in groups if g["headers"] == headers), None)
        if group is None:
            group = {"headers": headers, "mapping": mapping, "sheets": []}
            groups.append(group)
        group["sheets"].append({"name": name, "header_row": -negative_row})
    if not groups:
        raise ValueError("ไม่พบตารางในไฟล์ กรุณาใส่ชื่อคอลัมน์เหนือข้อมูล")
    return sorted(groups, key=lambda g: sum(v is not None for v in g["mapping"].values()), reverse=True)


class MappedSupplierImporter:
    importer_key = "TELEGRAM_MAPPED"

    def __init__(self, supplier_code, table, mapping, received_at):
        self.supplier_code, self.table, self.received_at = supplier_code, table, received_at
        self.mapping = dict(mapping)
        self.fixed_cost = None
        if isinstance(mapping.get('cost'), dict):
            if set(mapping['cost']) != {'fixed_thb'}:
                raise ValueError('รูปแบบต้นทุนคงที่ไม่ถูกต้อง')
            try:
                raw = mapping['cost']['fixed_thb']
                value = Decimal(str(raw))
                if isinstance(raw, bool) or not value.is_finite() or not 0 < value <= Decimal('9999999999999999.99'):
                    raise ValueError()
                self.fixed_cost = value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                if self.fixed_cost <= 0:
                    raise ValueError()
            except (InvalidOperation, ValueError):
                raise ValueError('ต้นทุนคงที่ต้องเป็นจำนวนเงิน THB ที่มากกว่าศูนย์') from None
            self.mapping['cost'] = None
        mapping = self.mapping
        selected = [v for v in mapping.values() if v is not None]
        required = ('sku', 'stock') if self.fixed_cost is not None else FIELDS[:3]
        if any(mapping.get(field) is None for field in required):
            raise ValueError("กรุณาเลือกคอลัมน์รหัสสินค้า ต้นทุน และจำนวนสต็อกให้ครบ")
        if len(selected) != len(set(selected)) or any(not isinstance(v, int) or not 0 <= v < len(table["headers"]) for v in selected):
            raise ValueError("การเลือกคอลัมน์ไม่ถูกต้องหรือใช้คอลัมน์เดียวซ้ำกัน")

    def parse(self, path):
        wanted = {s["name"]: s["header_row"] for s in self.table["sheets"]}
        count = 0
        for name, rows in sheets(path):
            if name not in wanted:
                continue
            for number, cells in enumerate(rows, 1):
                if number <= wanted[name]:
                    continue
                count += 1
                if count > MAX_ROWS:
                    raise ValueError("รองรับไม่เกิน 100,000 แถวต่อไฟล์ กรุณาแบ่งไฟล์")
                if not any(v is not None and str(v).strip() for v in cells):
                    continue
                values = {field: cells[index] if index is not None and index < len(cells) else None
                          for field, index in self.mapping.items()}
                if self.fixed_cost is not None:
                    values['cost'] = self.fixed_cost
                yield {"values": values, "source_sheet": name, "source_row": number,
                       "raw_values": json_safe(dict(zip(self.table["headers"], cells)))}

    def normalize(self, row):
        values, errors = row["values"], []
        def number(field, integer=False):
            raw = values.get(field)
            try:
                if raw is None or isinstance(raw, bool):
                    raise ValueError()
                text = re.sub(r"^(?:THB|฿)\s*|\s*(?:THB|บาท)$", "", str(raw).strip(), flags=re.I).replace(",", "")
                value = Decimal(text)
                if not value.is_finite() or value < 0 or (not integer and value <= 0):
                    raise ValueError()
                if integer and (value != value.to_integral_value() or value > 2147483647):
                    raise ValueError()
                if not integer and value > Decimal("9999999999999999.99"):
                    raise ValueError()
                rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if not integer and rounded <= 0:
                    raise ValueError()
                return int(value) if integer else rounded
            except (InvalidOperation, ValueError):
                errors.append("INVALID_" + field.upper())
                return None
        try:
            sku = normalize_sku(values.get("sku"))
        except ValueError:
            sku = ""
            errors.append("MISSING_SKU")
        price, stock = number("cost"), number("stock", True)
        currency = str(values.get("currency") or "THB").strip().upper()
        if currency not in {"THB", "บาท", "฿"}:
            errors.append("NON_THB_CURRENCY")
        timestamp, raw_timestamp = self.received_at, values.get("timestamp")
        if self.mapping.get("timestamp") is not None:
            try:
                timestamp = parse_supplier_a_timestamp(raw_timestamp)
            except ValueError:
                for pattern in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y", "%d-%m-%Y"):
                    try:
                        timestamp = datetime.strptime(str(raw_timestamp).strip(), pattern).replace(tzinfo=BANGKOK)
                        break
                    except ValueError:
                        continue
                else:
                    timestamp = None
                    errors.append("INVALID_TIMESTAMP")
        meaning = {"sku": sku, "cost": price, "stock": stock, "currency": currency,
                   "timestamp": timestamp, "location": values.get("location")}
        return SupplierObservationInput(sku_raw=str(values.get("sku") or ""), sku_normalized=sku,
            description_raw=str(values["description"]) if values.get("description") is not None else None,
            unit_cost_raw=(f'{self.fixed_cost} (operator-defined fixed THB)' if self.fixed_cost is not None
                else str(values.get("cost") or "")), unit_cost_thb=price,
            stock_raw=str(values.get("stock") if values.get("stock") is not None else ""), stock_qty=stock,
            currency_raw=str(values.get("currency") or "THB (operator confirmed)"),
            currency_normalized="THB" if currency in {"THB", "บาท", "฿"} else currency,
            source_timestamp_raw=str(raw_timestamp) if raw_timestamp is not None else "Received at upload; supplier date not supplied",
            source_timestamp=timestamp, location_raw=str(values["location"]) if values.get("location") is not None else None,
            source_sheet=row["source_sheet"], source_row=row["source_row"], raw_values=row["raw_values"],
            is_valid=not errors, validation_codes=errors, observation_hash=observation_hash(meaning))
