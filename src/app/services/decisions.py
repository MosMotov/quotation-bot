from __future__ import annotations

from typing import Any
from time import perf_counter

from sqlalchemy import String, any_, bindparam, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock
from app.domain.catalogue_contract import category_retrieval_keys, attribute_key, category_key, normalize_requirements
from app.domain.enums import EnquiryStatus, ImportStatus
from app.domain.matching import missing_requirement_fields, select_offer
from app.domain.pricing import PricingPolicy, configured_pricing
from app.services.request_usage import request_model_usage
from app.domain.schemas import (
    CatalogueOffer,
    DecisionResult,
    RequirementSet,
    SupplierAllocation,
    SupplierOffer,
)
from app.importers.normalization import normalize_sku
from app.parsers.fixture_enquiries import FixtureEnquiryParser
from app.parsers.protocol import EnquiryParser
from app.persistence.models import (
    ProductIdentifier,
    ProductAttributeDefinition,
    CatalogueProduct,
    CatalogueVersion,
    Comparison,
    ComparisonCandidate,
    Enquiry,
    EnquiryItem,
    EnquiryRequirement,
    Supplier,
    SupplierImport,
    SupplierObservation,
    Quotation,
    WorkflowEvent,
    CatalogueKnowledgeLink,
    SupplierProduct,
)


class EnquiryDecisionService:
    def __init__(
        self,
        factory: sessionmaker[Session],
        clock: Clock,
        parser: EnquiryParser | None = None,
        pricing: PricingPolicy | None = None,
        research_queue=None,
    ) -> None:
        self.factory = factory
        self.clock = clock
        self.parser = parser or FixtureEnquiryParser()
        self.pricing = pricing or configured_pricing()
        self.research_queue = research_queue

    def process_fixture(self, source: dict[str, Any]) -> DecisionResult:
        return self.process_enquiry(source)

    def process_enquiry(self, source: dict[str, Any]) -> DecisionResult:
        return self.process_enquiries(source)[0]

    def process_enquiries(self, source: dict[str, Any]) -> list[DecisionResult]:
        request_id = (
            f"EMAIL-{source['email_id']}"
            if source.get("email_id")
            else source["request_id"]
        )
        with self.factory() as session:
            existing = session.scalar(
                select(Enquiry).where(Enquiry.request_id == request_id)
            )
            if existing is not None:
                items = session.scalars(
                    select(EnquiryItem)
                    .where(EnquiryItem.enquiry_id == existing.id)
                    .order_by(EnquiryItem.line_no)
                ).all()
                return [
                    self._existing_result(session, existing, item) for item in items
                ]
            version = session.scalar(
                select(CatalogueVersion).where(
                    CatalogueVersion.status == ImportStatus.COMPLETED,
                    CatalogueVersion.is_current.is_(True),
                )
            )
            if version is None:
                raise ValueError("no completed catalogue version")
            version_id = version.id
            parser_source = dict(source)
            context = self._catalogue_context(session, version_id, query_text=str(source.get("body") or ""))
            if getattr(self.parser, "requires_catalogue_context", False):
                parser_source["catalogue_context"] = context
        parse_many = getattr(self.parser, "parse_many", None)
        with request_model_usage(self.factory, self.clock, request_id):
            requirements_list = (
                parse_many(parser_source)
                if parse_many
                else [self.parser.parse(parser_source)]
            )
        if not requirements_list:
            raise ValueError("enquiry has no product requirements")
        requirements_list = [normalize_requirements(req, context) for req in requirements_list]
        now = self.clock.now()
        with self.factory.begin() as session:
            version = session.scalar(
                select(CatalogueVersion).where(
                    CatalogueVersion.id == version_id,
                    CatalogueVersion.status == ImportStatus.COMPLETED,
                    CatalogueVersion.is_current.is_(True),
                )
            )
            if version is None:
                raise ValueError("catalogue changed during email analysis; retry")
            enquiry = Enquiry(
                request_id=request_id,
                email_id=source.get("email_id"),
                customer_name=source.get("customer_name"),
                customer_email=source.get("from"),
                subject=source.get("subject"),
                original_text=source.get("body", ""),
                language=source.get("language"),
                status=EnquiryStatus.NEW,
                parser_type=self.parser.parser_type,
                parser_version=self.parser.parser_version,
                created_at=now,
                updated_at=now,
            )
            session.add(enquiry)
            session.flush()
            results = [
                self._evaluate_item(session, enquiry, version, req, line_no, now, context["attribute_keys"])
                for line_no, req in enumerate(requirements_list, 1)
            ]
            for result, req in zip(results, requirements_list):
                record = session.scalar(
                    select(EnquiryRequirement).where(
                        EnquiryRequirement.enquiry_item_id == result.enquiry_item_id
                    )
                )
                record.raw_extraction_json = {
                    **record.raw_extraction_json,
                    "requirements": req.model_dump(
                        mode="json", exclude={"raw_extraction"}
                    ),
                    "decision": result.model_dump(mode="json"),
                }
            statuses = {r.status for r in results}
            enquiry.status = (
                EnquiryStatus.OFFER_SELECTED
                if EnquiryStatus.OFFER_SELECTED in statuses
                else EnquiryStatus.NEEDS_CLARIFICATION
                if EnquiryStatus.NEEDS_CLARIFICATION in statuses
                else EnquiryStatus.NO_VALID_OFFER
            )
            return results

    def reevaluate(self, enquiry_id, *, revision, actor="SYSTEM"):
        if not revision or len(revision) > 200:
            raise ValueError("A bounded reevaluation revision is required")
        now = self.clock.now()
        with self.factory.begin() as session:
            enquiry = session.get(Enquiry, enquiry_id, with_for_update=True)
            if enquiry is None:
                raise ValueError("Enquiry not found")
            if session.scalar(select(Quotation.id).where(Quotation.enquiry_id == enquiry_id).limit(1)) is not None:
                raise ValueError("Quoted enquiries cannot be automatically reevaluated")
            if enquiry.status not in {EnquiryStatus.NEW, EnquiryStatus.NO_VALID_OFFER,
                    EnquiryStatus.NEEDS_CLARIFICATION, EnquiryStatus.OFFER_SELECTED,
                    EnquiryStatus.WAITING_OFFER_CONFIRMATION}:
                raise ValueError("Enquiry is no longer open for sourcing")
            previous = session.scalar(select(WorkflowEvent).where(WorkflowEvent.entity_type == "ENQUIRY",
                WorkflowEvent.entity_id == enquiry_id, WorkflowEvent.event_type == "KNOWLEDGE_REEVALUATED",
                WorkflowEvent.payload_json["revision"].astext == revision))
            if previous:
                return [DecisionResult.model_validate(row) for row in previous.payload_json["results"]]
            version = session.scalar(select(CatalogueVersion).where(CatalogueVersion.is_current.is_(True),
                CatalogueVersion.status == ImportStatus.COMPLETED))
            if version is None:
                raise ValueError("No completed catalogue version")
            items = session.scalars(select(EnquiryItem).where(EnquiryItem.enquiry_id == enquiry_id)
                .order_by(EnquiryItem.line_no)).all()
            if not items:
                raise ValueError("Enquiry has no items")
            context = self._catalogue_context(session, version.id)
            results = []
            for item in items:
                record = session.scalar(select(EnquiryRequirement).where(EnquiryRequirement.enquiry_item_id == item.id))
                if record is None or "requirements" not in record.raw_extraction_json:
                    raise ValueError("Persisted enquiry requirements are incomplete")
                requirements = RequirementSet.model_validate({**record.raw_extraction_json["requirements"],
                    "raw_extraction": record.raw_extraction_json})
                result = self._evaluate_item(session, enquiry, version, requirements, item.line_no, now,
                    context["attribute_keys"], item=item)
                record.raw_extraction_json = {**record.raw_extraction_json, "decision": result.model_dump(mode="json")}
                results.append(result)
            statuses = {row.status for row in results}
            enquiry.status = (EnquiryStatus.OFFER_SELECTED if EnquiryStatus.OFFER_SELECTED in statuses else
                EnquiryStatus.NEEDS_CLARIFICATION if EnquiryStatus.NEEDS_CLARIFICATION in statuses else EnquiryStatus.NO_VALID_OFFER)
            enquiry.updated_at = now
            session.add(WorkflowEvent(entity_type="ENQUIRY", entity_id=enquiry_id,
                event_type="KNOWLEDGE_REEVALUATED", payload_json={"revision": revision,
                    "results": [row.model_dump(mode="json") for row in results]},
                actor_type=actor, created_at=now))
            return results

    def _evaluate_item(self, session, enquiry, version, requirements, line_no, now, supported, *, item=None):
        requirements = normalize_requirements(requirements, {})
        new_item = item is None
        if new_item:
            item = EnquiryItem(enquiry_id=enquiry.id, line_no=line_no, request_type=requirements.request_type,
                quantity=requirements.quantity, exact_sku=requirements.exact_sku, status=EnquiryStatus.NEW, created_at=now)
            session.add(item)
            session.flush()
        missing = missing_requirement_fields(requirements)
        if new_item:
            session.add(self._requirement_record(item.id, requirements, missing))
        if missing:
            item.status = EnquiryStatus.NEEDS_CLARIFICATION
            return DecisionResult(
                enquiry_id=enquiry.id,
                enquiry_item_id=item.id,
                status=EnquiryStatus.NEEDS_CLARIFICATION,
                explanation=self._clarification_explanation(requirements, missing),
            )

        evaluation_started = perf_counter()
        products = self._query_catalogue(session, version.id, requirements)
        record = session.scalar(
            select(EnquiryRequirement).where(
                EnquiryRequirement.enquiry_item_id == item.id
            )
        )
        from app.domain.web_offer_evidence import digest
        basis = digest(requirements.model_dump(mode='json', exclude={'raw_extraction', 'preferences'}))
        if record.raw_extraction_json.get('comparison_requirements_hash') not in {None, basis}:
            from app.persistence.models import WebSupplierOffer
            record.raw_extraction_json = {key: value for key, value in record.raw_extraction_json.items()
                if key != 'supplier_search'}
            for offer in session.scalars(select(WebSupplierOffer).where(
                    WebSupplierOffer.enquiry_item_id == item.id, WebSupplierOffer.is_current.is_(True))):
                offer.is_current = False
        record.raw_extraction_json = {
            **record.raw_extraction_json,
            "database_product_count": len(products),
            "requirements": requirements.model_dump(mode='json', exclude={'raw_extraction'}),
        }
        record.extra_constraints_json = requirements.extra_constraints
        record.brand = requirements.brand
        from app.services.requirement_plan import requirement_plan
        record.raw_extraction_json = {**record.raw_extraction_json,
            "requirement_plan": requirement_plan(requirements, enquiry.original_text)}
        from app.services.supplier_catalogue import supplier_offers
        from app.services.knowledge_rollout import mode_for, selection_snapshot
        categories = {product.category for product in products}
        mode = mode_for(requirements.category or (next(iter(categories)) if len(categories) == 1 else None))
        from app.services.supplier_retrieval import expand_supplier_retrieval
        retrieval = {"status": "DISABLED", "added_ids": [], "channels": []}
        if mode == "active":
            products, retrieval = expand_supplier_retrieval(session, version.id, requirements, products)
        record.raw_extraction_json = {**record.raw_extraction_json, "supplier_retrieval": retrieval}
        def evaluate(use_knowledge, pool=None):
            pool = products if pool is None else pool
            return select_offer(
                requirements,
                self._catalogue_offers(session, pool, use_knowledge=use_knowledge),
                supplier_offers(session, pool, exact_sku=requirements.exact_sku,
                    include_unmapped=requirements.request_type.value != "EXACT_SKU", use_knowledge=use_knowledge),
                now,
                pricing=self.pricing,
            )
        result = evaluate(mode == "active")
        from app.services.supplier_second_pass import second_pass
        products, result, second_pass_audit = second_pass(session, version.id, requirements,
            products, result, lambda pool: evaluate(True, pool), enabled=mode == "active")
        record.raw_extraction_json = {**record.raw_extraction_json,
            "database_product_count": len(products), "supplier_second_pass": second_pass_audit}
        from app.services.search_metrics import specification_outcomes
        record.raw_extraction_json = {**record.raw_extraction_json,
            "supplier_specification_outcomes": specification_outcomes(result.candidates),
            "catalogue_only_sku": result.catalogue_only_sku}
        rollout = {"mode": mode}
        if mode == "shadow":
            rollout.update(baseline=selection_snapshot(result), enhanced=selection_snapshot(evaluate(True)))
            rollout["changed"] = rollout["baseline"] != rollout["enhanced"]
        record.raw_extraction_json = {**record.raw_extraction_json, "supplier_knowledge_rollout": rollout}
        if mode != "active":
            record.raw_extraction_json = {**record.raw_extraction_json,
                "supplier_knowledge_research": {"job_ids": [], "product_count": 0, "identity_review_count": 0}}
        record.raw_extraction_json = {**record.raw_extraction_json, "supplier_candidate_count": len(result.candidates),
            "unmapped_supplier_count": sum(row.catalogue_product_id is None for row in result.candidates)}
        if self.research_queue is not None and mode == "active":
            from app.services.research_queue import enqueue_candidate_gaps
            coverage = enqueue_candidate_gaps(session, self.research_queue, result.candidates)
            recovered_jobs = record.raw_extraction_json.get("supplier_recovery", {}).get("research_job_ids", [])
            coverage["job_ids"] = sorted(set(coverage["job_ids"]) | set(recovered_jobs))
            previous_coverage = record.raw_extraction_json.get("supplier_knowledge_research", {})
            if previous_coverage.get("wait_until"):
                coverage["wait_until"] = previous_coverage["wait_until"]
            if result.status == EnquiryStatus.NO_VALID_OFFER:
                from app.services.research_queue import schedule_research_deadline
                coverage = schedule_research_deadline(session, self.research_queue, coverage,
                    previous_coverage,
                    enquiry_id=enquiry.id, item_id=item.id, now=now)
            record.raw_extraction_json = {**record.raw_extraction_json, "supplier_knowledge_research": coverage}
        reused = self._reuse_comparison(session, item, record, version, requirements, result, now) if not new_item else None
        from app.domain.web_offer_evidence import digest
        record.raw_extraction_json = {**record.raw_extraction_json, "comparison_requirements_hash":
            digest(requirements.model_dump(mode="json", exclude={"raw_extraction", "preferences"}))}
        comparison = reused or Comparison(
            enquiry_item_id=item.id,
            catalogue_version_id=version.id,
            evaluation_time=now,
            status=result.status,
            started_at=now,
            completed_at=now,
            created_at=now,
        )
        session.add(comparison)
        session.flush()
        from app.services.search_metrics import supplier_search_metrics
        session.add(WorkflowEvent(entity_type="COMPARISON", entity_id=comparison.id,
            event_type="SUPPLIER_SEARCH_METRICS", payload_json={**supplier_search_metrics(result.candidates,
                catalogue_count=len(products), mode=mode, elapsed_ms=(perf_counter() - evaluation_started) * 1000),
                "second_pass": second_pass_audit},
            actor_type="SYSTEM", created_at=now))
        if mode == "shadow":
            session.add(WorkflowEvent(entity_type="COMPARISON", entity_id=comparison.id,
                event_type="SUPPLIER_KNOWLEDGE_SHADOW", payload_json={**rollout,
                    "catalogue_version_id": version.id}, actor_type="SYSTEM", created_at=now))
        if reused is not None:
            return self._existing_result(session, enquiry, item)
        selected_record = None
        for candidate in result.candidates:
            record = ComparisonCandidate(comparison_id=comparison.id, **self._candidate_values(candidate, now))
            session.add(record)
            if (
                candidate.is_selected
                and result.selected is not None
                and candidate.supplier_observation_id
                == result.selected.supplier_observation_id
            ):
                selected_record = record
        session.flush()
        if selected_record is not None:
            comparison.selected_candidate_id = selected_record.id
        item.status = result.status
        if result.selected is None:
            return DecisionResult(
                enquiry_id=enquiry.id,
                enquiry_item_id=item.id,
                comparison_id=comparison.id,
                status=result.status,
                explanation=result.explanation,
            )
        allocations = []
        total_cost = 0
        for candidate in result.allocations:
            supplier_code = session.scalar(
                select(Supplier.code).where(Supplier.id == candidate.supplier_id)
            )
            allocations.append(
                SupplierAllocation(
                    supplier_observation_id=candidate.supplier_observation_id,
                    supplier_id=candidate.supplier_id,
                    supplier_code=supplier_code,
                    sku_normalized=candidate.sku_normalized,
                    quantity=candidate.allocated_quantity,
                    unit_cost_thb=candidate.unit_cost_thb,
                )
            )
            total_cost += candidate.unit_cost_thb * candidate.allocated_quantity
        weighted_cost = total_cost / requirements.quantity
        price = self.pricing.calculate(weighted_cost, requirements.quantity)
        single_source = len(allocations) == 1
        return DecisionResult(
            enquiry_id=enquiry.id,
            enquiry_item_id=item.id,
            comparison_id=comparison.id,
            status=result.status,
            sku_normalized=result.selected.sku_normalized,
            supplier_code=allocations[0].supplier_code if single_source else None,
            supplier_cost=weighted_cost if single_source else None,
            unit_selling_price=price.unit_selling_price,
            line_total=price.line_total,
            allocations=allocations,
            explanation=result.explanation,
        )

    @staticmethod
    def _candidate_values(candidate, now):
        fields = {key: getattr(candidate, key) for key in ("catalogue_product_id", "supplier_observation_id",
            "sku_normalized", "supplier_id", "unit_cost_thb", "stock_qty", "source_timestamp", "age_seconds",
            "is_eligible", "is_selected", "allocated_quantity", "rank_order")}
        return {**fields, "created_at": now, "rejection_codes_json": [code.value for code in candidate.rejection_codes],
            "validation_details_json": candidate.model_dump(mode="json", include={"validation_details"})["validation_details"]}

    def _reuse_comparison(self, session, item, requirement, version, requirements, result, now):
        from app.domain.web_offer_evidence import digest
        basis = digest(requirements.model_dump(mode="json", exclude={"raw_extraction", "preferences"}))
        previous = session.scalar(select(Comparison).where(Comparison.enquiry_item_id == item.id)
            .order_by(Comparison.id.desc()).limit(1))
        if (previous is None or previous.catalogue_version_id != version.id or previous.status != result.status
                or requirement.raw_extraction_json.get("comparison_requirements_hash") != basis):
            return None
        old = session.scalars(select(ComparisonCandidate).where(ComparisonCandidate.comparison_id == previous.id)).all()
        def identity(row):
            return row.catalogue_product_id, row.supplier_observation_id, row.supplier_id, row.sku_normalized
        stored = {identity(row): row for row in old}
        fresh = {identity(row): row for row in result.candidates}
        eligible = {key for key, row in stored.items() if row.is_eligible}
        if eligible != {key for key, row in fresh.items() if row.is_eligible} or len(stored) != len(old) or len(fresh) != len(result.candidates):
            return None
        fields = ("unit_cost_thb", "stock_qty", "source_timestamp")
        if any(any(getattr(stored[key], field) != getattr(fresh[key], field) for field in fields) for key in eligible):
            return None
        decision = requirement.raw_extraction_json.get("decision")
        if not decision or decision.get("comparison_id") != previous.id:
            return None
        if decision.get("unit_selling_price") is not None:
            from decimal import Decimal
            allocations = decision.get("allocations", [])
            if sum(row["quantity"] for row in allocations) != requirements.quantity:
                return None
            cost = sum(Decimal(str(row["unit_cost_thb"])) * row["quantity"] for row in allocations) / requirements.quantity
            price = self.pricing.calculate(cost, requirements.quantity)
            if price.unit_selling_price != Decimal(decision["unit_selling_price"]) or price.line_total != Decimal(decision["line_total"]):
                return None
        for key, row in fresh.items():
            values = self._candidate_values(row, now)
            if key in stored:
                # Keep the operator's selection and the IDs already present in Telegram buttons.
                for field, value in values.items():
                    if field not in {"is_selected", "allocated_quantity", "created_at"}:
                        setattr(stored[key], field, value)
            else:
                session.add(ComparisonCandidate(comparison_id=previous.id, **values))
        for key in stored.keys() - fresh.keys():
            session.delete(stored[key])
        previous.evaluation_time = previous.completed_at = now
        return previous

    def _existing_result(
        self, session: Session, enquiry: Enquiry, item=None
    ) -> DecisionResult:
        if item is None:
            item = session.scalar(
                select(EnquiryItem).where(EnquiryItem.enquiry_id == enquiry.id)
            )
        if item is None:
            raise ValueError("persisted enquiry is incomplete")
        record = session.scalar(
            select(EnquiryRequirement).where(
                EnquiryRequirement.enquiry_item_id == item.id
            )
        )
        if record and record.raw_extraction_json.get("decision"):
            return DecisionResult.model_validate(record.raw_extraction_json["decision"])
        comparison = session.scalar(
            select(Comparison)
            .where(Comparison.enquiry_item_id == item.id)
            .order_by(Comparison.id.desc())
        )
        if comparison is None or comparison.selected_candidate_id is None:
            return DecisionResult(
                enquiry_id=enquiry.id,
                enquiry_item_id=item.id,
                comparison_id=comparison.id if comparison else None,
                status=item.status,
                explanation="Existing persisted decision",
            )
        candidate = session.get(ComparisonCandidate, comparison.selected_candidate_id)
        supplier_code = session.scalar(
            select(Supplier.code).where(Supplier.id == candidate.supplier_id)
        )
        price = self.pricing.calculate(candidate.unit_cost_thb, item.quantity)
        return DecisionResult(
            enquiry_id=enquiry.id,
            enquiry_item_id=item.id,
            comparison_id=comparison.id,
            status=item.status,
            sku_normalized=candidate.sku_normalized,
            supplier_code=supplier_code,
            supplier_cost=candidate.unit_cost_thb,
            unit_selling_price=price.unit_selling_price,
            line_total=price.line_total,
            explanation="Existing persisted decision",
        )

    @staticmethod
    def _clarification_explanation(
        requirements: RequirementSet, missing: list[str]
    ) -> str:
        questions = requirements.raw_extraction.get("clarification_questions")
        explanations = []
        if isinstance(questions, list) and questions:
            explanations.append(
                "Please clarify: "
                + "; ".join(str(question) for question in questions[:6])
            )
        if explanations:
            return "\n".join(explanations)
        return f"Missing mandatory requirements: {', '.join(missing)}"

    @staticmethod
    def _query_catalogue(
        session: Session, version_id: int, requirements: RequirementSet
    ) -> list[CatalogueProduct]:
        filters = [CatalogueProduct.catalogue_version_id == version_id]
        if requirements.request_type.value == "EXACT_SKU":
            if requirements.exact_sku:
                requested_identifier = normalize_sku(requirements.exact_sku)
                primary = session.scalars(select(CatalogueProduct).where(*filters,
                    CatalogueProduct.sku_normalized == requested_identifier)).all()
                if primary:
                    return primary
                filters.append(
                    or_(
                        CatalogueProduct.sku_normalized == requested_identifier,
                        func.upper(func.trim(CatalogueProduct.manufacturer_part_number))
                        == requested_identifier,
                        CatalogueProduct.id.in_(select(ProductIdentifier.catalogue_product_id).where(
                            ProductIdentifier.identifier_normalized == requested_identifier)),
                        CatalogueProduct.id.in_(select(CatalogueKnowledgeLink.catalogue_product_id)
                            .join(SupplierProduct, SupplierProduct.product_id == CatalogueKnowledgeLink.product_id)
                            .where(SupplierProduct.mapping_status == "MATCHED",
                                   SupplierProduct.sku_normalized == requested_identifier)),
                    )
                )
        else:
            filters.append(CatalogueProduct.lifecycle == "Active")
            for column, value in (
                (CatalogueProduct.category, requirements.category),
                (CatalogueProduct.brand, requirements.brand),
            ):
                if value:
                    if column is CatalogueProduct.category:
                        filters.append(or_(column.is_(None),
                            func.lower(func.regexp_replace(func.trim(column), r"\s+", " ", "g")).in_(category_retrieval_keys(value))))
                        continue
                    filters.append(
                        or_(column.is_(None),
                            func.lower(func.regexp_replace(func.trim(column), r"\s+", " ", "g")) == " ".join(value.split()).lower())
                    )
            # Specification evidence is evaluated after retrieval, including missing/conflicting knowledge.
        return session.scalars(select(CatalogueProduct).where(*filters)).all()

    @staticmethod
    def _catalogue_context(session: Session, version_id: int, *, query_text="") -> dict[str, Any]:
        context = {}
        for name, column in (
            ("categories", CatalogueProduct.category),
            ("cpu_families", CatalogueProduct.cpu_family),
            ("brands", CatalogueProduct.brand),
            ("os_editions", CatalogueProduct.os_edition),
        ):
            values = session.scalars(
                select(column)
                .where(
                    CatalogueProduct.catalogue_version_id == version_id,
                    CatalogueProduct.lifecycle == "Active",
                    column.is_not(None),
                )
                .distinct()
                .order_by(column)
            ).all()
            context[name] = values
        from app.parsers.catalogue_context import mentions_reference, reference_terms
        query = query_text.casefold()
        terms = reference_terms(query_text)
        codes = {term.upper() for term in terms if len(term) >= 3}
        aliases = {}
        if codes:
            # Forwarded requests can contain thousands of tokens; use one array parameter.
            mentioned_codes = any_(bindparam("mentioned_codes", sorted(codes), type_=ARRAY(String)))
            identifier_rows = select(ProductIdentifier.catalogue_product_id, ProductIdentifier.identifier_normalized).where(
                ProductIdentifier.identifier_normalized == mentioned_codes)
            supplier_rows = select(CatalogueKnowledgeLink.catalogue_product_id, SupplierProduct.sku_normalized).join(
                SupplierProduct, SupplierProduct.product_id == CatalogueKnowledgeLink.product_id).join(
                SupplierObservation, SupplierObservation.id == SupplierProduct.latest_observation_id).join(
                SupplierImport, SupplierImport.id == SupplierObservation.supplier_import_id).join(
                Supplier, Supplier.id == SupplierProduct.supplier_id).where(
                    SupplierImport.is_current.is_(True), Supplier.is_active.is_(True),
                    SupplierProduct.mapping_status == "MATCHED", SupplierProduct.sku_normalized == mentioned_codes)
            for product_id, identifier in session.execute(identifier_rows.union(supplier_rows)):
                if mentions_reference(query, identifier):
                    aliases.setdefault(product_id, []).append(identifier)
        reference_query = select(CatalogueProduct.id, CatalogueProduct.sku_normalized,
            CatalogueProduct.manufacturer_part_number, CatalogueProduct.model, CatalogueProduct.product_name,
            CatalogueProduct.brand, CatalogueProduct.category).where(CatalogueProduct.catalogue_version_id == version_id,
            CatalogueProduct.lifecycle == "Active").order_by(CatalogueProduct.sku_normalized)
        references = session.execute(reference_query if query else reference_query.limit(100)).all()
        def referenced(row):
            return row.id in aliases or any(value and len(value.strip()) >= 3 and mentions_reference(query, value)
                for value in (row.sku_normalized, row.manufacturer_part_number, row.model))
        if query:
            references.sort(key=lambda row: not referenced(row))
        context["product_references"] = [
            {**{key: value for key, value in row._mapping.items() if key != "id" and value},
             **({"matched_aliases": sorted(aliases[row.id])} if row.id in aliases else {})}
            for row in references[:100]]
        products = session.execute(
            select(CatalogueProduct.attributes_json, CatalogueProduct.model).where(
                CatalogueProduct.catalogue_version_id == version_id,
                CatalogueProduct.lifecycle == "Active",
            )
        ).all()
        values = {}
        normalized_keys = {}
        for attributes, model in products:
            for name, value in {"model": model, **attributes}.items():
                if name not in normalized_keys:
                    normalized_keys[name] = attribute_key(name)
                key = normalized_keys[name]
                options = values.setdefault(key, set())
                if value is not None:
                    options.add(str(value))
        context["attribute_keys"] = sorted(values)
        context["attribute_values"] = {key: sorted(options)[:50] for key, options in values.items()}
        definitions = session.scalars(select(ProductAttributeDefinition).where(
            ProductAttributeDefinition.key.in_(context['attribute_keys']))).all()
        context['attribute_definitions'] = {row.key: {'value_type': row.value_type,
            'unit': row.canonical_unit, 'label_en': row.label_en, 'label_th': row.label_th} for row in definitions}
        return context

    @staticmethod
    def _requirement_record(
        item_id: int, requirements: RequirementSet, missing: list[str]
    ) -> EnquiryRequirement:
        return EnquiryRequirement(
            enquiry_item_id=item_id,
            category=requirements.category,
            installed_ram_gb_min=requirements.installed_ram_gb_min,
            ssd_gb_min=requirements.ssd_gb_min,
            os_edition=requirements.os_edition,
            included_warranty_years_min=requirements.included_warranty_years_min,
            cpu_family=requirements.cpu_family,
            brand=requirements.brand,
            screen_size_inches=requirements.screen_size_inches,
            budget=requirements.budget,
            extra_constraints_json=requirements.extra_constraints,
            missing_fields_json=missing,
            raw_extraction_json=requirements.raw_extraction,
        )

    @staticmethod
    def _catalogue_offers(session, products, *, use_knowledge=None):
        from app.persistence.models import CatalogueKnowledgeLink
        from app.services.product_knowledge import ProductKnowledgeService
        from app.services.knowledge_matching import apply_knowledge
        from app.services.knowledge_rollout import mode_for
        enabled = {row.id for row in products if use_knowledge is True or
                   (use_knowledge is None and mode_for(row.category) == "active")}
        if not enabled:
            return [EnquiryDecisionService._catalogue_offer(row) for row in products]
        links = dict(session.execute(select(CatalogueKnowledgeLink.catalogue_product_id,
            CatalogueKnowledgeLink.product_id).where(
            CatalogueKnowledgeLink.catalogue_product_id.in_([product.id for product in products]))).all())
        facts = ProductKnowledgeService.facts_many(session, list(set(links.values()))) if links else {}
        aliases = {}
        for identity, sku in session.execute(select(SupplierProduct.product_id, SupplierProduct.sku_normalized).where(
                SupplierProduct.product_id.in_(set(links.values())), SupplierProduct.mapping_status == "MATCHED")):
            aliases.setdefault(identity, set()).add(sku)
        offers = []
        for product in products:
            if product.id not in enabled:
                offers.append(EnquiryDecisionService._catalogue_offer(product))
                continue
            offer = apply_knowledge(EnquiryDecisionService._catalogue_offer(product), facts.get(links.get(product.id), {}))
            offer.identifier_aliases = sorted(set(offer.identifier_aliases) | aliases.get(links.get(product.id), set()))
            offers.append(offer)
        return offers

    @staticmethod
    def _catalogue_offer(product: CatalogueProduct) -> CatalogueOffer:
        return CatalogueOffer(
            extraction_status=product.extraction_status,
            id=product.id,
            sku_normalized=product.sku_normalized,
            product_name=product.product_name,
            manufacturer_part_number=product.manufacturer_part_number,
            brand=product.brand,
            category=product.category,
            cpu_family=product.cpu_family,
            installed_ram_gb=product.installed_ram_gb,
            max_ram_gb=product.max_ram_gb,
            ssd_gb=product.ssd_gb,
            os_edition=product.os_edition,
            included_warranty_years=product.included_warranty_years,
            screen_size_inches=product.screen_size_inches,
            lifecycle=product.lifecycle,
            attributes={"model": product.model, **product.attributes_json},
            attribute_units=product.attribute_units_json,
            identifier_aliases=[row.identifier_normalized for row in product.identifiers],
        )

    @staticmethod
    def _supplier_offer(
        observation: SupplierObservation,
        conflict_keys: set[tuple[int, str, object]],
    ) -> SupplierOffer:
        key = (
            observation.supplier_id,
            observation.sku_normalized,
            observation.source_timestamp,
        )
        return SupplierOffer(
            id=observation.id,
            supplier_id=observation.supplier_id,
            sku_normalized=observation.sku_normalized,
            unit_cost_thb=observation.unit_cost_thb,
            stock_qty=observation.stock_qty,
            currency_normalized=observation.currency_normalized,
            source_timestamp=observation.source_timestamp,
            is_valid=observation.is_valid,
            validation_codes=observation.validation_codes_json,
            has_open_conflict=key in conflict_keys,
        )
