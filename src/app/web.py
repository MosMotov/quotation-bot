from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from decimal import Decimal
from typing import Annotated
from urllib.error import URLError
from urllib.request import urlopen
from urllib.parse import quote as urlquote, urlencode
from typing import Literal
import httpx
from uuid import uuid4
from zipfile import BadZipFile

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.clock import BANGKOK, Clock
from app.config import get_settings
from app.services.job_status import job_counts, problem_jobs, retrying_jobs
from app.services.enquiry_history import history_detail, history_page
from app.services.worker_monitoring import worker_health
from app.domain.enums import ConflictStatus, EnquiryStatus
from app.importers.registry import default_registry
from app.persistence.models import (
    Approval,
    AuditEvent,
    CatalogueProduct,
    CatalogueVersion,
    Comparison,
    ComparisonCandidate,
    Email,
    Enquiry,
    EnquiryItem,
    ExternalAttempt,
    ExternalDocument,
    Job,
    Quotation,
    QuotationLine,
    QuotationVersion,
    Supplier,
    SupplierImport,
    SupplierObservation,
    SupplierObservationConflict,
    TelegramNotification,
    WorkflowEvent,
    WebSupplierOffer,
    EnquiryRequirement,
)
from app.services.quotations import QuotationService
from app.services.jobs import DurableJobQueue
from app.services.web_imports import MAX_UPLOAD_BYTES, WebImportService
from app.services.manual_quotation import ManualItemInput, active_manual_items, change_manual_item, draft_readiness, verify_manual_form

WEB_ROOT = Path(__file__).parent / "web_assets"
templates = Jinja2Templates(directory=WEB_ROOT / "templates")
templates.env.filters["bangkok_datetime"] = lambda value: value.astimezone(BANGKOK).strftime("%d %b %Y · %H:%M") if value else "—"


def install_web(
    app: FastAPI,
    factory_provider: Callable[[], sessionmaker[Session]],
    clock: Clock,
    quotation_provider_url: Callable[[], str] | None = None,
    quotation_provider_mode: Callable[[], str] | None = None,
) -> None:
    app.mount("/static", StaticFiles(directory=WEB_ROOT / "static"), name="static")
    from app.knowledge_web import install_knowledge_web
    install_knowledge_web(app, factory_provider, clock, templates)
    importer: WebImportService | None = None

    def imports() -> WebImportService:
        nonlocal importer
        if importer is None:
            importer = WebImportService(factory_provider(), clock, default_registry())
        return importer

    def page(request: Request, title: str, rows=(), columns=(), **context):
        return templates.TemplateResponse(
            request=request,
            name="table.html",
            context={"title": title, "rows": rows, "columns": columns, **context},
        )

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse("/dashboard", status_code=303)

    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard(request: Request):
        with factory_provider()() as session:
            counts = {
                "Suppliers": session.scalar(select(func.count()).select_from(Supplier)),
                "Observations": session.scalar(
                    select(func.count()).select_from(SupplierObservation)
                ),
                "Conflicts": session.scalar(
                    select(func.count())
                    .select_from(SupplierObservationConflict)
                    .where(SupplierObservationConflict.status == ConflictStatus.OPEN)
                ),
                "Needs clarification": session.scalar(
                    select(func.count())
                    .select_from(Enquiry)
                    .where(Enquiry.status == EnquiryStatus.NEEDS_CLARIFICATION)
                ),
                "No valid offer": session.scalar(
                    select(func.count())
                    .select_from(Enquiry)
                    .where(Enquiry.status == EnquiryStatus.NO_VALID_OFFER)
                ),
                "Pending approval": session.scalar(
                    select(func.count())
                    .select_from(QuotationVersion)
                    .where(QuotationVersion.status == EnquiryStatus.PENDING_APPROVAL)
                ),
                "Approved": session.scalar(
                    select(func.count())
                    .select_from(QuotationVersion)
                    .where(QuotationVersion.status == EnquiryStatus.APPROVED)
                ),
            }
            latest = session.scalars(
                select(SupplierImport).order_by(SupplierImport.id.desc()).limit(5)
            ).all()
            jobs_summary = job_counts(session)
            telegram_activity = (
                session.scalar(
                    select(func.count())
                    .select_from(TelegramNotification)
                    .where(TelegramNotification.status == "SENT")
                )
                or 0
            )
        provider_mode = quotation_provider_mode() if quotation_provider_mode else "PEAK_MOCK"
        try:
            if provider_mode == "PEAK":
                raise URLError("The real PEAK API has no demo health endpoint")
            provider_url = (
                quotation_provider_url()
                if quotation_provider_url
                else "http://mock-quotation:8010"
            )
            with urlopen(
                f"{provider_url.rstrip('/')}/health", timeout=0.15
            ) as response:
                mock_status = "Available" if response.status == 200 else "Unavailable"
        except (TimeoutError, URLError):
            mock_status = "Unavailable"
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "title": "Operations overview",
                "counts": counts,
                "jobs_summary": jobs_summary,
                "latest": latest,
                "mock_status": mock_status if provider_mode == "PEAK_MOCK" else "Real PEAK configured",
                "provider_mode": provider_mode,
                "telegram_activity": telegram_activity,
                "worker_health": worker_health(factory_provider(), clock.now()),
            },
        )

    @app.get("/suppliers", response_class=HTMLResponse)
    def suppliers(request: Request):
        with factory_provider()() as session:
            rows = session.scalars(select(Supplier).order_by(Supplier.id)).all()
        return templates.TemplateResponse(
            request=request,
            name="suppliers.html",
            context={"title": "Suppliers", "suppliers": rows},
        )

    @app.get("/suppliers/{supplier_id}", response_class=HTMLResponse)
    def supplier_detail(request: Request, supplier_id: int):
        with factory_provider()() as session:
            supplier = session.get(Supplier, supplier_id)
            if not supplier:
                raise HTTPException(404, "supplier not found")
            observations = session.scalars(
                select(SupplierObservation)
                .join(
                    SupplierImport,
                    SupplierImport.id == SupplierObservation.supplier_import_id,
                )
                .where(SupplierObservation.supplier_id == supplier_id)
                .where(SupplierImport.is_current.is_(True))
                .order_by(SupplierObservation.id.desc())
                .limit(100)
            ).all()
        return templates.TemplateResponse(
            request=request,
            name="supplier_detail.html",
            context={
                "title": supplier.name,
                "supplier": supplier,
                "observations": observations,
            },
        )

    @app.post("/suppliers/{supplier_id}/imports/preview", response_class=HTMLResponse)
    async def supplier_preview(
        request: Request,
        supplier_id: int,
        file: Annotated[UploadFile, File()],
    ):
        with factory_provider()() as session:
            supplier = session.get(Supplier, supplier_id)
            if not supplier:
                raise HTTPException(404, "supplier not found")
            supplier_code = supplier.code
        try:
            preview = imports().preview_supplier(
                supplier_code, file.filename or "", await file.read(MAX_UPLOAD_BYTES + 1)
            )
        except (ValueError, KeyError, BadZipFile) as exc:
            return templates.TemplateResponse(
                request=request,
                name="error.html",
                context={"title": "Import rejected", "message": str(exc)},
                status_code=400,
            )
        response = templates.TemplateResponse(
            request=request,
            name="preview.html",
            context={"title": "Review import", "preview": preview},
        )
        response.headers["x-preview-token"] = preview.token
        return response

    @app.post("/imports/preview/{token}/confirm")
    def confirm_import(token: str):
        try:
            result = imports().confirm(token)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        return RedirectResponse(
            f"/imports/{result.import_id}?confirmed=1", status_code=303
        )

    @app.get("/imports", response_class=HTMLResponse)
    def import_list(request: Request):
        with factory_provider()() as session:
            rows = session.scalars(
                select(SupplierImport).order_by(SupplierImport.id.desc())
            ).all()
        return page(
            request,
            "Supplier imports",
            rows,
            (
                ("id", "ID"),
                ("original_filename", "File"),
                ("status", "Status"),
                ("rows_seen", "Rows"),
                ("rows_invalid", "Invalid"),
                ("rows_duplicate", "Duplicates"),
                ("rows_conflict", "Conflicts"),
            ),
            detail_prefix="/imports/",
        )

    @app.get("/imports/{import_id}", response_class=HTMLResponse)
    def import_detail(request: Request, import_id: int):
        with factory_provider()() as session:
            record = session.get(SupplierImport, import_id)
            if not record:
                raise HTTPException(404, "import not found")
            rows = session.scalars(
                select(SupplierObservation).where(
                    SupplierObservation.supplier_import_id == import_id
                )
            ).all()
        return templates.TemplateResponse(
            request=request,
            name="import_detail.html",
            context={
                "title": f"Import #{import_id}",
                "record": record,
                "observations": rows,
            },
        )

    @app.get("/catalogue", response_class=HTMLResponse)
    def catalogue(request: Request):
        with factory_provider()() as session:
            version = session.scalar(
                select(CatalogueVersion).where(CatalogueVersion.is_current.is_(True))
            )
            rows = (
                session.scalars(
                    select(CatalogueProduct)
                    .where(CatalogueProduct.catalogue_version_id == version.id)
                    .order_by(CatalogueProduct.sku_normalized)
                ).all()
                if version
                else []
            )
        return templates.TemplateResponse(
            request=request,
            name="catalogue.html",
            context={
                "title": "Product catalogue",
                "version": version,
                "products": rows,
            },
        )

    @app.post("/catalogue/import")
    async def catalogue_import(file: Annotated[UploadFile, File()]):
        try:
            result = imports().import_catalogue(file.filename or "", await file.read(MAX_UPLOAD_BYTES + 1))
        except (ValueError, BadZipFile) as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(
            f"/catalogue?import_id={result.import_id}", status_code=303
        )

    def simple_list(request: Request, model, title: str, columns, detail_prefix=None):
        with factory_provider()() as session:
            rows = session.scalars(
                select(model).order_by(model.id.desc()).limit(200)
            ).all()
        return page(request, title, rows, columns, detail_prefix=detail_prefix)

    @app.get("/emails", response_class=HTMLResponse)
    def emails(request: Request):
        return simple_list(
            request,
            Email,
            "Emails",
            (
                ("id", "ID"),
                ("from_address", "From"),
                ("subject", "Subject"),
                ("status", "Status"),
            ),
            "/emails/",
        )

    @app.get("/emails/{email_id}", response_class=HTMLResponse)
    def email_detail(request: Request, email_id: int):
        with factory_provider()() as session:
            record = session.get(Email, email_id)
        if not record:
            raise HTTPException(404, "email not found")
        return templates.TemplateResponse(
            request=request,
            name="record.html",
            context={"title": f"Email #{email_id}", "record": record},
        )

    @app.get("/history", response_class=HTMLResponse)
    def enquiry_history(request: Request, q: str = Query("", max_length=200),
                        status: str = Query("", max_length=50), page_no: int = Query(1, alias="page", ge=1)):
        with factory_provider()() as session:
            context = history_page(session, q.strip(), status, page_no)
        return templates.TemplateResponse(request=request, name="history.html", context={
            "title": "Enquiry history", "q": q.strip(), "selected_status": status,
            "statuses": list(EnquiryStatus), **context})

    @app.get("/history/{history_id}", response_class=HTMLResponse)
    def enquiry_history_detail(request: Request, history_id: str):
        with factory_provider()() as session:
            context = history_detail(session, history_id)
        if context is None:
            raise HTTPException(404, "enquiry history not found")
        return templates.TemplateResponse(request=request, name="history_detail.html", context={
            "title": context["record"].history_id, **context,
            "show_mock_documents": quotation_provider_mode and quotation_provider_mode() == "PEAK_MOCK"})

    @app.get("/mock-documents/{document_id}/{kind}")
    def mock_document(document_id: int, kind: Literal["view", "document"]):
        if not quotation_provider_mode or quotation_provider_mode() != "PEAK_MOCK" or not quotation_provider_url:
            raise HTTPException(404)
        with factory_provider()() as session:
            document = session.get(ExternalDocument, document_id)
            if not document or document.provider != "PEAK_MOCK" or not document.external_id or document.external_id in {".", ".."}:
                raise HTTPException(404)
            external_id = urlquote(document.external_id, safe="")
        try:
            result = httpx.get(f"{quotation_provider_url().rstrip('/')}/v1/quotations/{external_id}/{kind}", timeout=30)
            if result.status_code == 404:
                raise HTTPException(404)
            result.raise_for_status()
        except httpx.HTTPError as exc:
            raise HTTPException(502, "เปิดเอกสารจำลองไม่ได้") from exc
        return Response(result.content, media_type="text/html" if kind == "view" else "application/pdf")

    @app.get("/enquiries", response_class=HTMLResponse)
    def enquiries(request: Request):
        return simple_list(
            request,
            Enquiry,
            "Enquiries",
            (
                ("id", "ID"),
                ("request_id", "Request"),
                ("customer_name", "Customer"),
                ("status", "Status"),
            ),
            "/enquiries/",
        )

    @app.get("/enquiries/{enquiry_id}", response_class=HTMLResponse)
    def enquiry_detail(request: Request, enquiry_id: int):
        with factory_provider()() as session:
            record = session.get(Enquiry, enquiry_id)
            items = session.scalars(
                select(EnquiryItem).where(EnquiryItem.enquiry_id == enquiry_id).order_by(EnquiryItem.line_no)
            ).all()
            latest = select(func.max(Comparison.id)).where(Comparison.enquiry_item_id.in_([item.id for item in items])).group_by(Comparison.enquiry_item_id)
            current = session.scalars(select(Comparison).where(Comparison.id.in_(latest))).all()
            comparisons = [row for row in current if row.selected_candidate_id is not None]
            from app.services.enquiry_report import supplier_leads, supplier_lead_gaps, supplier_stock_leads
            stock_leads = supplier_stock_leads(session, [row.id for row in current])
            unresolved = {item.id: item.line_no for item in items if item.status == "NO_VALID_OFFER"}
            leads = [{"line": unresolved[row.enquiry_item_id], **lead, "gaps": supplier_lead_gaps(lead)}
                     for row in sorted(current, key=lambda row: unresolved.get(row.enquiry_item_id, 0))
                     if row.enquiry_item_id in unresolved and row.selected_candidate_id is None
                     for lead in supplier_leads(session, row.id)]
            offers = session.scalars(select(WebSupplierOffer).where(
                WebSupplierOffer.enquiry_item_id.in_([item.id for item in items]), WebSupplierOffer.is_current.is_(True))
                .order_by(WebSupplierOffer.id)).all()
            from app.services.public_web import public_url
            web_searches = []
            for requirement in session.scalars(select(EnquiryRequirement).where(
                    EnquiryRequirement.enquiry_item_id.in_([item.id for item in items]))):
                search = (requirement.raw_extraction_json or {}).get("supplier_search", {})
                if search.get("discovery_source") in {"google", "retailer"}:
                    web_searches.append({**search, "item_id": requirement.enquiry_item_id,
                        "search_results": [hit for hit in search.get("search_results", []) if public_url(hit.get("url", ""))]})
            from app.services.web_offers import selected_comparison_ids, WebOfferService
            selected_ids = selected_comparison_ids(session, enquiry_id)
            offer_errors = {}
            for offer in offers:
                try:
                    WebOfferService.validate(session, offer, next(item for item in items if item.id == offer.enquiry_item_id), clock.now(), confirmed=False)
                except ValueError as exc:
                    offer_errors[offer.id] = str(exc)
        if not record:
            raise HTTPException(404, "enquiry not found")
        return templates.TemplateResponse(
            request=request,
            name="enquiry.html",
            context={"title": record.request_id, "record": record, "items": items,
                     "comparisons": comparisons, "offers": offers, "selected_ids": selected_ids,
                     "offer_errors": offer_errors, "web_searches": web_searches, "supplier_leads": leads,
                     "stock_leads": stock_leads},
        )

    @app.get("/web-offers/{offer_id}", response_class=HTMLResponse)
    def web_offer_evidence(request: Request, offer_id: int):
        with factory_provider()() as session:
            offer = session.get(WebSupplierOffer, offer_id)
            if offer is None:
                raise HTTPException(404, "web offer not found")
            item = session.get(EnquiryItem, offer.enquiry_item_id)
        return templates.TemplateResponse(request=request, name="web_offer_evidence.html",
            context={"title": f"Web evidence #{offer.id}", "offer": offer, "item": item})

    @app.post("/web-offers/{offer_id}/confirm")
    def confirm_web_offer(offer_id: int, evidence_hash: str = Form(...), quantity: int = Form(...),
                          acknowledged: bool = Form(False), note: str = Form(""), actor: str = Form("local-user")):
        from app.services.web_offers import WebOfferService
        try:
            enquiry_id = WebOfferService(factory_provider(), clock).confirm(offer_id, evidence_hash, quantity,
                acknowledged=acknowledged, note=note, actor=actor)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/enquiries/{enquiry_id}#combined-quote", status_code=303)

    def render_web_offer_review(request, offer_id, *, error=None, values=None, status_code=200):
        with factory_provider()() as session:
            offer = session.get(WebSupplierOffer, offer_id)
            if offer is None:
                raise HTTPException(404, "web offer not found")
            item = session.get(EnquiryItem, offer.enquiry_item_id)
            enquiry = session.get(Enquiry, item.enquiry_id)
            from app.services.quotations import QuotationService
            from app.services.enquiry_report import requirement_description
            import json
            saved = QuotationService._requirements(session, item)
            labels = {"model": "รุ่น", "interface": "การเชื่อมต่อ", "connection": "การเชื่อมต่อ",
                      "product_type": "ประเภทสินค้า", "included_accessories": "อุปกรณ์ที่รวม",
                      "microsoft_teams_certified": "รับรอง Microsoft Teams"}
            details = {}
            for key, value in saved.extra_constraints.items():
                if key == "included_accessories" and isinstance(value, str):
                    try:
                        accessories = json.loads(value)
                        if isinstance(accessories, list):
                            value = " + ".join(str(part) for part in accessories)
                    except ValueError:
                        pass
                if key == "microsoft_teams_certified":
                    value = {"true": "ต้องมี", "false": "ต้องไม่มี"}.get(str(value).lower(), value)
                details[labels.get(key, key)] = value
            requirements = requirement_description(saved.model_copy(update={"extra_constraints": details}))
        return templates.TemplateResponse(request=request, name="web_offer_review.html", status_code=status_code,
            context={"title": "ตรวจข้อมูลและเพิ่มใบเสนอราคา", "offer": offer, "item": item,
                     "enquiry": enquiry, "requirements": requirements, "error": error, "values": values or {}})

    def render_web_offer_add(request, offer_id, error=None, status_code=200):
        with factory_provider()() as session:
            offer = session.get(WebSupplierOffer, offer_id)
            item = session.get(EnquiryItem, offer.enquiry_item_id) if offer else None
            if item is None:
                raise HTTPException(404, "Web offer not found")
        return templates.TemplateResponse(request=request, name="web_offer_add.html", status_code=status_code,
            context={"title": "เพิ่มเข้าใบเสนอราคา", "offer": offer, "item": item, "error": error})

    @app.get("/web-offers/{offer_id}/add", response_class=HTMLResponse)
    def web_offer_add(request: Request, offer_id: int):
        return render_web_offer_add(request, offer_id)

    @app.post("/web-offers/{offer_id}/add", response_class=HTMLResponse)
    def save_web_offer_add(request: Request, offer_id: int, unit_cost_thb: Decimal = Form(...),
                           evidence_hash: str = Form(...), quantity: int = Form(...)):
        from app.services.web_offers import WebOfferService
        try:
            selected_id = WebOfferService(factory_provider(), clock).add_to_quote(offer_id, actor="local-user",
                unit_cost_thb=unit_cost_thb, evidence_hash=evidence_hash, quantity=quantity)
        except ValueError as exc:
            return render_web_offer_add(request, offer_id, str(exc), 409)
        with factory_provider()() as session:
            selected = session.get(WebSupplierOffer, selected_id)
            item = session.get(EnquiryItem, selected.enquiry_item_id)
            enquiry_id = item.enquiry_id
        return RedirectResponse(f"/enquiries/{enquiry_id}#combined-quote", status_code=303)

    @app.get("/web-offers/{offer_id}/review", response_class=HTMLResponse)
    def review_web_offer(request: Request, offer_id: int):
        return RedirectResponse(f"/web-offers/{offer_id}/add", status_code=303)

    @app.post("/web-offers/{offer_id}/review", response_class=HTMLResponse)
    def save_web_offer_review(request: Request, offer_id: int, evidence_hash: str = Form(...),
                              quantity: int = Form(...), unit_cost_thb: Decimal = Form(...),
                              available_quantity: int = Form(...), actor: str = Form(...), note: str = Form(...),
                              acknowledged: bool = Form(False), specifications_confirmed: bool = Form(False)):
        from app.services.web_offers import WebOfferService
        try:
            enquiry_id = WebOfferService(factory_provider(), clock).review_and_select(offer_id, evidence_hash, quantity,
                unit_cost_thb=unit_cost_thb, available_quantity=available_quantity, acknowledged=acknowledged,
                specifications_confirmed=specifications_confirmed, actor=actor, note=note)
        except ValueError as exc:
            return render_web_offer_review(request, offer_id, error=str(exc), status_code=409,
                values={"unit_cost_thb": unit_cost_thb, "available_quantity": available_quantity,
                        "actor": actor, "note": note})
        return RedirectResponse(f"/enquiries/{enquiry_id}#combined-quote", status_code=303)

    @app.post("/enquiry-items/{item_id}/refresh-web")
    def refresh_web_offers(item_id: int):
        from app.services.web_offers import WebOfferService
        with factory_provider()() as session:
            item = session.get(EnquiryItem, item_id)
            if not item:
                raise HTTPException(404, "enquiry item not found")
            requirements = QuotationService._requirements(session, item)
            enquiry_id = item.enquiry_id
            comparison_id = session.scalar(select(Comparison.id).where(Comparison.enquiry_item_id == item_id)
                .order_by(Comparison.id.desc()).limit(1))
        from app.services.sourcing_knowledge import supplier_knowledge_pages, supplier_model_matches
        from time import monotonic
        knowledge_started = monotonic()
        knowledge_pages = (() if requirements.exact_sku or requirements.extra_constraints.get("model") else
            supplier_knowledge_pages(factory_provider(), requirements, comparison_id))
        knowledge_seconds = monotonic() - knowledge_started
        from app.services.retailer_keyword_search import RetailerKeywordSearch
        search = RetailerKeywordSearch(use_cache=False).search(requirements,
            knowledge_pages=knowledge_pages,
            supplier_lookup=lambda candidates: supplier_model_matches(factory_provider(), candidates))
        search["timing"] = {**search.get("timing", {}), "knowledge_seconds": round(knowledge_seconds, 3)}
        if search["status"] != "FAILED":
            WebOfferService(factory_provider(), clock).replace(item_id, search["offers"])
        with factory_provider().begin() as session:
            stored = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == item_id))
            stored.raw_extraction_json = {**stored.raw_extraction_json, "supplier_search": {**search, "searched_at": clock.now().isoformat()}}
            from app.services.jobs import DurableJobQueue
            from app.services.supplier_recovery import schedule_supplier_recovery
            recovery = schedule_supplier_recovery(session, DurableJobQueue(factory_provider(), clock), item_id, search)
            if recovery:
                stored.raw_extraction_json = {**stored.raw_extraction_json, "supplier_search": {
                    **stored.raw_extraction_json["supplier_search"], "supplier_recovery": recovery}}
        return RedirectResponse(f"/enquiries/{enquiry_id}#web-offers", status_code=303)

    @app.get("/enquiries/{enquiry_id}/manual-items", response_class=HTMLResponse)
    def manual_items_form(request: Request, enquiry_id: int, user_id: int, expires: int, signature: str):
        try:
            verify_manual_form(get_settings(), enquiry_id, user_id, expires, signature, clock.now())
        except ValueError as exc:
            raise HTTPException(403, str(exc)) from exc
        with factory_provider()() as session:
            record = session.get(Enquiry, enquiry_id)
            if record is None:
                raise HTTPException(404, "ไม่พบคำขอ")
            originals = session.scalars(select(EnquiryItem).where(EnquiryItem.enquiry_id == enquiry_id)
                .order_by(EnquiryItem.line_no)).all()
            manual = active_manual_items(session, enquiry_id)
        return templates.TemplateResponse(request=request, name="manual_quotation.html",
            context={"title": f"เพิ่มรายการเอง · #{enquiry_id}", "record": record, "originals": originals,
                     "manual_items": manual, "submission_key": uuid4().hex,
                     "link_fields": {"user_id": user_id, "expires": expires, "signature": signature}},
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.post("/enquiries/{enquiry_id}/manual-items")
    def save_manual_item(enquiry_id: int, user_id: Annotated[int, Form()], expires: Annotated[int, Form()],
                         signature: Annotated[str, Form()], action: Annotated[str, Form()] = "save",
                         item_id: Annotated[int | None, Form()] = None, enquiry_item_id: Annotated[int | None, Form()] = None,
                         description: Annotated[str, Form()] = "", quantity: Annotated[int | None, Form()] = None,
                         unit_selling_price: Annotated[Decimal | None, Form()] = None,
                         sku: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "",
                         submission_key: Annotated[str | None, Form(pattern=r"^[a-f0-9]{32}$")] = None):
        try:
            verify_manual_form(get_settings(), enquiry_id, user_id, expires, signature, clock.now())
        except ValueError as exc:
            raise HTTPException(403, str(exc)) from exc
        if action not in {"save", "remove"} or (action == "remove" and item_id is None):
            raise HTTPException(400, "คำสั่งไม่ถูกต้อง")
        try:
            values = None if action == "remove" else ManualItemInput(description=description, quantity=quantity,
                unit_selling_price=unit_selling_price, enquiry_item_id=enquiry_item_id, sku=sku or None, note=note or None)
            change_manual_item(factory_provider(), clock, enquiry_id, f"telegram:{user_id}", values,
                item_id=item_id, submission_key=submission_key)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        query = urlencode({"user_id": user_id, "expires": expires, "signature": signature})
        return RedirectResponse(f"/enquiries/{enquiry_id}/manual-items?{query}", status_code=303,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.post("/enquiries/{enquiry_id}/quotation")
    def create_combined_quote(enquiry_id: int, comparison_ids: Annotated[list[int], Form()] = [],
                              web_offer_ids: Annotated[list[int], Form()] = []):
        try:
            quote = QuotationService(factory_provider(), clock).confirm_offers(comparison_ids,
                web_offer_ids=web_offer_ids, enquiry_id=enquiry_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/quotations/{quote.quotation_id}", status_code=303)

    @app.get("/quotation-versions/{version_id}/document/{format}")
    def draft_document(version_id: int, format: str):
        from app.config import get_settings
        from app.services.documents import QuotationDocumentService
        if format not in {"pdf", "xlsx"}:
            raise HTTPException(404, "document format not found")
        with factory_provider()() as session:
            if not session.get(QuotationVersion, version_id):
                raise HTTPException(404, "quotation version not found")
        template = Path(__file__).resolve().parents[2] / "docs/Sample/04_Quotation_Template/Draft_Quotation_Template.xlsx"
        paths = QuotationDocumentService(factory_provider()).generate(version_id, template, Path(get_settings().telegram_data_dir))
        path = getattr(paths, format)
        return FileResponse(path, filename=path.name)

    @app.get("/comparisons/{comparison_id}", response_class=HTMLResponse)
    def comparison_detail(request: Request, comparison_id: int):
        with factory_provider()() as session:
            comparison = session.get(Comparison, comparison_id)
            metrics = session.scalar(select(WorkflowEvent.payload_json).where(
                WorkflowEvent.entity_type == "COMPARISON", WorkflowEvent.entity_id == comparison_id,
                WorkflowEvent.event_type == "SUPPLIER_SEARCH_METRICS").order_by(WorkflowEvent.id.desc()).limit(1))
            from app.services.search_metrics import comparison_research_usage
            research_usage = comparison_research_usage(session, metrics)
            from app.services.request_usage import parsing_usage
            request_id = session.scalar(select(Enquiry.request_id).join(EnquiryItem,
                EnquiryItem.enquiry_id == Enquiry.id).where(
                EnquiryItem.id == comparison.enquiry_item_id)) if comparison else None
            parser_usage = parsing_usage(session, request_id) if request_id else []
            from app.services.response_timing import response_timing
            timing = response_timing(session, session.scalar(select(Enquiry).where(
                Enquiry.request_id == request_id))) if request_id else None
            candidates = session.scalars(
                select(ComparisonCandidate)
                .where(ComparisonCandidate.comparison_id == comparison_id)
                .order_by(
                    ComparisonCandidate.rank_order.nullslast(), ComparisonCandidate.id
                )
            ).all()
        if not comparison:
            raise HTTPException(404, "comparison not found")
        return templates.TemplateResponse(
            request=request,
            name="comparison.html",
            context={
                "title": f"Comparison #{comparison_id}",
                "comparison": comparison,
                "candidates": candidates,
                "search_metrics": metrics,
                "research_usage": research_usage,
                "parser_usage": parser_usage,
                "response_timing": timing,
            },
        )

    @app.get("/quotations", response_class=HTMLResponse)
    def quotations(request: Request):
        return simple_list(
            request,
            Quotation,
            "Quotations",
            (
                ("id", "ID"),
                ("quote_number", "Quote"),
                ("current_version_id", "Current version"),
            ),
            "/quotations/",
        )

    @app.get("/quotations/{quotation_id}", response_class=HTMLResponse)
    def quotation_detail(request: Request, quotation_id: int):
        with factory_provider()() as session:
            quote = session.get(Quotation, quotation_id)
            enquiry = session.get(Enquiry, quote.enquiry_id) if quote else None
            versions = session.scalars(
                select(QuotationVersion)
                .where(QuotationVersion.quotation_id == quotation_id)
                .order_by(QuotationVersion.version_no.desc())
            ).all()
            version_ids = [version.id for version in versions]
            documents = session.scalars(select(ExternalDocument).where(
                ExternalDocument.quotation_version_id.in_(version_ids))).all() if version_ids else []
            lines = (
                session.scalars(
                    select(QuotationLine).where(
                        QuotationLine.quotation_version_id.in_(version_ids)
                    )
                ).all()
                if version_ids
                else []
            )
            approvals = (
                session.scalars(
                    select(Approval).where(
                        Approval.quotation_version_id.in_(version_ids)
                    )
                ).all()
                if version_ids
                else []
            )
            attempts = (
                session.scalars(
                    select(ExternalAttempt)
                    .where(ExternalAttempt.quotation_version_id.in_(version_ids))
                    .order_by(ExternalAttempt.id.desc())
                ).all()
                if version_ids
                else []
            )
            readiness = draft_readiness(session, quote.enquiry_id, quote.current_version_id) if quote and quote.current_version_id else {}
        if not quote:
            raise HTTPException(404, "quotation not found")
        return templates.TemplateResponse(
            request=request,
            name="quotation.html",
            context={
                "title": quote.quote_number,
                "quote": quote,
                "versions": versions,
                "lines": lines,
                "approvals": approvals,
                "attempts": attempts,
                "documents": documents,
                "enquiry": enquiry,
                "readiness": readiness,
                "show_mock_documents": quotation_provider_mode() == "PEAK_MOCK",
            },
        )

    def quotation_decision(
        version_id: int,
        content_hash: str,
        actor: str,
        decision: str,
        comment: str | None = None,
    ) -> RedirectResponse:
        with factory_provider()() as session:
            version = session.get(QuotationVersion, version_id)
            if not version:
                raise HTTPException(404, "quotation version not found")
            quotation_id = version.quotation_id
        service = QuotationService(factory_provider(), clock, job_queue=DurableJobQueue(factory_provider(), clock))
        try:
            if decision == "APPROVED":
                service.approve(version_id, content_hash, actor)
            else:
                service.reject(version_id, content_hash, actor, comment)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/quotations/{quotation_id}", status_code=303)

    @app.post("/quotation-versions/{version_id}/approve")
    def approve_version(
        version_id: int,
        content_hash: str = Form(...),
        actor: str = Form("local-user"),
    ):
        return quotation_decision(version_id, content_hash, actor, "APPROVED")

    @app.post("/quotation-versions/{version_id}/reject")
    def reject_version(
        version_id: int,
        content_hash: str = Form(...),
        actor: str = Form("local-user"),
        comment: str | None = Form(None),
    ):
        return quotation_decision(version_id, content_hash, actor, "REJECTED", comment)

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs(request: Request,
             state: str = Query("problems", pattern="^(problems|retrying|all|PENDING|RUNNING|SUCCEEDED|FAILED|CANCELLED)$"),
             page_no: int = Query(1, ge=1, le=100000)):
        query = select(Job)
        if state == "problems":
            query = query.where(problem_jobs())
        elif state == "retrying":
            query = query.where(retrying_jobs())
        elif state != "all":
            query = query.where(Job.status == state)
        with factory_provider()() as session:
            counts = job_counts(session)
            rows = session.scalars(query.order_by(Job.id.desc()).offset((page_no - 1) * 50).limit(51)).all()
        return templates.TemplateResponse(request=request, name="jobs.html", context={
            "title": "สถานะงาน", "rows": rows[:50], "counts": counts, "state": state,
            "page_no": page_no, "has_next": len(rows) > 50, "now": clock.now()})

    @app.get("/audit", response_class=HTMLResponse)
    def audit(request: Request):
        with factory_provider()() as session:
            audit_rows = session.scalars(
                select(AuditEvent).order_by(AuditEvent.id.desc()).limit(200)
            ).all()
            workflow_rows = session.scalars(
                select(WorkflowEvent).order_by(WorkflowEvent.id.desc()).limit(200)
            ).all()
        return templates.TemplateResponse(
            request=request,
            name="audit.html",
            context={
                "title": "Audit timeline",
                "audit_rows": audit_rows,
                "workflow_rows": workflow_rows,
            },
        )
