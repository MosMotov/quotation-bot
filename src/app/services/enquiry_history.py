import re

from sqlalchemy import String, and_, cast, func, or_, select

from app.persistence.models import (
    Approval, Comparison, Email, Enquiry, EnquiryItem, ExternalAttempt,
    ExternalDocument, Quotation, QuotationVersion, WebSupplierOffer, WorkflowEvent, EnquiryRequirement,
)

PAGE_SIZE = 25


def search_outcomes(session, enquiry_ids):
    outcomes = {key: {"found": 0, "failed": 0, "not_found": 0} for key in enquiry_ids}
    rows = session.execute(select(EnquiryItem.enquiry_id, EnquiryRequirement.raw_extraction_json)
        .join(EnquiryRequirement, EnquiryRequirement.enquiry_item_id == EnquiryItem.id)
        .where(EnquiryItem.enquiry_id.in_(enquiry_ids))).all()
    for enquiry_id, raw in rows:
        search = (raw or {}).get('supplier_search', {})
        if search.get('status') == 'FOUND' and search.get('offers'):
            outcomes[enquiry_id]['found'] += 1
        elif search.get('status') == 'FAILED':
            outcomes[enquiry_id]['failed'] += 1
        elif search.get('status') == 'NOT_FOUND':
            outcomes[enquiry_id]['not_found'] += 1
    return outcomes


def enquiry_number(history_id):
    match = re.fullmatch(r"ENQ-\d{4}-(\d{6,19})", history_id.upper())
    if not match:
        return None
    number = int(match[1])
    return number if 0 < number <= 9223372036854775807 else None


def history_page(session, query, status, page):
    conditions = []
    if query:
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        matches = [column.ilike(pattern, escape="\\") for column in (
            Enquiry.request_id, Enquiry.customer_name, Enquiry.customer_email, Enquiry.subject,
        )]
        matches.append(select(Quotation.id).where(Quotation.enquiry_id == Enquiry.id,
            Quotation.quote_number.ilike(pattern, escape="\\")).exists())
        matches.append(select(QuotationVersion.id).join(Quotation,
            Quotation.id == QuotationVersion.quotation_id).where(Quotation.enquiry_id == Enquiry.id,
                (Quotation.quote_number + ":V" + cast(QuotationVersion.version_no, String))
                .ilike(pattern, escape="\\")).exists())
        matches.append(select(ExternalDocument.id).join(QuotationVersion,
            QuotationVersion.id == ExternalDocument.quotation_version_id).join(Quotation,
            Quotation.id == QuotationVersion.quotation_id).where(Quotation.enquiry_id == Enquiry.id,
                or_(ExternalDocument.external_code.ilike(pattern, escape="\\"),
                    ExternalDocument.external_id.ilike(pattern, escape="\\"))).exists())
        number = enquiry_number(query)
        if number:
            record = session.get(Enquiry, number)
            if record and record.history_id == query.upper():
                matches.append(Enquiry.id == number)
        conditions.append(or_(*matches))
    if status:
        conditions.append(Enquiry.status == status)
    total = session.scalar(select(func.count()).select_from(Enquiry).where(*conditions))
    counts = select(Quotation.enquiry_id, func.count().label("quote_count")).group_by(
        Quotation.enquiry_id).subquery()
    rows = session.execute(select(Enquiry, func.coalesce(counts.c.quote_count, 0)).outerjoin(
        counts, counts.c.enquiry_id == Enquiry.id).where(*conditions).order_by(
        Enquiry.created_at.desc(), Enquiry.id.desc()).limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)).all()
    outcomes = search_outcomes(session, [row[0].id for row in rows])
    return {"records": [{"enquiry": row[0], "quote_count": row[1], "search_outcome": outcomes[row[0].id]} for row in rows],
            "total": total, "page": page, "pages": max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)}


def history_detail(session, history_id):
    number = enquiry_number(history_id)
    enquiry = session.get(Enquiry, number) if number else None
    if enquiry is None or enquiry.history_id != history_id.upper():
        return None
    quotes = session.scalars(select(Quotation).where(Quotation.enquiry_id == enquiry.id)
        .order_by(Quotation.created_at.desc(), Quotation.id.desc())).all()
    quote_ids = [quote.id for quote in quotes]
    versions = session.scalars(select(QuotationVersion).where(QuotationVersion.quotation_id.in_(quote_ids))
        .order_by(QuotationVersion.version_no.desc())).all() if quote_ids else []
    version_ids = [version.id for version in versions]
    documents = session.scalars(select(ExternalDocument).where(
        ExternalDocument.quotation_version_id.in_(version_ids)).order_by(ExternalDocument.id)).all() if version_ids else []
    approvals = session.scalars(select(Approval).where(Approval.quotation_version_id.in_(version_ids))
        .order_by(Approval.created_at.desc(), Approval.id.desc())).all() if version_ids else []
    attempts = session.scalars(select(ExternalAttempt).where(ExternalAttempt.quotation_version_id.in_(version_ids))
        .order_by(ExternalAttempt.started_at.desc(), ExternalAttempt.id.desc())).all() if version_ids else []
    items = session.scalars(select(EnquiryItem).where(EnquiryItem.enquiry_id == enquiry.id)
        .order_by(EnquiryItem.line_no)).all()
    item_ids = [item.id for item in items]
    comparison_ids = select(Comparison.id).where(Comparison.enquiry_item_id.in_(item_ids))
    web_offer_ids = select(WebSupplierOffer.id).where(WebSupplierOffer.enquiry_item_id.in_(item_ids))
    scope = [and_(WorkflowEvent.entity_type == "ENQUIRY", WorkflowEvent.entity_id == enquiry.id),
        and_(WorkflowEvent.entity_type == "ENQUIRY_ITEM", WorkflowEvent.entity_id.in_(item_ids)),
        and_(WorkflowEvent.entity_type == "COMPARISON", WorkflowEvent.entity_id.in_(comparison_ids)),
        and_(WorkflowEvent.entity_type == "WEB_OFFER", WorkflowEvent.entity_id.in_(web_offer_ids)),
        and_(WorkflowEvent.entity_type == "QUOTATION", WorkflowEvent.entity_id.in_(quote_ids)),
        and_(WorkflowEvent.entity_type == "QUOTATION_VERSION", WorkflowEvent.entity_id.in_(version_ids))]
    if enquiry.email_id:
        scope.append(and_(WorkflowEvent.entity_type == "EMAIL", WorkflowEvent.entity_id == enquiry.email_id))
    events = session.scalars(select(WorkflowEvent).where(or_(*scope)).order_by(
        WorkflowEvent.created_at.desc(), WorkflowEvent.id.desc())).all()
    versions_by_quote = {quote.id: [] for quote in quotes}
    documents_by_version = {version.id: [] for version in versions}
    for version in versions:
        versions_by_quote[version.quotation_id].append(version)
    for document in documents:
        documents_by_version[document.quotation_version_id].append(document)
    return {"record": enquiry, "search_outcome": search_outcomes(session, [enquiry.id])[enquiry.id],
            "email": session.get(Email, enquiry.email_id) if enquiry.email_id else None,
            "items": items, "quotes": quotes, "versions_by_quote": versions_by_quote,
            "documents_by_version": documents_by_version, "approvals": approvals,
            "attempts": attempts, "events": events}
