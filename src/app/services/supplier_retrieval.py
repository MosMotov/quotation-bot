"""Union identifier and evidence retrieval; selection still enforces every original constraint."""
from sqlalchemy import or_, select

from app.persistence.models import (CatalogueKnowledgeLink, CatalogueProduct, ProductAttributeAssertion,
    ProductDocumentSection, ProductDocumentVersion, ProductIdentifier, SupplierProduct)
from app.services.supplier_recovery import requested_knowledge_keys


def expand_supplier_retrieval(session, version_id, requirements, products, *, limit=5000):
    audit = {"status": "NOT_NEEDED", "added_ids": [], "channels": []}
    if requirements.request_type.value == "EXACT_SKU":
        audit["status"] = "EXACT_IDENTIFIER_PRESERVED"
        return products, audit
    conditions = []
    keys = requested_knowledge_keys(requirements)
    if keys:
        evidence_ids = select(CatalogueKnowledgeLink.catalogue_product_id).join(ProductAttributeAssertion,
            ProductAttributeAssertion.product_id == CatalogueKnowledgeLink.product_id).join(ProductDocumentSection,
            ProductDocumentSection.id == ProductAttributeAssertion.section_id).join(ProductDocumentVersion,
            ProductDocumentVersion.id == ProductDocumentSection.document_version_id).where(
                ProductDocumentVersion.is_current.is_(True), ProductAttributeAssertion.status.in_(["VERIFIED", "PROPOSED", "CONFLICT"]),
                ProductAttributeAssertion.attribute_key.in_(keys))
        conditions.append(CatalogueProduct.id.in_(evidence_ids))
        audit["channels"].append("document_attributes")
    model = requirements.extra_constraints.get("model")
    if isinstance(model, str) and model.strip():
        identifier = model.strip().upper()
        conditions.extend([CatalogueProduct.product_name.icontains(model, autoescape=True),
            CatalogueProduct.model.icontains(model, autoescape=True),
            CatalogueProduct.id.in_(select(ProductIdentifier.catalogue_product_id).where(
                ProductIdentifier.identifier_normalized == identifier)),
            CatalogueProduct.id.in_(select(CatalogueKnowledgeLink.catalogue_product_id).join(SupplierProduct,
                SupplierProduct.product_id == CatalogueKnowledgeLink.product_id).where(
                    SupplierProduct.mapping_status == "MATCHED", SupplierProduct.sku_normalized == identifier))])
        audit["channels"].append("model_and_aliases")
    recovered = requirements.raw_extraction.get("supplier_recovery", {}).get("catalogue_product_ids", [])
    recovered = [value for value in recovered if type(value) is int]
    if recovered:
        conditions.append(CatalogueProduct.id.in_(recovered))
        audit["channels"].append("discovered_supplier_models")
    if not conditions:
        return products, audit
    extra = session.scalars(select(CatalogueProduct).where(
        CatalogueProduct.catalogue_version_id == version_id, CatalogueProduct.lifecycle == "Active",
        CatalogueProduct.id.not_in({row.id for row in products}), or_(*conditions))
        .order_by(CatalogueProduct.id).limit(limit + 1)).all()
    audit.update(status="PARTIAL" if len(extra) > limit else "COMPLETE", added_ids=[row.id for row in extra[:limit]])
    return [*products, *extra[:limit]], audit
