import json
import subprocess
import pytest

from app.clock import TRIAL_NOW
from app.domain.catalogue_contract import category_matches, needs_attribute_review, normalize_requirements
from app.domain.enums import EnquiryStatus, RejectionCode, RequestType
from app.domain.matching import select_offer
from app.domain.schemas import CatalogueOffer, RequirementSet, SupplierOffer
from app.parsers.codex_enquiries import CodexEnquiryParser


def test_gpu_inclusion_wording_does_not_change_model_identity():
    req = RequirementSet(request_type="SPECIFICATION", quantity=1, category="Notebook",
                         extra_constraints={"gpu_model": "NVIDIA RTX PRO 1000 Blackwell GPU included"})
    assert normalize_requirements(req, {}).extra_constraints["gpu_model"] == "NVIDIA RTX PRO 1000 Blackwell"


def test_email_query_and_matching_share_catalogue_contract(monkeypatch):
    query = RequirementSet(request_type=RequestType.SPECIFICATION, quantity=2,
                           category="Laptop", extra_constraints={"GPU": "RTX 4050"}).model_dump(mode="json", exclude={"raw_extraction", "preferences"})
    query["extra_constraints"] = [{"requirement": "GPU", "details": "RTX 4050"}]
    def run(args, **kwargs):
        assert '"gpu_model"' in kwargs["input"]
        return subprocess.CompletedProcess(args, 0, json.dumps({"query": query, "clarification_questions": []}), "")
    monkeypatch.setattr("app.parsers.codex_enquiries.subprocess.run", run)
    requirements = CodexEnquiryParser().parse({"body": "Laptop RTX 4050 x2", "catalogue_context": {
        "categories": ["Notebook"], "attribute_keys": ["gpu_model"],
        "attribute_values": {"gpu_model": ["RTX 4050"]},
    }})
    assert requirements.category == "Notebook"
    assert requirements.extra_constraints == {"gpu_model": "RTX 4050"}
    product = CatalogueOffer(id=1, sku_normalized="A", brand=None, category="Laptop",
        cpu_family=None, installed_ram_gb=None, max_ram_gb=None, ssd_gb=None,
        os_edition=None, included_warranty_years=None, screen_size_inches=None,
        lifecycle="Active", attributes={"gpu_model": "RTX 4050"})
    offer = SupplierOffer(id=1, supplier_id=1, sku_normalized="A", unit_cost_thb=100,
        stock_qty=2, currency_normalized="THB", source_timestamp=TRIAL_NOW,
        is_valid=True, validation_codes=[], has_open_conflict=False)
    result = select_offer(requirements, [product], [offer], TRIAL_NOW)
    assert result.status == EnquiryStatus.OFFER_SELECTED
    product.attributes = {"gpu_model": "RTX 3050"}
    result = select_offer(requirements, [product], [offer], TRIAL_NOW)
    assert result.status == EnquiryStatus.NO_VALID_OFFER
    assert RejectionCode.EXTRA_CONSTRAINT_FAILED in result.candidates[0].rejection_codes


def test_normalization_never_invents_subtype_or_os_edition():
    req = RequirementSet(request_type=RequestType.SPECIFICATION, quantity=1,
                         category="Laptop", os_edition="Windows 11")
    normalized = normalize_requirements(req, {"categories": ["Business notebook"],
                                            "os_editions": ["Windows 11 Pro"]})
    assert normalized.category == "Laptop"
    assert normalized.os_edition == "Windows 11"


def test_accessory_type_from_interpreter_uses_catalogue_product_type():
    from app.domain.catalogue_contract import attribute_matches
    req = RequirementSet(request_type="SPECIFICATION", quantity=2, category="Accessory",
        extra_constraints={"accessory_type": "เมาส์"})
    normalized = normalize_requirements(req, {"attribute_values": {"product_type": ["Mouse", "Keyboard"]}})
    assert normalized.extra_constraints == {"product_type": "Mouse"}
    assert attribute_matches("product_type", "Mouse", "เมาส์")
    assert not attribute_matches("product_type", "Mouse pad", "Mouse")
    assert not attribute_matches("product_type", "Keyboard and mouse combo", "Mouse")
    assert not attribute_matches("product_type", None, "Mouse")
    req.extra_constraints = {"accessory_type": "Mouse", "product_type": "Keyboard"}
    with pytest.raises(ValueError, match="conflicting requirements"):
        normalize_requirements(req, {})


@pytest.mark.parametrize("attributes,status", [
    ({"accessory_type": "Mouse"}, "pass"),
    ({"product_type": "Mouse", "accessory_type": "เมาส์"}, "pass"),
    ({"product_type": "Mouse", "accessory_type": "Keyboard"}, "conflict"),
    ({"accessory_type": "Mouse pad"}, "fail"),
    ({}, "unknown"),
])
def test_category_and_type_constraint_agree_for_legacy_aliases(attributes, status):
    from types import SimpleNamespace
    from app.domain.catalogue_contract import category_constraint_status
    from app.domain.matching import extra_constraint_checks
    product = SimpleNamespace(category="Accessory", attributes=attributes, attribute_units={}, knowledge_evidence={})
    req = RequirementSet(request_type="SPECIFICATION", category="Accessory", quantity=2,
        extra_constraints={"product_type": "Mouse"})
    assert category_constraint_status(product, "Mouse") == status
    assert extra_constraint_checks(product, req)[0]["status"] == status


def test_generic_category_includes_subtypes_without_reversing_requirement():
    assert category_matches("Business notebook", "Laptop")
    assert category_matches("Gaming laptop", "โน้ตบุ๊ก")
    assert not category_matches("Notebook", "Business notebook")
    assert not category_matches("Notebook sleeve", "Laptop")


def test_unsupported_attributes_and_ranges_require_review():
    assert needs_attribute_review({"gpu_model": "at least RTX 4050"}, ["gpu_model"])
    assert needs_attribute_review({"weight": "2kg"}, ["gpu_model"])
    assert not needs_attribute_review({"GPU": "RTX4050"}, ["gpu_model"])


def test_sql_filters_follow_the_same_generic_category_contract():
    from sqlalchemy.dialects import postgresql
    from app.services.decisions import EnquiryDecisionService
    class Session:
        def scalars(self, statement):
            self.statement = statement
            return self
        def all(self):
            return []
    session = Session()
    requirements = RequirementSet(request_type=RequestType.SPECIFICATION,
                                  quantity=1, category="Laptop", installed_ram_gb_min=16)
    EnquiryDecisionService._query_catalogue(session, 12, requirements)
    compiled = session.statement.compile(dialect=postgresql.dialect())
    values = list(compiled.params.values())
    assert set([v for v in values if isinstance(v, list)][0]) == {
        "notebook", "laptop", "โน้ตบุ๊ก", "โน๊ตบุ๊ค", "แล็ปท็อป",
        "business notebook", "gaming notebook", "business laptop", "gaming laptop",
        "", "unknown", "unclassified",
    }
    assert "installed_ram_gb" not in str(compiled).split("WHERE", 1)[1]
    assert "os_edition =" not in str(compiled)


def test_conflicting_attribute_aliases_are_never_silently_overwritten():
    req = RequirementSet(request_type=RequestType.SPECIFICATION, quantity=1,
                         category="Notebook", extra_constraints={"GPU": "RTX4050", "gpu_model": "RTX3050"})
    with pytest.raises(ValueError, match="conflicting requirements"):
        normalize_requirements(req, {})
