"""Durable discovery and captured-document analysis for supplier product knowledge."""
from time import perf_counter
from uuid import uuid4

from sqlalchemy import select, text

from app.persistence.models import Job, KnowledgeProduct, WorkflowEvent
from app.services.jobs import DomainJobError, InfrastructureJobError
from app.services.research_queue import enqueue_product, research_key
from app.parsers.model_usage import collect_model_usage


class ProductResearchJobs:
    def __init__(self, factory, clock, queue, discovery, knowledge, analyser, verifier=None):
        self.factory, self.clock, self.queue = factory, clock, queue
        self.discovery, self.knowledge, self.analyser = discovery, knowledge, analyser
        self.verifier = verifier

    def schedule(self, product_id, *, requested_keys=(), revision="v1"):
        with self.factory.begin() as session:
            product = session.get(KnowledgeProduct, product_id)
            if product is None:
                raise ValueError("Unknown knowledge product")
            job = enqueue_product(session, self.queue, product, requested_keys=requested_keys, revision=revision)
            if job is None:
                raise ValueError("Product knowledge research is disabled for this category")
            return job.id

    def record(self, session, product_id, event_type, payload):
        session.add(WorkflowEvent(entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id,
            event_type=event_type, payload_json=payload, actor_type="SYSTEM", created_at=self.clock.now()))

    def discover(self, payload):
        try:
            return self._discover(payload)
        except (DomainJobError, InfrastructureJobError):
            raise
        except Exception as exc:
            raise InfrastructureJobError("Product document discovery interrupted") from exc

    def _search(self, payload, query):
        started, result = perf_counter(), None
        try:
            result = self.discovery.search(query, limit=8)
            return result
        finally:
            duration_ms = round((perf_counter() - started) * 1000, 3)
            data = result if isinstance(result, dict) else {}
            with self.factory.begin() as session:
                self.record(session, int(payload['product_id']), 'RESEARCH_DISCOVERY_USAGE', {
                    'run_key': payload.get('run_key'), 'execution_id': uuid4().hex,
                    'query': query, 'provider': data.get('search_provider', 'unknown'),
                    'duration_ms': duration_ms,
                    'status': 'completed' if result is not None and not data.get('error_code') else 'failed',
                    'error_code': data.get('error_code'),
                    'result_count': len(data['results']) if isinstance(data.get('results'), list) else None,
                    'billed_cost': None, 'cost_status': 'not_reported'})

    def _discover(self, payload):
        product_id = int(payload["product_id"])
        with self.factory() as session:
            product = session.get(KnowledgeProduct, product_id)
            if product is None:
                raise DomainJobError("Unknown knowledge product")
            from app.services.knowledge_rollout import research_mode_for
            if research_mode_for(product.category) == "off":
                raise DomainJobError("Product knowledge research is disabled for this category")
            identifier = product.manufacturer_part_number or product.model
            model = product.model
            brand = product.brand or ""
        if not identifier:
            with self.factory.begin() as session:
                self.record(session, product_id, "RESEARCH_IDENTITY_REQUIRED", payload)
            return
        from app.services.document_search import cached_product_documents
        from app.services.product_knowledge import ProductKnowledgeService

        if payload.get("research_phase") == "web_fallback":
            with self.factory() as session:
                facts = ProductKnowledgeService.facts(session, product_id)
                cache_ids = payload.get("cached_job_ids", [])
                cached_jobs = session.scalars(select(Job).where(Job.id.in_(cache_ids),
                    Job.entity_id == product_id, Job.job_type == "ANALYSE_PRODUCT_DOCUMENT",
                    Job.payload_json["run_key"].astext == payload["run_key"])).all()
                cache_complete = bool(cache_ids) and len(cached_jobs) == len(cache_ids) and all(
                    job.status == "SUCCEEDED" for job in cached_jobs)
            requested = payload.get("requested_keys", [])
            if cache_complete and requested and all(facts.get(key, {}).get("status") == "verified" for key in requested):
                with self.factory.begin() as session:
                    self.record(session, product_id, "RESEARCH_CACHE_SATISFIED", payload)
                return
        else:
            with self.factory.begin() as session:
                cached = cached_product_documents(session, product)
                if cached["rows"]:
                    jobs = []
                    for row in cached["rows"]:
                        job = self.queue.enqueue_in_session(session, "ANALYSE_PRODUCT_DOCUMENT",
                            {**payload, "url": row["source_url"], "cached_version_id": row["version_id"]},
                            entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id,
                            dedupe_key="product-cached-document:" + research_key(payload["run_key"], row["version_id"]))
                        jobs.append(job.id)
                    self.queue.enqueue_in_session(session, "DISCOVER_PRODUCT_DOCUMENTS",
                        {**payload, "research_phase": "web_fallback", "cached_job_ids": jobs},
                        entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id,
                        dedupe_key="product-research-fallback:" + payload["run_key"])
                    self.record(session, product_id, "RESEARCH_CACHE_DISCOVERED", {**payload,
                        "documents": cached["rows"], "has_more": cached["has_more"], "job_ids": jobs})
                    return
        queries = [f'{brand} "{identifier}" datasheet specifications']
        if model and ' '.join(model.split()).casefold() != ' '.join(identifier.split()).casefold():
            queries.append(f'{brand} "{model}" datasheet specifications')
        attempted = []
        for query in queries:
            attempted.append(query)
            result = self._search(payload, query)
            code = result.get("error_code")
            if code:
                if code in {"SERPER_NOT_CONFIGURED", "SERPER_AUTH_FAILED", "SERPER_QUOTA_EXHAUSTED"}:
                    raise DomainJobError(code)
                raise InfrastructureJobError(code)
            if result['results']:
                break
        with self.factory.begin() as session:
            for entry in result["results"]:
                url = entry["url"]
                self.queue.enqueue_in_session(session, "ANALYSE_PRODUCT_DOCUMENT",
                    {**payload, "url": url}, entity_type="KNOWLEDGE_PRODUCT", entity_id=product_id,
                    dedupe_key="product-document:" + research_key(payload["run_key"], url))
            self.record(session, product_id, "RESEARCH_DISCOVERED" if result["results"] else "RESEARCH_NO_DOCUMENTS",
                {**payload, "query": query, "queries_attempted": attempted,
                    "urls": [row["url"] for row in result["results"]]})

    def analyse(self, payload):
        return self.run_claimed(payload, lambda: None)

    def run_claimed(self, payload, check_active):
        try:
            with collect_model_usage() as executions:
                try:
                    return self._analyse(payload, check_active)
                finally:
                    if executions:
                        with self.factory.begin() as session:
                            self.record(session, int(payload['product_id']), 'RESEARCH_MODEL_USAGE', {
                                'run_key': payload.get('run_key'), 'url': payload.get('url'),
                                'executions': executions})
        except (DomainJobError, InfrastructureJobError):
            raise
        except Exception as exc:
            raise InfrastructureJobError("Product document analysis interrupted") from exc

    def _analyse(self, payload, check_active):
        product_id = int(payload["product_id"])
        from app.services.knowledge_rollout import research_mode_for
        with self.factory() as session:
            product = session.get(KnowledgeProduct, product_id)
            if product is None or research_mode_for(product.category) == "off":
                raise DomainJobError("Product knowledge research is disabled or product is missing")
        lock_key = "product-document:" + research_key(product_id, payload["url"])
        engine = self.factory.kw["bind"]
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            acquired = connection.scalar(text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"),
                                         {"key": lock_key})
            if not acquired:
                raise InfrastructureJobError("Product document analysis is already running")
            try:
                check_active()
                version_id = (self.knowledge.cached_document_version(payload["cached_version_id"], payload["url"])
                    if payload.get("cached_version_id") is not None else self.knowledge.capture_document(payload["url"]))
                extraction_key = research_key(product_id, version_id, payload["requested_keys"], "extractor-v3")
                analysis_key = research_key(extraction_key, self.verifier.revision) if self.verifier else extraction_key
                with self.factory() as session:
                    existing = session.scalar(select(WorkflowEvent.id).where(
                        WorkflowEvent.entity_type == "KNOWLEDGE_PRODUCT", WorkflowEvent.entity_id == product_id,
                        WorkflowEvent.event_type == "RESEARCH_DOCUMENT_ANALYSED",
                        WorkflowEvent.payload_json["analysis_key"].astext == analysis_key))
                if existing:
                    return
                check_active()
                with self.factory() as session:
                    extracted = session.scalar(select(WorkflowEvent).where(
                        WorkflowEvent.entity_type == "KNOWLEDGE_PRODUCT", WorkflowEvent.entity_id == product_id,
                        WorkflowEvent.event_type == "RESEARCH_DOCUMENT_EXTRACTED",
                        WorkflowEvent.payload_json["extraction_key"].astext == extraction_key))
                if extracted:
                    result = {key: extracted.payload_json[key] for key in ("assertion_ids", "unresolved")}
                else:
                    result = self.knowledge.analyse_document(product_id, version_id, self.analyser,
                        requested_keys=payload["requested_keys"])
                    with self.factory.begin() as session:
                        self.record(session, product_id, "RESEARCH_DOCUMENT_EXTRACTED", {**result, "extraction_key": extraction_key})
                outcome = "REVIEW_REQUIRED" if result["assertion_ids"] else "NO_VERIFIABLE_FACTS"
                if self.verifier is not None:
                    from app.services.datasheet_verification import verify_document
                    verification = verify_document(self.knowledge, product_id, version_id, self.verifier, check_active=check_active)
                    result = {**result, "verification": verification}
                    if result["assertion_ids"] and not verification["remaining_proposals"]:
                        outcome = "FACTS_VERIFIED" if verification["verified_total"] else "NO_VERIFIABLE_FACTS"
                check_active()
                with self.factory.begin() as session:
                    self.record(session, product_id, "RESEARCH_DOCUMENT_ANALYSED", {**payload, **result,
                        "version_id": version_id, "analysis_key": analysis_key,
                        "outcome": outcome})
            except ValueError as exc:
                message = str(exc)
                with self.factory.begin() as session:
                    self.record(session, product_id, "RESEARCH_DOCUMENT_UNAVAILABLE", {**payload,
                        "reason": message[:500]})
                if message.startswith(("Codex", "Storage reserve:")) or "HTTP 429" in message or "HTTP 5" in message:
                    raise InfrastructureJobError(message) from exc
                raise DomainJobError(message) from exc
            except (OSError, TimeoutError) as exc:
                raise InfrastructureJobError("Document capture interrupted") from exc
            finally:
                connection.execute(text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), {"key": lock_key})


class ProductDocumentJobHandler:
    def __init__(self, research):
        self.research = research

    def __call__(self, payload):
        return self.research.analyse(payload)

    def run_claimed(self, payload, check_active):
        return self.research.run_claimed(payload, check_active)
