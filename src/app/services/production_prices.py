from sqlalchemy import select

from app.persistence.models import (
    CatalogueProduct, ComparisonCandidate, QuotationLine,
    QuotationLineSupplierAllocation, QuotationVersion, SupplierObservation,
)


def production_prices_required(settings):
    return settings.quotation_provider == "PEAK" and settings.peak_environment == "PRODUCTION"


def validate_observation_prices(session, observation_ids, settings):
    if not production_prices_required(settings):
        return
    ids = set(observation_ids)
    if not ids:
        return
    observations = session.scalars(select(SupplierObservation).where(SupplierObservation.id.in_(ids))).all()
    if len(observations) != len(ids):
        raise ValueError("ไม่พบหลักฐานต้นทุนครบทุกแหล่ง จึงส่งใบเสนอราคา Production ไม่ได้")
    for observation in observations:
        source = observation.raw_values_json.get("pricing_source", "")
        if str(source).strip().upper() == "MOCK":
            raise ValueError("ราคาจำลอง (MOCK) ใช้กับ PEAK Production ไม่ได้ กรุณานำเข้าต้นทุนจริงก่อน")


def validate_quotation_prices(session, version_id, settings):
    if not production_prices_required(settings):
        return
    lines = session.scalars(select(QuotationLine).where(QuotationLine.quotation_version_id == version_id)).all()
    ids = set(session.scalars(select(QuotationLineSupplierAllocation.supplier_observation_id)
        .join(QuotationLine, QuotationLine.id == QuotationLineSupplierAllocation.quotation_line_id)
        .where(QuotationLine.quotation_version_id == version_id)))
    ids.update(line.supplier_observation_id for line in lines if line.supplier_observation_id is not None)
    # Older quotation versions may have only comparison evidence, without line allocations.
    version = session.get(QuotationVersion, version_id)
    if not lines and version and version.source_comparison_id:
        ids.update(session.scalars(select(ComparisonCandidate.supplier_observation_id).where(
            ComparisonCandidate.comparison_id == version.source_comparison_id,
            ComparisonCandidate.is_selected.is_(True),
            ComparisonCandidate.supplier_observation_id.is_not(None))))
    validate_observation_prices(session, ids, settings)
    for line in lines:
        if line.web_offer_id is not None or line.supplier_observation_id is not None:
            continue
        allocated = session.scalar(select(QuotationLineSupplierAllocation.id).where(
            QuotationLineSupplierAllocation.quotation_line_id == line.id).limit(1))
        if not allocated and line.catalogue_product_id:
            product = session.get(CatalogueProduct, line.catalogue_product_id)
            if product and product.pricing_source.strip().upper() == "MOCK":
                raise ValueError("ราคาจำลอง (MOCK) ใช้กับ PEAK Production ไม่ได้ กรุณานำเข้าต้นทุนจริงก่อน")
