from types import SimpleNamespace

import pytest

from app.domain.catalogue_contract import attribute_matches
from app.domain.matching import extra_constraint_checks
from app.domain.schemas import RequirementSet


@pytest.mark.parametrize('value,unit,minimum,status', [
    (7, 'GB/s', 6000, 'pass'), (4.8, 'GB/s', 5000, 'fail'),
    (6, 'GB/s', 6000, 'pass'), (7000, 'MB/s', '6 GB/s', 'pass'),
    (6000, 'MBps', 6000, 'pass'), (6000, None, 6000, 'pass'),
    ('7 GB/s', None, 6000, 'pass'), ('7 GB/s', 'GBps', 6000, 'pass'),
    ('7 GB/s', 'MB/s', 6000, 'unknown'), ('7000 MB/s', 'GB/s', 6000, 'unknown'),
    (7000, 'Mbps', 6000, 'unknown'), (7, 'Gb/s', 6000, 'unknown'),
    ('7000 Mbps', None, 6000, 'unknown'), (7000, 'DPI', 6000, 'unknown'),
    (1, 'GiB/s', 1000, 'pass'), (1000, 'MiB/s', 1049, 'fail'),
    ('not published', 'MB/s', 6000, 'unknown'), (None, 'MB/s', 6000, 'unknown'),
    (True, 'MB/s', 1, 'unknown'), (float('nan'), 'MB/s', 6000, 'unknown'),
    (float('inf'), 'MB/s', 6000, 'unknown'), (-1, 'MB/s', 6000, 'unknown'),
])
@pytest.mark.parametrize('key', ['read_speed_mb_s_min', 'write_speed_mb_s_min'])
def test_transfer_rates_respect_units_and_keep_uncertain_values(key, value, unit, minimum, status):
    base = key.removesuffix('_min')
    product = SimpleNamespace(attributes={base: value}, attribute_units={base: unit}, knowledge_evidence={})
    request = RequirementSet(request_type='SPECIFICATION', category='SSD', quantity=1,
        extra_constraints={key: minimum})
    assert extra_constraint_checks(product, request)[0]['status'] == status
    assert attribute_matches(key, value, minimum, unit=unit) == (status == 'pass')


@pytest.mark.parametrize('value,unit,status', [
    (1600, 'DPI', 'pass'), ('1,600 DPI', 'dpi', 'pass'), (800, 'DPI', 'fail'),
    (1600, 'MB/s', 'unknown'), ('1600 MB/s', 'DPI', 'unknown'),
    ('unknown', 'DPI', 'unknown'), (1600, None, 'pass'),
])
def test_dpi_cannot_use_a_transfer_rate_unit(value, unit, status):
    product = SimpleNamespace(attributes={'dpi': value}, attribute_units={'dpi': unit}, knowledge_evidence={})
    request = RequirementSet(request_type='SPECIFICATION', category='Mouse', quantity=1,
        extra_constraints={'dpi_min': 1000})
    assert extra_constraint_checks(product, request)[0]['status'] == status
