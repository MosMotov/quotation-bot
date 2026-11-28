"""Compare explicitly stated specifications; missing facts never become matches."""
import re
import unicodedata
from decimal import Decimal
from app.domain.spec_logic import specification_branches

SPEC_KEYS = {"connection", "interface", "form_factor"}
NUMERIC_ATTRIBUTES = {"dpi_min": "dpi", "read_speed_mb_s_min": "read_speed_mb_s",
                      "write_speed_mb_s_min": "write_speed_mb_s"}
KEY_ALIASES = {"connectivity": "connection", "connection_type": "connection",
               "wireless_connection": "connection", "storage_interface": "interface",
               "formfactor": "form_factor"}
NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
BYTE_UNITS = {"MB/s": Decimal(1), "MBps": Decimal(1), "GB/s": Decimal(1000),
              "GBps": Decimal(1000), "MiB/s": Decimal("1.048576"),
              "GiB/s": Decimal("1073.741824")}


def spec_text(value):
    text = unicodedata.normalize("NFKC", str(value).replace("®", "").replace("™", "")).casefold()
    text = re.sub(r"[‐‑–—−]", "-", text)
    text = re.sub(r"\bbt\b|บลูทูธ", "bluetooth", text)
    text = re.sub(r"\bpci\s*express\b|\bpci-e\b", "pcie", text)
    text = text.replace("ไร้สาย", "wireless").replace("แบบมีสาย", "wired")
    text = text.replace("ตัวรับสัญญาณ", " receiver ").replace("ตัวรับ", " receiver ")
    text = re.sub(r"\bserial\s+ata\b", "sata", text)
    text = re.sub(r"\bsata\s+(6|3|1\.5)g\b", r"sata \1 gb/s", text)
    return text


def spec_key(name):
    key = re.sub(r"[^\w]+", "_", spec_text(name)).strip("_")
    return KEY_ALIASES.get(key, key)


def _negated(text, match):
    before = text[max(0, match.start() - 45):match.start()]
    after = text[match.end():match.end() + 30]
    coordinated = r"(?:bluetooth(?:\s+\d+(?:\.\d+)?)?|2[.,]4\s*g(?:hz)?|wireless|usb\s+receiver)"
    return bool(re.search(r"(?:\bno|\bwithout|\bnot|ไม่รองรับ|ไม่มี)\s*(?:support(?:s)?\s+|included\s+|usb(?:[ -]?[ac])?\s+|nano\s+|wireless\s+){0,3}$", before)
                or re.search(rf"\b(?:no|without|not)\s+(?:{coordinated}\s*(?:,|or|and|/)\s*)+$", before)
                or re.match(r"\s*[:=-]?\s*(?:is\s+)?(?:not supported|unsupported|ไม่รองรับ)\b", after)
                or re.match(r"\s*(?:support\s*)?[:=-]\s*no\b", after))


def _traits(key, text):
    facts, denied, spans = {}, set(), []
    def record(name, value, match):
        spans.append(match.span())
        if _negated(text, match):
            denied.add((name, value))
        else:
            facts.setdefault(name, set()).add(value)

    patterns = {
        "connection": {
            "bluetooth": r"\bbluetooth\b(?:\s*(?:v(?:ersion)?\s*)?(\d+(?:\.\d+)?))?",
            "rf_2.4": r"(?<![\d.])2[.,]4\s*g(?:hz)?\b",
            "wireless": r"\bwireless\b",
            "wired": r"\bwired\b",
            "receiver": r"\b(?:receiver|dongle)\b",
            "usb_receiver": r"\busb(?:[ -]?[ac])?\s*(?:(?:nano|wireless)\s+)?(?:receiver|dongle)\b|\breceiver\s+usb(?:[ -]?[ac])?\b",
        },
        "interface": {
            "hdmi": r"\bhdmi\b(?:\s*(\d+(?:\.\d+)?))?",
            "displayport": r"\b(?:display\s*port|dp)\b(?:\s*(\d+(?:\.\d+)?))?",
            "vga": r"\b(?:vga|d-?sub)\b",
            "ethernet": r"\b(?:ethernet|rj[ -]?45)\b",
            "pcie": r"\bpcie(?=\s|\d|$)(?:\s*(?:gen(?:eration)?\s*)?(\d+(?:\.\d+)?))?(?:\s*x\s*(\d+))?",
            "nvme": r"\bnvme\b(?:\s*(\d+\.\d+))?",
            "sata": r"\bsata\b(?:\s*(iii|ii|i|[123])\b|\s*(6|3|1\.5)\s*gb/s\b)?",
        },
        "form_factor": {
            "m2": r"\bm\s*\.?\s*2\b(?:[\s-]*(2230|2242|2260|2280|22110)\b)?",
            "inch": r"(?<![\d.])(2\.5|3\.5)\s*(?:inch(?:es)?\b|[\"″]|นิ้ว)",
            "rack_mount": r"\brack[ -]?(?:mount(?:ed|able)?|server)\b",
            "tower": r"\btower\b",
        },
    }
    if key in {"connection", "interface"}:
        patterns[key]["usb"] = r"\busb(?:\s*([1-4](?:\.\d+)?))?(?:[ -]?(?:type[ -]?)?([abc]))?\b"
    for name, pattern in patterns.get(key, {}).items():
        for match in re.finditer(pattern, text):
            if name == "rf_2.4":
                before, after = text[max(0, match.start() - 60):match.start()], text[match.end():match.end() + 30]
                if re.search(r"\b(?:cpu|processor|intel|ryzen)\s*(?:speed\s*:?\s*)?$", before):
                    continue
                band = re.search(r"(?:frequency|band)\s*:?\s*$|bluetooth\s*$|operating\s+(?:at|in(?:\s+the)?)\s*$", before) or re.match(r"\s*(?:radio\s+)?band\b", after)
                if facts.get("bluetooth") and band and not re.search(r"\brf\b|dedicated", before[-25:]):
                    continue
            record(name, match[1] if name == "inch" else True, match)
            if name in {"bluetooth", "pcie", "nvme", "sata", "m2", "usb", "hdmi", "displayport"} and match[1]:
                version = match[1]
                if name == "sata":
                    version = {"i": "1", "ii": "2", "iii": "3"}.get(version, version)
                elif name != "m2":
                    version = str(Decimal(version).normalize())
                record(name + "_version", version, match)
            if name == "sata" and match[2]:
                record("sata_version", {"6": "3", "3": "2", "1.5": "1"}[match[2]], match)
            if name == "pcie" and match[2]:
                record("pcie_lanes", match[2], match)
            if name == "usb" and match[2]:
                record("usb_connector", match[2], match)
            if name == "usb_receiver":
                connector = re.search(r"\busb[ -]?([ac])\b", match[0])
                if connector:
                    record("usb_connector", connector[1], match)
    if key == "connection":
        # Bluetooth and a dedicated RF mode are wireless, but neither proves a receiver is supplied.
        if facts.get("bluetooth") or facts.get("rf_2.4"):
            facts.setdefault("wireless", set()).add(True)
        for mode, excluded in (("bluetooth", ("rf_2.4", "wired", "usb_receiver")),
                               ("wired", ("bluetooth", "rf_2.4", "wireless", "usb_receiver", "receiver"))):
            if re.search(rf"\b{mode}(?:\s+\d+(?:\.\d+)?)?\s+only\b|\bonly\s+{mode}\b", text):
                denied.update((name, True) for name in excluded)
        if facts.get("wired") and not facts.get("wireless"):
            denied.update((name, True) for name in ("bluetooth", "rf_2.4", "wireless", "receiver", "usb_receiver"))
        inclusion = re.search(r"(?:usb(?:[ -]?[ac])?\s+)?(?:receiver|dongle)\s+(?:is\s+)?(?:not included|sold separately|optional)|(?:ไม่แถม|ไม่มี)\s*(?:receiver|usb)", text)
        if inclusion:
            denied.add(("receiver_included", True))
        for inclusion in re.finditer(r"(?:receiver|dongle)\s+(?:is\s+)?included|(?:included|includes)\s+(?:a\s+)?usb(?:[ -]?[ac])?\s+(?:nano\s+)?(?:receiver|dongle)|in the box\s*:?\s*usb\s+receiver", text):
            record("receiver_included", True, inclusion)
    return facts, denied, spans


def _requested(key, value):
    text = spec_text(value)
    branches = specification_branches(text, slash_or=key == "connection")
    if branches is None:
        return None
    requirements = []
    for branch in branches:
        facts, denied, spans = _traits(key, branch)
        if key == "connection" and facts.get("receiver") and re.search(r"\bwith\b|พร้อม", branch):
            facts.setdefault("receiver_included", set()).add(True)
        remaining = list(branch)
        for start, end in spans:
            remaining[start:end] = " " * (end - start)
        rest = re.sub(r"\b(?:and|with|via|using|a|an|connection|connectivity|type|mode|only|included)\b|และ|พร้อม", " ", "".join(remaining))
        if re.search(r"[\w]", rest) or not facts or any(len(values) != 1 for values in facts.values()):
            return None
        requirements.append((facts, denied))
    return requirements


def supports_spec_constraint(name, value):
    key = spec_key(name)
    if key in NUMERIC_ATTRIBUTES:
        return _numeric(value, "DPI" if key == "dpi_min" else "MB/s") is not None
    return key not in SPEC_KEYS or _requested(key, value) is not None


def _compare(required, excluded, actual, denied):
    missing = False
    for key, values in required.items():
        expected = next(iter(values))
        observed = actual.get(key, set())
        positive, negative = expected in observed, (key, expected) in denied
        if positive and negative:
            missing = True
        elif negative or (observed and not positive):
            return "mismatch"
        elif not positive:
            missing = True
    for key, value in excluded:
        if value in actual.get(key, set()):
            return "mismatch"
        if (key, value) not in denied:
            missing = True
    return "unverified" if missing else "matched"


def _numeric(value, default_unit, *, unit=None):
    match = re.fullmatch(rf"\s*({NUMBER})\s*([A-Za-z/]+)?\s*", str(value))
    if not match:
        return None
    number = Decimal(match[1].replace(",", ""))
    embedded = match[2]
    def factor(label):
        if not isinstance(label, str):
            return None
        if default_unit == "DPI":
            return Decimal(1) if label.strip().upper() == "DPI" else None
        return BYTE_UNITS.get(label.strip())
    multiplier = factor(embedded or (default_unit if unit is None else unit))
    if number <= 0 or multiplier is None:
        return None
    if unit is not None and factor(unit) != multiplier:
        return None
    return number * multiplier


def numeric_constraint_status(name, actual, requested, *, unit=None):
    default_unit = "DPI" if spec_key(name) == "dpi_min" else "MB/s"
    observed, minimum = _numeric(actual, default_unit, unit=unit), _numeric(requested, default_unit)
    if observed is None or minimum is None:
        return 'unknown'
    return 'pass' if observed >= minimum else 'fail'


def numeric_attribute_matches(name, actual, requested, *, unit=None):
    return numeric_constraint_status(name, actual, requested, unit=unit) == 'pass'


def constraint_evidence(name, value, text):
    key = spec_key(name)
    if key in SPEC_KEYS:
        requested = _requested(key, value)
        if requested is None:
            return "unverified", f"Unsupported or ambiguous specification: {value}"
        facts, denied, _ = _traits(key, spec_text(text))
        statuses = [_compare(required, excluded, facts, denied) for required, excluded in requested]
        status = "matched" if "matched" in statuses else "unverified" if "unverified" in statuses else "mismatch"
        return status, f"Requested {value}; explicit evidence: {' '.join(str(text).split())[:280]}"
    if key in NUMERIC_ATTRIBUTES:
        default_unit = "DPI" if key == "dpi_min" else "MB/s"
        minimum = _numeric(value, default_unit)
        if minimum is None:
            return "unverified", f"Unsupported numeric constraint: {value}"
        raw = unicodedata.normalize("NFKC", str(text))
        if key == "dpi_min":
            pattern = rf"(?<![\d.,])({NUMBER})\s*(DPI)\b|\b(DPI)\s*:?\s*({NUMBER})(?![\d.,])"
        else:
            pair = re.search(rf"(?:read|อ่าน)\s*(?:/|and|และ)\s*(?:write|เขียน)[^\d;\n]{{0,25}}"
                             rf"({NUMBER})\s*([A-Za-z]+(?:/[sS])?)?\s*(?:/|,|and|และ)\s*"
                             rf"({NUMBER})\s*([A-Za-z]+(?:/[sS])?)\b", raw, re.I)
            if pair and not _negated(raw.casefold(), pair):
                amount, unit = (pair[1], pair[2] or pair[4]) if key.startswith("read") else (pair[3], pair[4])
                observed = _numeric(amount + " " + unit, default_unit)
                if observed is not None:
                    return ("matched" if observed >= minimum else "mismatch"), pair[0]
                raw = raw[:pair.start()] + " " + raw[pair.end():]
            label = r"(?:read|อ่าน)" if key.startswith("read") else r"(?:write|เขียน)"
            pattern = rf"{label}(?:(?!\b(?:read|write)\b|อ่าน|เขียน)[^\d;\n]){{0,35}}({NUMBER})\s*([A-Za-z]+(?:/[sS])?)\b"
        for match in re.finditer(pattern, raw, re.I):
            if _negated(raw.casefold(), match):
                continue
            amount, unit = (match[4], match[3]) if key == "dpi_min" and match[3] else (match[1], match[2])
            observed = _numeric(amount + " " + ("DPI" if unit.upper() == "DPI" else unit), default_unit)
            if observed is not None:
                return ("matched" if observed >= minimum else "mismatch"), match[0]
    return "unverified", f"Not verified from product page: {value}"
