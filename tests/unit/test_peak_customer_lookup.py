from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.persistence.models import PeakIdentityMapping
from app.services.peak import PeakError, PeakQuotationProvider
from app.services.peak_identities import PeakCustomerLookup


@pytest.fixture
def factory():
    engine = create_engine("sqlite://")
    PeakIdentityMapping.__table__.create(engine)
    factory = sessionmaker(engine)
    with factory.begin() as session:
        session.add(PeakIdentityMapping(
            id=1, provider="PEAK", account_key="business-a", kind="CONTACT",
            internal_key="customer@example.com", peak_id="00000000-0000-0000-0000-000000000011",
            created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
        ))
    yield factory
    engine.dispose()


@pytest.mark.parametrize("name", ["PEAK legal name", ""])
def test_customer_name_comes_from_mapped_contact_detail(factory, name):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("ClientToken"):
            return httpx.Response(200, json={"PeakClientToken": {"resCode": "200", "token": "token"}})
        assert request.method == "GET"
        assert request.url.params["id"] == "00000000-0000-0000-0000-000000000011"
        return httpx.Response(200, json={"PeakContacts": {"resCode": "200", "contacts": [{
            "id": request.url.params["id"], "code": "C001", "name": name,
        }]}})

    with httpx.Client(base_url="https://api.example.test", transport=httpx.MockTransport(handle)) as client:
        provider = PeakQuotationProvider(client, connect_id="id", connect_key="key", user_token="user")
        lookup = PeakCustomerLookup(factory, "business-a", provider)
        if name:
            assert lookup(" Customer@Example.com ") == name
        else:
            with pytest.raises(PeakError, match="no customer name"):
                lookup("customer@example.com")
    assert all(request.method == "GET" or request.url.path.endswith("ClientToken") for request in requests)


def test_mapping_from_other_business_cannot_name_customer(factory):
    lookup = PeakCustomerLookup(factory, "business-b", None)
    with pytest.raises(PeakError, match="contact mapping"):
        lookup("customer@example.com")
