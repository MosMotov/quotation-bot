from pathlib import Path

from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.persistence.models import CatalogueVersion, SupplierImport
from app.seed import seed_demo

SAMPLES = Path(__file__).parents[2] / "docs" / "Sample"


def test_seed_demo_is_idempotent(postgres_session_factory) -> None:
    first = seed_demo(
        postgres_session_factory,
        FixedTrialClock(),
        SAMPLES / "02_Input_Data",
    )
    second = seed_demo(
        postgres_session_factory,
        FixedTrialClock(),
        SAMPLES / "02_Input_Data",
    )

    assert first == {"catalogues": 1, "supplier_imports": 2}
    assert second == {"catalogues": 0, "supplier_imports": 0}
    with postgres_session_factory() as session:
        assert session.scalar(select(func.count()).select_from(CatalogueVersion)) == 1
        assert session.scalar(select(func.count()).select_from(SupplierImport)) == 2
