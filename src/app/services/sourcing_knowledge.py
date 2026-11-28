"""Read-only supplier knowledge context and discovered-model rechecks."""
import re

from sqlalchemy import or_, select

from app.persistence.models import KnowledgeProduct, SupplierImport, SupplierObservation, SupplierProduct
from app.domain.enums import ImportStatus


def supplier_knowledge_pages(factory, requirements, comparison_id):
    if not comparison_id:
        return []
    with factory() as session:
        from app.services.knowledge_retrieval import ranked_supplier_sections
        return ranked_supplier_sections(session, requirements, comparison_id)


def supplier_model_matches(factory, candidates):
    matches = []
    with factory() as session:
        for candidate in candidates:
            # Search descriptions as well as SKUs so unresolved supplier mappings are not silently lost.
            model = candidate["model"]
            pattern = r"(^|[^[:alnum:]_.-])" + r"[[:space:]-]*".join(
                re.escape(part) for part in re.split(r"[\s-]+", model)) + r"($|[^[:alnum:]_.-])"
            rows = session.execute(select(SupplierProduct, SupplierObservation).join(SupplierObservation,
                SupplierObservation.id == SupplierProduct.latest_observation_id).join(SupplierImport,
                SupplierImport.id == SupplierObservation.supplier_import_id).outerjoin(KnowledgeProduct,
                KnowledgeProduct.id == SupplierProduct.product_id).where(
                    SupplierImport.is_current.is_(True), SupplierImport.status == ImportStatus.COMPLETED,
                    or_(SupplierProduct.sku_normalized.op("~*")(pattern),
                        SupplierProduct.description.op("~*")(pattern), KnowledgeProduct.model.op("~*")(pattern),
                        KnowledgeProduct.manufacturer_part_number.op("~*")(pattern))).order_by(SupplierProduct.id).limit(51)).all()
            for product, observation in rows[:50]:
                matches.append({"brand": candidate["brand"], "model": model,
                    "supplier_product_id": product.id, "supplier_id": product.supplier_id,
                    "sku": product.sku_normalized, "mapping_status": product.mapping_status,
                    "description": product.description, "status": "REQUIRES_EVALUATION",
                    "unit_cost_thb": str(observation.unit_cost_thb) if observation.unit_cost_thb is not None else None,
                    "stock_qty": observation.stock_qty, "coverage_limited": len(rows) > 50})
    return matches
