"""Lossless workbook inventory and validation of evidence-backed AI extraction."""
import hashlib
import json
import re
from io import BytesIO
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from openpyxl import load_workbook

HEADERS = ('Brand Name', 'Product Code', 'Product Name', 'Qty Balance')
KEY = re.compile(r'^[a-z][a-z0-9_]*$')


def stable_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def read_source(path, header_mapping=None):
    path = Path(path)
    file_bytes = path.read_bytes()
    workbook = load_workbook(BytesIO(file_bytes), read_only=True, data_only=True)
    rows, sheets = [], []
    try:
        for sheet in workbook:
            values = list(sheet.iter_rows(values_only=True))
            populated = [(i, list(row)) for i, row in enumerate(values, 1) if any(v is not None for v in row)]
            if not populated:
                sheets.append({'name': sheet.title, 'row_count': 0, 'headers': []})
                continue
            header_row, headers = populated[0]
            mapping = header_mapping or dict(zip(('brand_name', 'product_code', 'product_name', 'stock_quantity'), HEADERS))
            if len(set(headers)) != len(headers) or any(header not in headers for header in mapping.values()):
                raise ValueError(f'Unsupported source headers in sheet {sheet.title}; retain workbook and review mapping')
            positions = {key: headers.index(header) for key, header in mapping.items()}
            count = 0
            for number, values in populated[1:]:
                brand, code, description, stock = [values[positions[key]] for key in ('brand_name', 'product_code', 'product_name', 'stock_quantity')]
                if not code or not description or not isinstance(stock, int) or isinstance(stock, bool) or stock < 0:
                    raise ValueError(f'Invalid source row {sheet.title}:{number}; publication refused, no rows skipped')
                raw = dict(zip(headers, values))
                rows.append(dict(source_id=f'{sheet.title}:{number}', source_sheet=sheet.title, source_row=number,
                    brand_name=str(brand or ''), product_code=str(code), product_name=str(description),
                    stock_quantity=stock, raw_values=raw, row_hash=stable_hash(raw)))
                count += 1
            sheets.append({'name': sheet.title, 'row_count': count, 'header_row': header_row, 'headers': headers})
    finally:
        workbook.close()
    if not rows:
        raise ValueError('Workbook has no product rows')
    return {'filename': path.name, 'file_sha256': hashlib.sha256(file_bytes).hexdigest(),
            'sheets': sheets, 'rows': rows, 'manifest_hash': stable_hash([(r['source_id'], r['row_hash']) for r in rows])}


def _text(value):
    return ' '.join(str(value).split()).casefold()


def _numeric_supported(value, evidence, unit=None, key=None):
    number = Decimal(str(value))
    observed = [Decimal(n.replace(',', '')) for n in re.findall(r'(?<![\d.])\d+(?:,\d{3})*(?:\.\d+)?(?![\d.])', evidence)]
    if number in observed:
        return True
    if key == 'ethernet_speed_gbps' and str(unit).casefold() == 'gbps' and number == 1 and re.search(r'\bgigabit\s+ethernet\b', evidence, re.I):
        return True
    if key == 'ethernet_speed_mbps' and str(unit).casefold() == 'mbps' and number == 1000 and re.fullmatch(r'(?:gigabit|gigabit\s+ethernet)', evidence.strip(), re.I):
        return True
    if str(unit).casefold() in {'pages','rpm'} and any(number == Decimal(match[1])*1000 for match in
            re.finditer(r'(\d+(?:\.\d+)?)\s*k(?=\b|\))', evidence,re.I)):
        return True
    if key == 'installed_ram_gb' and '+' in evidence and not re.search(r'SSD|HDD', evidence, re.I):
        capacities = [Decimal(match[1]) for match in re.finditer(r'(\d+(?:\.\d+)?)\s*GB\b', evidence, re.I)]
        if len(capacities) > 1 and number == sum(capacities):
            return True
    if str(unit).casefold() == 'gb' and any(number == Decimal(match[1]) * 1024 for match in
            re.finditer(r'(\d+(?:\.\d+)?)\s*TB(?=\b|SSD|HDD)', evidence, re.I)):
        return True
    if str(unit).casefold() == 'gb' and any(number == Decimal(match[1]) / 1024 for match in
            re.finditer(r'(\d+(?:\.\d+)?)\s*MB\b', evidence, re.I)):
        return True
    scales = {'va': ('kva',1000), 'w': ('kw',1000), 'hz': ('khz',1000),
        'mhz': ('ghz',1000), 'g': ('kg',1000), 'mm': ('cm',10)}
    conversion = scales.get(str(unit).casefold())
    if conversion and any(number == Decimal(match[1])*conversion[1] for match in
            re.finditer(r'(\d+(?:\.\d+)?)\s*'+conversion[0]+r'\b', evidence, re.I)):
        return True
    for match in re.finditer(r'(\d+)\s*[x*]\s*(\d+)\s*(?:GB|G)(?=\b|DDR|LPDDR)', evidence, re.I):
        if number == Decimal(match[1]) * Decimal(match[2]):
            return True
    for match in re.finditer(r'(\d+(?:\.\d+)?)\s*(?:GB|G)\s*[x*]\s*(\d+)(?!\d)', evidence, re.I):
        if number == Decimal(match[1]) * Decimal(match[2]):
            return True
    return False


def source_anomalies(attributes, description=''):
    category = attributes.get('category')
    capacity = attributes.get('ssd_gb')
    limits = {'Notebook':32768, 'Desktop':131072}
    stated = [Decimal(match[1])*1024 for match in re.finditer(r'(\d+(?:\.\d+)?)\s*TB(?=\b|SSD|HDD)',description,re.I)]
    if category in limits and ((isinstance(capacity,(int,float)) and capacity > limits[category])
            or any(value > limits[category] for value in stated)):
        return ['SSD capacity in source exceeds the automatic verification limit; verify the supplier specification']
    return []


def validate_analysis(source_rows, response):
    expected = {row['source_id']: row for row in source_rows}
    output = response.get('rows', [])
    identities = [row.get('source_id') for row in output]
    if len(identities) != len(set(identities)) or set(identities) != set(expected):
        raise ValueError('Analysis row coverage does not match the source manifest')
    parsed = []
    for extracted in output:
        source = expected[extracted['source_id']]
        if extracted.get('row_hash') != source['row_hash']:
            raise ValueError('Analysis source hash changed')
        text = _text(' '.join(str(source.get(key, '')) for key in ('brand_name', 'product_code', 'product_name'))
            + ' ' + ' '.join(f'{key} {value}' for key, value in source.get('raw_values', {}).items()))
        attributes, evidence_map, definitions = {}, {}, {}
        for attribute in extracted.get('attributes', []):
            key, kind = attribute.get('key', ''), attribute.get('value_type')
            evidence = attribute.get('evidence', '')
            if not KEY.fullmatch(key) or key in attributes:
                raise ValueError('Attribute keys must be unique English snake_case identifiers')
            if not isinstance(evidence, str) or not evidence.strip() or _text(evidence) not in text:
                raise ValueError(f'Attribute evidence is absent from the source: {key}')
            value = json.loads(attribute['value_json'])
            valid = ((kind == 'number' and isinstance(value, (int, float)) and not isinstance(value, bool))
                or (kind == 'text' and isinstance(value, str) and bool(value.strip()))
                or (kind == 'boolean' and isinstance(value, bool))
                or (kind == 'json' and isinstance(value, (list, dict))))
            if not valid:
                raise ValueError(f'Invalid typed attribute: {key}')
            if key in {'manufacturer_part_number', 'model'}:
                normalize = lambda item: re.sub(r'\s+', '', str(item)).casefold()
                if kind != 'text' or normalize(value) not in normalize(evidence):
                    raise ValueError(f'Identity attribute is not supported by its source evidence: {key}')
            if kind == 'number' and (not Decimal(str(value)).is_finite() or not _numeric_supported(value, evidence, attribute.get('unit'), key)):
                raise ValueError(f'Numeric attribute is not supported by its source evidence: {key}')
            if key in {'category', 'brand'} and not re.fullmatch(r'[A-Za-z0-9 /+_.-]+', str(value)):
                raise ValueError(f'Canonical identity must be English: {key}')
            attributes[key], evidence_map[key] = value, evidence
            definitions[key] = {'value_type': kind, 'unit': attribute.get('unit')}
        parsed.append({**source, 'attributes': attributes, 'attribute_evidence': evidence_map,
                       'attribute_definitions': definitions})
    return sorted(parsed, key=lambda row: list(expected).index(row['source_id']))


MOCK_BASE_COST = {'Notebook': 25000, 'Desktop': 18000, 'Server': 65000, 'Monitor': 5000,
    'Printer': 7500, 'Scanner': 6000, 'Projector': 18000, 'UPS': 7000, 'Network device': 3500,
    'TV': 15000, 'Software': 3000, 'Toner': 2000, 'Ink': 600, 'Memory': 1500,
    'Storage': 2000, 'Tablet': 12000, 'Pen display': 20000, 'Pen tablet': 5000, 'Accessory': 500}


def mock_prices(category, product_code):
    base = MOCK_BASE_COST.get(category, 1000)
    increment = int(hashlib.sha256(product_code.encode()).hexdigest()[:4], 16) % 10 * 100
    purchase = Decimal(base + increment).quantize(Decimal('.01'))
    sale = (purchase * Decimal('1.10')).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    return {'purchase_price': purchase, 'selling_price': sale, 'profit_amount': sale - purchase,
            'profit_percent': (sale - purchase) / purchase * 100, 'pricing_source': 'MOCK',
            'pricing_policy': {'name': 'vst-demo-category-cost', 'version': 1, 'markup_percent': 10}}
