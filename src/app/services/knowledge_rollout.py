"""Category-scoped knowledge rollout without deleting persisted evidence."""
from app.config import get_settings
from app.domain.catalogue_contract import category_matches, category_key, category_retrieval_keys


def mode_for(category):
    settings = get_settings()
    categories = [value.strip() for value in settings.supplier_knowledge_categories.split(",") if value.strip()]
    if categories and not any(category_matches(category or "", value) for value in categories):
        return "off"
    return settings.supplier_knowledge_mode


def selection_snapshot(result):
    return {"status": str(result.status),
        "selected_product_id": result.selected.catalogue_product_id if result.selected else None,
        "candidate_observation_ids": sorted(row.supplier_observation_id for row in result.candidates),
        "eligible_product_ids": sorted({row.catalogue_product_id for row in result.candidates
            if row.validation_details.get("product_option") and row.catalogue_product_id is not None}),
        "allocations": [{"observation_id": row.supplier_observation_id, "quantity": row.allocated_quantity,
                         "unit_cost_thb": str(row.unit_cost_thb)}
                        for row in result.allocations]}


def research_mode_for(category):
    settings = get_settings()
    categories = [value.strip() for value in settings.supplier_knowledge_categories.split(",") if value.strip()]
    if categories and not any(category_key(category or "") in category_retrieval_keys(value) for value in categories):
        return "off"
    return settings.supplier_knowledge_mode
