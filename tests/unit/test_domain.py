from app.domain.enums import EnquiryStatus, RejectionCode


def test_domain_codes_are_stable() -> None:
    assert EnquiryStatus.NEEDS_CLARIFICATION == "NEEDS_CLARIFICATION"
    assert RejectionCode.SUPPLIER_DATA_CONFLICT == "SUPPLIER_DATA_CONFLICT"
