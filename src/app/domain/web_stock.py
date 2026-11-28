import re


UNAVAILABLE_STOCK = re.compile(
    r"สินค้าหมด(?:ชั่วคราว)?|หมดสต็อก|หมดสินค้า|ไม่มีสินค้า|ไม่พร้อมส่ง|"
    r"รอเติม\s*(?:สต็อก|สินค้า)|รอ(?:สินค้า|เติมสินค้า|สต็อก)|สินค้ากำลังเข้า|เมื่อมีสินค้า|"
    r"พรีออเดอร์|สั่งจอง|out[\s-]*of[\s-]*stock|sold[\s-]*out|"
    r"back[\s-]*order|pre[\s-]*order|coming\s+soon|awaiting\s+(?:stock|restock)|not\s+available|unavailable", re.I)

AVAILABLE_STOCK = re.compile(r"พร้อมส่ง|มีสินค้า|มีของ|คงเหลือ|in[\s-]*stock|available|remaining\s+(?:inventory|stock)", re.I)


def has_confirmed_stock(offer):
    if offer.get("stock_status") != "in_stock":
        return False
    evidence = offer.get("stock_text", "").strip()
    if not evidence or UNAVAILABLE_STOCK.search(evidence):
        return False
    count = offer.get("stock_count")
    if count is None:
        return bool(AVAILABLE_STOCK.search(evidence))
    return isinstance(count, int) and not isinstance(count, bool) and count > 0


def only_in_stock(result):
    if result.get("discovery_source") in {"google", "retailer"}:
        return result
    offers = [offer for offer in result.get("offers", []) if has_confirmed_stock(offer)]
    status = "NOT_FOUND" if result.get("status") == "FOUND" and not offers else result.get("status")
    return {**result, "status": status, "offers": offers}
