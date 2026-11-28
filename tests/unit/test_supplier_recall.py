from types import SimpleNamespace

import pytest

from app.domain.specifications import constraint_evidence
from app.domain.matching import extra_constraint_checks
from app.services.knowledge_consistency import consistent_assertion
from app.services.knowledge_matching import apply_knowledge
from tests.unit.test_matching import product, spec_requirements
from scripts.benchmark_supplier_recall import score


def assertion(value, unit=None, status='VERIFIED'):
    return SimpleNamespace(value_json=value, unit=unit, status=status)


@pytest.mark.parametrize('requested,actual,status', [
    ('HDMI','VGA AND HDMI','matched'), ('HDMI','No HDMI; VGA only','mismatch'),
    ('HDMI 2.1','HDMI','unverified'), ('USB-A','USB-C','mismatch'),
    ('USB','USB-A','matched'), ('DisplayPort','DisplayPort 1.4','matched'),
    ('SATA','Serial ATA','matched'), ('SATA 6G','Serial ATA','unverified'),
    ('HDMI','unknown','unverified')])
def test_interface_evidence(requested, actual, status):
    assert constraint_evidence('interface', requested, actual)[0] == status


def test_equivalent_units_and_refinements_do_not_erase_real_conflicts():
    assert consistent_assertion('ssd_gb', [assertion(1024,'GB'),assertion(1,'TB')])
    rows = [assertion('Serial ATA'), assertion('SATA 6G')]
    assert consistent_assertion('interface', rows) is rows[1]
    assert consistent_assertion('interface', [assertion('SATA 2'),assertion('SATA 3')]) is None
    assert consistent_assertion('ssd_gb', [assertion(512,'GB'),assertion(1,'TB')]) is None
    assert consistent_assertion('interface', [assertion('SATA',status='CONFLICT'),assertion('SATA')]) is None
    assert consistent_assertion('test', [assertion(True),assertion(1)]) is None


def test_verified_ports_refine_known_subset_and_support_interface_request():
    base = product(attributes={'ports':['D-Sub','HDMI']})
    enriched = apply_knowledge(base, {'ports':{'status':'verified','value':'VGA In (Dsub-15pin), HDMI, USB-A','unit':None}})
    checks = extra_constraint_checks(enriched, spec_requirements(extra_constraints={'interface':'HDMI'}))
    assert checks[0]['status'] == 'pass'
    conflict = apply_knowledge(base, {'ports':{'status':'verified','value':'No HDMI; VGA only','unit':None}})
    assert extra_constraint_checks(conflict, spec_requirements(extra_constraints={'interface':'HDMI'}))[0]['status'] == 'unknown'


def test_trusted_alias_matches_without_accepting_partial_model_suffix():
    base = product(attributes={'model':'Long Model Name'}, identifier_aliases=['MODEL-27A'])
    assert extra_constraint_checks(base, spec_requirements(extra_constraints={'model':'MODEL-27A'}))[0]['status']=='pass'
    assert extra_constraint_checks(base, spec_requirements(extra_constraints={'model':'MODEL-27'}))[0]['status']=='fail'


def test_benchmark_does_not_count_broadened_exact_ram_as_semantic_success():
    case={'expected_skus':[['A']], 'exact_ram_gb':16}
    result={'quantities_correct':True,'items':[{'requirements':{'extra_constraints':{},'installed_ram_gb_min':16},
        'retrieved_skus':['A'], 'specification_matched_skus':['A'],'eligible':[{'sku':'A'}]}]}
    report=score(case,result)
    assert report['retrieved']==1 and report['specification_matched']==0 and not report['semantic_checks_passed']
