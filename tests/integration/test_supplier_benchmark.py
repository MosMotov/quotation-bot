from sqlalchemy import text

from app.clock import FixedTrialClock
from app.services.supplier_benchmark import capture_snapshot, review_template
from tests.integration.test_quotations import _selected_comparison


def test_snapshot_is_read_only_and_reviews_inventory_outside_search_pool(postgres_session_factory):
    factory = postgres_session_factory
    _selected_comparison(factory)
    scenarios = {'absent_brand': {'request_type': 'SPECIFICATION',
        'category': 'Notebook', 'brand': 'Definitely absent fixture brand', 'quantity': 2}}
    with factory() as session:
        session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
        snapshot = capture_snapshot(session, scenarios, FixedTrialClock().now())
        assert session.scalar(text('SHOW transaction_read_only')) == 'on'
        assert snapshot['supplier_offers'] and snapshot['products']
        candidates = snapshot['cases']['absent_brand']['result']['candidates']
        assert len(candidates) < len(snapshot['supplier_offers'])
        assert all(row['catalogue_product_id'] is None and not row['is_eligible'] for row in candidates)
        review = review_template(snapshot)
        assert len(review['cases']['absent_brand']) == len(snapshot['supplier_offers'])
