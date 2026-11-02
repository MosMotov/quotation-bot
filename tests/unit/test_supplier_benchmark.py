from copy import deepcopy

import pytest

from app.services.supplier_benchmark import review_template, score_snapshot, snapshot_hash


def labelled_snapshot():
    snapshot = {'scope': 'normalized_requirements_supplier_observations',
        'supplier_offers': [{'id': 1}, {'id': 2}, {'id': 3}],
        'cases': {'printer': {'result': {'candidates': [
            {'supplier_observation_id': 1, 'is_eligible': True},
            {'supplier_observation_id': 3, 'is_eligible': True}]}}}}
    review = review_template(snapshot)
    review['reviewer'] = 'Fixture reviewer'
    for row in review['cases']['printer']:
        row.update(expected_candidate=row['supplier_observation_id'] in {1, 2},
            expected_eligible=row['supplier_observation_id'] in {1, 2}, evidence='Independent fixture label')
    return snapshot, review


def test_recall_reports_misses_and_false_passes_instead_of_counting_results():
    snapshot, review = labelled_snapshot()
    result = score_snapshot(snapshot, review)
    case = result['cases']['printer']
    assert case['candidate_recall'] == case['eligible_recall'] == 0.5
    assert case['missing_candidate_ids'] == case['missing_eligible_ids'] == [2]
    assert case['false_eligible_ids'] == [3]
    assert not result['passed']


def test_no_expected_matches_has_no_recall_denominator():
    snapshot, review = labelled_snapshot()
    for row in review['cases']['printer']:
        row.update(expected_candidate=False, expected_eligible=False)
    case = score_snapshot(snapshot, review)['cases']['printer']
    assert case['candidate_recall'] is None and case['eligible_recall'] is None
    assert case['false_eligible_ids'] == [1, 3]


def test_complete_correct_result_passes_without_requiring_irrelevant_candidates_to_disappear():
    snapshot, review = labelled_snapshot()
    rows = snapshot['cases']['printer']['result']['candidates']
    rows[1]['is_eligible'] = False
    rows.append({'supplier_observation_id': 2, 'is_eligible': True})
    review['snapshot_sha256'] = snapshot_hash(snapshot)
    result = score_snapshot(snapshot, review)
    assert result['passed']
    assert result['cases']['printer']['candidate_recall'] == 1
    assert result['cases']['printer']['eligible_recall'] == 1


def test_empty_benchmark_cannot_pass_vacuously():
    snapshot, _ = labelled_snapshot()
    snapshot['cases'] = {}
    review = review_template(snapshot)
    review['reviewer'] = 'Fixture reviewer'
    with pytest.raises(ValueError, match='at least one case'):
        score_snapshot(snapshot, review)


@pytest.mark.parametrize('change', ['hash', 'reviewer', 'missing', 'duplicate', 'unknown', 'reason', 'inconsistent', 'cases'])
def test_invalid_or_incomplete_review_cannot_produce_green_score(change):
    snapshot, review = labelled_snapshot()
    rows = review['cases']['printer']
    if change == 'hash':
        snapshot['supplier_offers'][0]['cost'] = 1
    elif change == 'reviewer':
        review['reviewer'] = ''
    elif change == 'missing':
        rows.pop()
    elif change == 'duplicate':
        rows.append(deepcopy(rows[0]))
    elif change == 'unknown':
        rows[0]['expected_eligible'] = None
    elif change == 'reason':
        rows[0]['evidence'] = ''
    elif change == 'inconsistent':
        rows[0]['expected_candidate'] = False
    elif change == 'cases':
        review['cases'] = {}
    with pytest.raises(ValueError):
        score_snapshot(snapshot, review)


def test_fresh_review_template_does_not_copy_search_decisions():
    snapshot, _ = labelled_snapshot()
    review = review_template(snapshot)
    assert len(review['cases']['printer']) == 3
    assert all(row['expected_candidate'] is None and row['expected_eligible'] is None
        for row in review['cases']['printer'])
