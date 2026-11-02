from typing import Any

from app.domain.enums import RequestType
from app.domain.schemas import RequirementSet


class FixtureEnquiryParser:
    parser_type = "DETERMINISTIC_FIXTURE"
    parser_version = "1"

    def parse(self, enquiry: dict[str, Any]) -> RequirementSet:
        request_id = enquiry.get("request_id")
        values: dict[str, dict[str, Any]] = {
            "ENQ-001": {
                "request_type": RequestType.SPECIFICATION,
                "quantity": 20,
                "category": "Business notebook",
                "installed_ram_gb_min": 32,
                "ssd_gb_min": 512,
                "os_edition": "Windows 11 Pro",
                "included_warranty_years_min": 3,
                "cpu_family": "Core Ultra 7",
            },
            "ENQ-002": {
                "request_type": RequestType.EXACT_SKU,
                "quantity": 8,
                "exact_sku": "TRIAL-EX14-U5-16-512-P3",
            },
            "ENQ-003": {
                "request_type": RequestType.SPECIFICATION,
                "quantity": 20,
            },
            "ENQ-004": {
                "request_type": RequestType.EXACT_SKU,
                "quantity": 6,
                "exact_sku": "TRIAL-LG14-U7-32-512-P3",
            },
            "ENQ-005": {
                "request_type": RequestType.SPECIFICATION,
                "quantity": 20,
                "category": "Business notebook",
                "installed_ram_gb_min": 32,
                "ssd_gb_min": 512,
                "os_edition": "Windows 11 Pro",
                "included_warranty_years_min": 3,
            },
        }
        if request_id not in values:
            body = str(enquiry.get("body", "")).lower()
            if all(
                marker in body
                for marker in ("core ultra 7", "32gb", "512gb", "windows 11 pro")
            ):
                request_id = "ENQ-001"
        if request_id not in values:
            raise ValueError(f"unsupported fixture request_id: {request_id}")
        return RequirementSet(
            **values[request_id],
            raw_extraction={
                "request_id": request_id,
                "subject": enquiry.get("subject"),
                "body": enquiry.get("body"),
            },
        )
