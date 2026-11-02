from app.clock import TRIAL_NOW
from app.domain.enums import EnquiryStatus, RejectionCode
from app.domain.matching import select_offer
from app.domain.schemas import RequirementSet
from app.services.decisions import EnquiryDecisionService
from sqlalchemy.dialects import postgresql
from tests.unit.test_matching import product, offer


def test_missing_monthly_volume_stays_a_candidate_until_evidence_exists():
    requirements = RequirementSet(request_type="SPECIFICATION", category="Printer", quantity=2,
        extra_constraints={"recommended_monthly_volume_min": "3000 pages/month/device"})
    printer = product(category="Printer")
    result = select_offer(requirements, [printer], [offer()], TRIAL_NOW)
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert RejectionCode.EXTRA_CONSTRAINT_UNVERIFIED in candidate.rejection_codes
    assert RejectionCode.EXTRA_CONSTRAINT_FAILED not in candidate.rejection_codes
    assert candidate.validation_details["requirement_checks"][0]["status"] == "unknown"
    assert not candidate.is_eligible

    printer.attributes = {"recommended_monthly_volume": 5000}
    printer.attribute_units = {"recommended_monthly_volume": "pages/month/device"}
    result = select_offer(requirements, [printer], [offer()], TRIAL_NOW)
    assert result.status == EnquiryStatus.OFFER_SELECTED
    assert result.selected.validation_details["requirement_checks"][0]["status"] == "pass"

    printer.attributes["recommended_monthly_volume"] = 1500
    result = select_offer(requirements, [printer], [offer()], TRIAL_NOW)
    assert result.selected is None
    assert result.candidates[0].validation_details["requirement_checks"][0]["status"] == "fail"


def test_maximum_duty_cycle_cannot_substitute_recommended_volume():
    requirements = RequirementSet(request_type="SPECIFICATION", category="Printer", quantity=2,
        extra_constraints={"recommended_monthly_volume_min": "3000"})
    result = select_offer(requirements,
        [product(category="Printer", attributes={"maximum_monthly_duty_cycle": 50000})],
        [offer()], TRIAL_NOW)
    assert result.selected is None
    assert result.candidates[0].validation_details["requirement_checks"][0]["status"] == "unknown"


def test_catalogue_query_keeps_unknown_optional_specs():
    class Session:
        def scalars(self, query):
            self.sql = str(query.compile(dialect=postgresql.dialect()))
            return self

        def all(self):
            return []

    session = Session()
    requirements = RequirementSet(request_type="SPECIFICATION", category="Notebook", quantity=2,
        brand="Dell", installed_ram_gb_min=16, ssd_gb_min=512, screen_size_inches=14,
        included_warranty_years_min=3)
    EnquiryDecisionService._query_catalogue(session, 1, requirements)
    where = session.sql.split("WHERE", 1)[1]
    assert "catalogue_products.brand IS NULL OR" in where
    for field in ("installed_ram_gb", "ssd_gb", "screen_size_inches", "included_warranty_years"):
        assert f"catalogue_products.{field}" not in where
