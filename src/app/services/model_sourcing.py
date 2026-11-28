"""Evidence-backed model discovery before retailer price lookup."""
import re

from app.domain.monitor_shape import monitor_shape_requirements
from app.services.google_supplier_search import build_offer, source_text, supported
from app.services.public_web import public_url


def model_key(value):
    return re.sub(r"[\s-]+", "", value).casefold()


def listing_model_identifier(model):
    # Retail listings often append the manufacturer part number to the model name.
    match = re.search(r"\(([A-Z0-9][A-Z0-9._/-]{5,39})\)\s*$", model, re.I)
    if match and any(char.isalpha() for char in match[1]) and any(char.isdigit() for char in match[1]):
        return match[1]
    return model


def contains_identifier(identifier, text):
    pattern = r"(?<![\w.-])" + r"[\s-]*".join(re.escape(part) for part in re.split(r"[\s-]+", identifier)) + r"(?![\w.-])"
    return re.search(pattern, text, re.I) is not None


def verified_candidates(requirements, pages, candidates):
    by_id = {page["id"]: page for page in pages if page.get("status") == "captured"}
    accepted = []
    shape_keys = monitor_shape_requirements(requirements)
    for candidate in candidates:
        page = by_id.get(candidate["page_id"])
        if not page or not public_url(page.get("url", "")):
            continue
        quote = candidate["identity_evidence"]
        if not supported(quote, source_text(page)) or not all(
                contains_identifier(candidate[key], quote) for key in ("brand", "model")):
            continue
        analysis = {"is_product": True, "product": f"{candidate['brand']} {candidate['model']}",
            "checks": candidate["checks"]}
        offer = build_offer(page, page, analysis, requirements)
        checks = [row for row in offer["checks"] if row["requirement"] not in {"budget", "quantity", "stock_status"}]
        if any(row["status"] == "mismatch" or
               (row["requirement"] in shape_keys and row["status"] != "matched") for row in checks):
            continue
        if not any(row["requirement"] == "product_identity" and row["status"] == "matched" for row in checks):
            continue
        accepted.append({**candidate, "source_url": page["url"], "checks": checks,
            "status": "VERIFIED" if all(row["status"] == "matched" for row in checks) else "INCOMPLETE"})
    # Prefer evidence-complete models; keep incomplete identities as candidates, never as verified facts.
    accepted.sort(key=lambda row: (row["status"] != "VERIFIED", -sum(c["status"] == "matched" for c in row["checks"])))
    unique = {}
    for row in accepted:
        unique.setdefault(model_key(row["brand"] + row["model"]), row)
    return list(unique.values())


def merge_model_evidence(offer, candidate):
    # Retailer identity must independently match; a model name in a related-item block is insufficient.
    model_check = next((c for c in offer["checks"] if c["requirement"] == "extra_constraints.model"), None)
    brand_check = next((c for c in offer["checks"] if c["requirement"] == "brand"), None)
    if not model_check or model_check["status"] != "matched" or not brand_check or brand_check["status"] != "matched":
        return None
    # Keep source facts separate: existing quotation evidence validation requires single-page provenance.
    # They inform discovery, but must not silently make an unverified retail configuration selectable.
    offer["model_knowledge"] = candidate
    return offer
