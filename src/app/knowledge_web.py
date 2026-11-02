"""Local operator review of product evidence."""
import hashlib
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from app.persistence.models import (Job, KnowledgeProduct, ProductAttributeAssertion, ProductDocument,
    ProductDocumentSection, ProductDocumentVersion, WorkflowEvent, SupplierProduct, SupplierObservation,
    SupplierImport, CatalogueKnowledgeLink, CatalogueProduct, CatalogueVersion)
from app.services.product_knowledge import ProductKnowledgeService
from app.services.product_identity import mapping_review_token


def install_knowledge_web(app, factory_provider, clock, templates):
    @app.get("/supplier-mappings")
    def supplier_mappings(request: Request, after_id: int = Query(0, ge=0),
                          status: Literal["PENDING", "CONFLICT", "MATCHED", "ALL"] = "PENDING"):
        with factory_provider()() as session:
            query = select(SupplierProduct).join(SupplierObservation,
                SupplierObservation.id == SupplierProduct.latest_observation_id).join(SupplierImport,
                SupplierImport.id == SupplierObservation.supplier_import_id).where(
                SupplierImport.is_current.is_(True), SupplierProduct.id > after_id)
            if status != "ALL":
                query = query.where(SupplierProduct.mapping_status == status)
            rows = session.scalars(query.order_by(SupplierProduct.id).limit(51)).all()
        return templates.TemplateResponse(request=request, name="supplier_mappings.html", context={
            "title": "Supplier product mappings", "rows": rows[:50], "has_more": len(rows) > 50, "status": status})

    @app.get("/supplier-mappings/{mapping_id}")
    def supplier_mapping(request: Request, mapping_id: int, q: str = Query("", max_length=100)):
        with factory_provider()() as session:
            mapping = session.get(SupplierProduct, mapping_id)
            if mapping is None:
                raise HTTPException(404, "Supplier product not found")
            active = select(CatalogueKnowledgeLink.product_id).join(CatalogueProduct,
                CatalogueProduct.id == CatalogueKnowledgeLink.catalogue_product_id).join(CatalogueVersion,
                CatalogueVersion.id == CatalogueProduct.catalogue_version_id).where(CatalogueVersion.is_current.is_(True))
            query = select(KnowledgeProduct).where(KnowledgeProduct.id.in_(active))
            if q.strip():
                pattern = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                query = query.where(KnowledgeProduct.name.ilike(pattern, escape="\\") |
                    KnowledgeProduct.model.ilike(pattern, escape="\\") | KnowledgeProduct.manufacturer_part_number.ilike(pattern, escape="\\"))
            evidence = mapping.mapping_evidence or {}
            suggested_ids = sorted(set(evidence.get("candidate_product_ids", [])) |
                                   set(evidence.get("suggested_product_ids", [])))
            products = session.scalars(query.order_by(KnowledgeProduct.id.in_(suggested_ids).desc(),
                KnowledgeProduct.id).limit(51)).all()
        return templates.TemplateResponse(request=request, name="supplier_mapping.html", context={
            "title": mapping.sku_normalized, "mapping": mapping, "mapping_token": mapping_review_token(mapping),
            "products": products[:50], "more": len(products) > 50, "q": q, "suggested_ids": suggested_ids})

    @app.post("/supplier-mappings/{mapping_id}/review")
    def review_mapping(mapping_id: int, product_id: Annotated[int, Form(ge=0)],
                       mapping_token: Annotated[str, Form(min_length=64, max_length=64)],
                       observation_id: Annotated[int, Form(gt=0)], note: Annotated[str, Form(min_length=1, max_length=2000)]):
        from app.services.product_identity import review_supplier_mapping
        try:
            review_supplier_mapping(factory_provider(), clock, mapping_id, product_id or None,
                actor="local-web", note=note, expected_observation_id=observation_id,
                expected_mapping_token=mapping_token)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return RedirectResponse(f"/supplier-mappings/{mapping_id}", status_code=303)

    @app.get("/knowledge")
    def knowledge_products(request: Request, after_id: int = Query(0, ge=0), q: str = Query("", max_length=100)):
        with factory_provider()() as session:
            query = select(KnowledgeProduct).where(KnowledgeProduct.id > after_id)
            if q.strip():
                pattern = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                query = query.where(KnowledgeProduct.name.ilike(pattern, escape="\\") |
                    KnowledgeProduct.model.ilike(pattern, escape="\\") |
                    KnowledgeProduct.manufacturer_part_number.ilike(pattern, escape="\\"))
            products = session.scalars(query.order_by(KnowledgeProduct.id).limit(51)).all()
        return templates.TemplateResponse(request=request, name="knowledge.html", context={
            "title": "Product knowledge", "products": products[:50], "has_more": len(products) > 50, "q": q})

    @app.get("/knowledge/coverage")
    def coverage(request: Request, state: str = Query("ALL", max_length=40), after_id: int = Query(0, ge=0)):
        from app.services.knowledge_coverage import knowledge_coverage
        with factory_provider()() as session:
            try:
                report = knowledge_coverage(session, state=state, after_id=after_id)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        return templates.TemplateResponse(request=request, name="knowledge_coverage.html", context={
            "title": "สถานะความรู้สินค้า supplier", "report": report})

    @app.get("/knowledge/search")
    def search_documents(request: Request, q: str = Query("", max_length=200), after_id: int = Query(0, ge=0)):
        from app.services.document_search import search_document_sections
        try:
            with factory_provider()() as session:
                result = search_document_sections(session, q, after_id=after_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return templates.TemplateResponse(request=request, name="knowledge_search.html", context={
            "title": "ค้นข้อความใน datasheet", "q": q, **result})

    @app.get("/knowledge/sections/{section_id}")
    def source_section(request: Request, section_id: int):
        with factory_provider()() as session:
            row = session.execute(select(ProductDocumentSection, ProductDocumentVersion, ProductDocument)
                .join(ProductDocumentVersion, ProductDocumentVersion.id == ProductDocumentSection.document_version_id)
                .join(ProductDocument, ProductDocument.id == ProductDocumentVersion.document_id)
                .where(ProductDocumentSection.id == section_id)).first()
            if row is None:
                raise HTTPException(404, "Document section not found")
        return templates.TemplateResponse(request=request, name="knowledge_section.html", context={
            "title": "ข้อความจากเอกสาร", "section": row[0], "version": row[1], "document": row[2]})

    @app.get("/knowledge/{product_id}")
    def knowledge_product(request: Request, product_id: int, before_id: int | None = Query(None, ge=1)):
        from app.services.knowledge_rollout import research_mode_for
        from app.services.research_queue import current_product_ids
        with factory_provider()() as session:
            product = session.get(KnowledgeProduct, product_id)
            if product is None:
                raise HTTPException(404, "Product not found")
            research_available = research_mode_for(product.category) != "off" and session.scalar(
                select(KnowledgeProduct.id).where(KnowledgeProduct.id == product_id,
                    KnowledgeProduct.id.in_(current_product_ids()))) is not None
            query = select(ProductAttributeAssertion, ProductDocumentSection, ProductDocumentVersion, ProductDocument).join(
                ProductDocumentSection, ProductDocumentSection.id == ProductAttributeAssertion.section_id).join(
                ProductDocumentVersion, ProductDocumentVersion.id == ProductDocumentSection.document_version_id).join(
                ProductDocument, ProductDocument.id == ProductDocumentVersion.document_id).where(
                ProductAttributeAssertion.product_id == product_id)
            if before_id is not None:
                query = query.where(ProductAttributeAssertion.id < before_id)
            rows = session.execute(query.order_by(ProductAttributeAssertion.id.desc()).limit(51)).all()
            anchor_ids = {assertion.applicability.get("identity_section_id", section.id)
                for assertion, section, _, _ in rows[:50]}
            identity_sections = {section.id: section for section in session.scalars(
                select(ProductDocumentSection).where(ProductDocumentSection.id.in_(anchor_ids)))}
            reviews = {}
            for review in session.scalars(select(WorkflowEvent).where(WorkflowEvent.entity_type == "PRODUCT_ASSERTION",
                    WorkflowEvent.entity_id.in_([row[0].id for row in rows[:50]]),
                    WorkflowEvent.event_type.in_(["KNOWLEDGE_REVIEWED", "KNOWLEDGE_MACHINE_CHECK"]))
                    .order_by(WorkflowEvent.id.desc())):
                reviews.setdefault(review.entity_id, review)
            facts = ProductKnowledgeService.facts(session, product_id)
            jobs = session.scalars(select(Job).where(Job.entity_type == "KNOWLEDGE_PRODUCT",
                Job.entity_id == product_id).order_by(Job.id.desc()).limit(20)).all()
            events = session.scalars(select(WorkflowEvent).where(WorkflowEvent.entity_type == "KNOWLEDGE_PRODUCT",
                WorkflowEvent.entity_id == product_id).order_by(WorkflowEvent.id.desc()).limit(10)).all()
        from uuid import uuid4
        return templates.TemplateResponse(request=request, name="knowledge_product.html", context={
            "title": product.name or product.model or f"Product {product.id}", "product": product,
            "evidence": rows[:50], "has_more": len(rows) > 50, "facts": facts, "jobs": jobs, "events": events,
            "reviews": reviews, "identity_sections": identity_sections, "research_request_id": uuid4().hex,
            "research_available": research_available})

    @app.post("/knowledge/{product_id}/research")
    def request_research(product_id: int, request_id: Annotated[str, Form(pattern=r"^[a-f0-9]{32}$")]):
        from app.services.jobs import DurableJobQueue
        from app.services.research_queue import request_product_research
        factory = factory_provider()
        try:
            with factory.begin() as session:
                request_product_research(session, DurableJobQueue(factory, clock), product_id, request_id, actor="local-web")
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return RedirectResponse(f"/knowledge/{product_id}", status_code=303)

    @app.post("/knowledge/assertions/{assertion_id}/review")
    def review_assertion(assertion_id: int, decision: Annotated[str, Form()],
                         note: Annotated[str, Form(min_length=1, max_length=2000)],
                         expected_status: Annotated[str, Form()]):
        if decision not in {"accept", "reject"}:
            raise HTTPException(422, "Choose accept or reject")
        factory = factory_provider()
        with factory() as session:
            assertion = session.get(ProductAttributeAssertion, assertion_id)
            if assertion is None:
                raise HTTPException(404, "Assertion not found")
            product_id = assertion.product_id
        try:
            ProductKnowledgeService(factory, clock).review(assertion_id, accepted=decision == "accept",
                actor="local-web", note=note, expected_status=expected_status)
        except ValueError as exc:
            raise HTTPException(409, "Review could not be applied: " + str(exc)) from None
        except OSError:
            raise HTTPException(409, "Document evidence is unavailable; restore the source before accepting") from None
        return RedirectResponse(f"/knowledge/{product_id}", status_code=303)

    @app.get("/knowledge/documents/{version_id}/download")
    def download_document(version_id: int):
        with factory_provider()() as session:
            version = session.get(ProductDocumentVersion, version_id)
            if version is None:
                raise HTTPException(404, "Document not found")
            path = Path(version.stored_path).resolve()
            root = ProductKnowledgeService(None, clock).artifact_dir
            if not path.is_relative_to(root):
                raise HTTPException(409, "Document is outside the evidence store")
            try:
                content = path.read_bytes()
            except OSError:
                raise HTTPException(404, "Document artifact is unavailable") from None
            if hashlib.sha256(content).hexdigest() != version.sha256:
                raise HTTPException(409, "Document evidence has changed")
            suffix = "pdf" if version.media_type == "application/pdf" else "html"
        return Response(content, media_type="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="datasheet-{version_id}.{suffix}"',
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"})
