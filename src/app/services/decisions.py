from __future__ import annotations

from typing import Any
from time import perf_counter

from sqlalchemy import func, or_, select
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
            previous = session.scalar(select(WorkflowEvent).where(WorkflowEvent.entity_type == "ENQUIRY",
                WorkflowEvent.entity_id == enquiry_id, WorkflowEvent.event_type == "KNOWLEDGE_REEVALUATED",
                WorkflowEvent.payload_json["revision"].astext == revision))
            if previous:
                return [DecisionResult.model_validate(row) for row in previous.payload_json["results"]]
            if session.scalar(select(Quotation.id).where(Quotation.enquiry_id == enquiry_id).limit(1)) is not None:
                raise ValueError("Quoted enquiries cannot be automatically reevaluated")
            if enquiry.status not in {EnquiryStatus.NEW, EnquiryStatus.NO_VALID_OFFER,
                    EnquiryStatus.NEEDS_CLARIFICATION, EnquiryStatus.OFFER_SELECTED,
                    EnquiryStatus.WAITING_OFFER_CONFIRMATION}:
                raise ValueError("Enquiry is no longer open for sourcing")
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
        record.raw_extraction_json = {
            **record.raw_extraction_json,
            "database_product_count": len(products),
        }
        from app.services.supplier_catalogue import supplier_offers
        from app.services.knowledge_rollout import mode_for, selection_snapshot
        categories = {product.category for product in products}
        mode = mode_for(requirements.category or (next(iter(categories)) if len(categories) == 1 else None))
        def evaluate(use_knowledge):
            return select_offer(
                requirements,
                self._catalogue_offers(session, products, use_knowledge=use_knowledge),
                supplier_offers(session, products, exact_sku=requirements.exact_sku,
                    include_unmapped=requirements.request_type.value != "EXACT_SKU", use_knowledge=use_knowledge),
                now,
                pricing=self.pricing,
            )
        result = evaluate(mode == "active")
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
            previous_coverage = record.raw_extraction_json.get("supplier_knowledge_research", {})
            if previous_coverage.get("wait_until"):
                coverage["wait_until"] = previous_coverage["wait_until"]
            if result.status == EnquiryStatus.NO_VALID_OFFER:
                from app.services.research_queue import schedule_research_deadline
                coverage = schedule_research_deadline(session, self.research_queue, coverage,
                    previous_coverage,
                    enquiry_id=enquiry.id, item_id=item.id, now=now)
            record.raw_extraction_json = {**record.raw_extraction_json, "supplier_knowledge_research": coverage}
        comparison = Comparison(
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
            event_type="SUPPLIER_SEARCH_METRICS", payload_json=supplier_search_metrics(result.candidates,
                catalogue_count=len(products), mode=mode, elapsed_ms=(perf_counter() - evaluation_started) * 1000),
            actor_type="SYSTEM", created_at=now))
        if mode == "shadow":
            session.add(WorkflowEvent(entity_type="COMPARISON", entity_id=comparison.id,
                event_type="SUPPLIER_KNOWLEDGE_SHADOW", payload_json={**rollout,
                    "catalogue_version_id": version.id}, actor_type="SYSTEM", created_at=now))
        selected_record = None
        for candidate in result.candidates:
            record = ComparisonCandidate(
                comparison_id=comparison.id,
                catalogue_product_id=candidate.catalogue_product_id,
                supplier_observation_id=candidate.supplier_observation_id,
                sku_normalized=candidate.sku_normalized,
                supplier_id=candidate.supplier_id,
                unit_cost_thb=candidate.unit_cost_thb,
                stock_qty=candidate.stock_qty,
                source_timestamp=candidate.source_timestamp,
                age_seconds=candidate.age_seconds,
                is_eligible=candidate.is_eligible,
                is_selected=candidate.is_selected,
                allocated_quantity=candidate.allocated_quantity,
                rejection_codes_json=[code.value for code in candidate.rejection_codes],
                validation_details_json=candidate.model_dump(mode="json", include={"validation_details"})["validation_details"],
                rank_order=candidate.rank_order,
                created_at=now,
            )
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
        references = session.execute(
            select(
                CatalogueProduct.sku_normalized,
                CatalogueProduct.manufacturer_part_number,
                CatalogueProduct.model,
                CatalogueProduct.product_name,
                CatalogueProduct.brand,
                CatalogueProduct.category,
            )
            .where(
                CatalogueProduct.catalogue_version_id == version_id,
                CatalogueProduct.lifecycle == "Active",
            )
            .order_by(CatalogueProduct.sku_normalized)
        ).all()
        if query_text:
            import re
            def mentioned(row):
                return any(value and len(value.strip()) >= 3 and re.search(
                    r"(?<![\w./#-])" + re.escape(value.strip()) + r"(?![\w/#-]|\.[\w])",
                    query_text, re.IGNORECASE) for value in (row.sku_normalized,
                        row.manufacturer_part_number, row.model))
            references = sorted(references, key=lambda row: not mentioned(row))
        references = references[:100]
        context["product_references"] = [
            {
                key: value
                for key, value in row._mapping.items()
                if value is not None and value != ""
            }
            for row in references
        ]
        products = session.execute(
            select(CatalogueProduct.attributes_json, CatalogueProduct.model).where(
                CatalogueProduct.catalogue_version_id == version_id,
                CatalogueProduct.lifecycle == "Active",
            )
        ).all()
        values = {}
        for attributes, model in products:
            for name, value in {"model": model, **attributes}.items():
                key = attribute_key(name)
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
