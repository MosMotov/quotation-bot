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
