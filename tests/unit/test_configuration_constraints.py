from types import SimpleNamespace

import pytest

from app.domain.matching import extra_constraint_checks
from app.domain.schemas import RequirementSet

EXPRESSION = '(installed_ram_gb = 16 GB AND ssd_gb = 1024 GB) OR (installed_ram_gb = 32 GB AND ssd_gb = 512 GB)'


def evaluate(ram, ssd, expression=EXPRESSION):
    product = SimpleNamespace(attributes={'installed_ram_gb': ram, 'ssd_gb': ssd},
        attribute_units={}, knowledge_evidence={})
    requirement = RequirementSet(request_type='SPECIFICATION', category='Notebook', quantity=2,
        extra_constraints={'memory_storage_configuration': expression})
    return extra_constraint_checks(product, requirement)[0]


@pytest.mark.parametrize('ram,ssd,status,missing', [
    (16, 1024, 'pass', []), (32, 512, 'pass', []),
    (16, 512, 'fail', []), (32, 1024, 'fail', []), (24, 1024, 'fail', []),
    (16, None, 'unknown', ['ssd_gb']), (None, 512, 'unknown', ['installed_ram_gb']),
    (None, None, 'unknown', ['installed_ram_gb', 'ssd_gb']),
    (64, None, 'fail', []),
])
def test_configuration_alternatives_never_cross_pair_fields(ram, ssd, status, missing):
    result = evaluate(ram, ssd)
    assert result['status'] == status
    assert result['missing_requirements'] == missing
    assert len(result['alternatives']) == 2


@pytest.mark.parametrize('expression', ['', 'RAM 16 or 32', 'ssd_gb = 1024 OR',
    'installed_ram_gb = 16 OR installed_ram_gb = 32 AND ssd_gb = 512',
    'memory_storage_configuration = 16', 'x' * 2049])
def test_unparseable_group_remains_unknown(expression):
    assert evaluate(16, 1024, expression)['status'] == 'unknown'


def test_repeated_bounds_in_one_branch_require_both():
    assert evaluate(16, 1024, 'installed_ram_gb >= 8 AND installed_ram_gb <= 16')['status'] == 'pass'
    assert evaluate(32, 1024, 'installed_ram_gb >= 8 AND installed_ram_gb <= 16')['status'] == 'fail'


def test_datasheet_research_uses_individual_fields_of_either_configuration():
    from app.services.supplier_recovery import requested_knowledge_keys
    req = RequirementSet(request_type='SPECIFICATION', extra_constraints={'configuration_alternatives': EXPRESSION})
    assert requested_knowledge_keys(req) == ['installed_ram_gb', 'ssd_gb']


def test_informal_printer_request_includes_subtypes_but_excludes_supplies():
    from app.domain.catalogue_contract import category_matches, category_retrieval_keys
    for spelling in ('เครื่องปริ้นท์', 'ปริ๊นเตอร์', 'printers'):
        assert 'laser printer' in category_retrieval_keys(spelling)
        assert category_matches('เครื่องพิมพ์เลเซอร์', spelling)
        assert not category_matches('laser toner', spelling)
    assert not category_matches('inkjet printer', 'laser printer')


def test_quantity_classifiers_do_not_require_a_datasheet_but_packaging_is_preserved():
    from app.domain.catalogue_contract import normalize_requirements
    for unit in ('ชิ้น', 'เครื่อง', 'กล่อง', 'packs of 10'):
        req = RequirementSet(request_type='EXACT_SKU', exact_sku='EP2-06630', quantity=2,
            extra_constraints={'quantity_unit': unit})
        result = normalize_requirements(req, {})
        assert (result.preferences if unit in ('ชิ้น', 'เครื่อง') else result.extra_constraints)['quantity_unit'] == unit
