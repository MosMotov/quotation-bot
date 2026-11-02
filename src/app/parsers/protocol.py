from __future__ import annotations

from typing import Any, Protocol

from app.domain.schemas import EmailClassificationResult, RequirementSet


class EmailClassifier(Protocol):
    def classify(
        self, email: dict[str, str | None]
    ) -> EmailClassificationResult: ...


class EnquiryParser(Protocol):
    parser_type: str
    parser_version: str

    def parse(self, enquiry: dict[str, Any]) -> RequirementSet: ...
