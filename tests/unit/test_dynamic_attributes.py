from app.domain.attribute_queries import compare_attribute, supported_expression, numeric_attribute_status
import pytest


def test_dynamic_numeric_attributes_support_units_min_max_and_ranges():
    assert compare_attribute('refresh_rate_hz_min', 165, '144 Hz', unit='Hz')
    assert compare_attribute('battery_capacity_wh', 60, '>= 50 Wh', unit='Wh')
    assert compare_attribute('weight_kg_max', 1.4, '1500 g', unit='kg')
    assert compare_attribute('usb_ports', 4, 'between 2 and 5')
    assert not compare_attribute('refresh_rate_hz_min', 120, '144 Hz', unit='Hz')
    assert not compare_attribute('battery_capacity_wh', None, '>= 50 Wh', unit='Wh')
    assert not compare_attribute('battery_capacity_wh', 60, '>= 50 kg', unit='Wh')
    assert compare_attribute('ups_capacity_va_min', 5000, '5 kVA', unit='VA')


def test_dynamic_lists_and_boolean_require_explicit_values():
    assert compare_attribute('ports', ['HDMI', 'USB-C'], '["HDMI", "USB-C"]')
    assert not compare_attribute('ports', ['HDMI'], '["HDMI", "USB-C"]')
    assert compare_attribute('duplex', True, 'true')
    assert not compare_attribute('duplex', False, 'true')
    assert not supported_expression('faster than most laptops')


@pytest.mark.parametrize('actual, requested, expected', [
    (16, '16 or 32', True), (32, '16 หรือ 32', True), (24, '16 or 32', False),
    (16, '>= 8 and <= 16', True), (32, '>= 8 and <= 16', False),
    (16, '(>= 8 and <= 16) or 32', True), (32, '(>= 8 and <= 16) or 32', True),
    (24, '(>= 8 and <= 16) or 32', False), (16, '16384 MB or 32 GB', True),
    (32, '>= 8 and (<= 16 or 32)', True), (4, '>= 8 and (<= 16 or 32)', False),
    (16, '8-16 GB or 32 GB', True),
])
def test_numeric_alternatives_and_groups(actual, requested, expected):
    assert supported_expression(requested)
    assert compare_attribute('installed_ram_gb', actual, requested) is expected


@pytest.mark.parametrize('requested', ['16 or', '16 or bogus', '(16 or 32',
    '16 or 32 and 64', '>= 16 and', '16 or (' * 30 + '32' + ')' * 30])
def test_ambiguous_numeric_alternatives_require_review(requested):
    assert not supported_expression(requested)
    assert not compare_attribute('installed_ram_gb', 16, requested)


@pytest.mark.parametrize('requested, expected', [
    ('Exactly 16 GB OR exactly 32 GB per device only; 24 GB is not accepted.', 'unknown'),
    ('16 cats', 'unknown'), ('32 GB', 'fail'), ('16 GB', 'pass'),
    ('32 GB OR 16 cats', 'unknown'), ('16 GB OR 16 cats', 'pass'),
    ('32 GB AND 16 cats', 'fail'), ('16 GB AND 16 cats', 'unknown'),
])
def test_unknown_numeric_meaning_is_not_a_product_mismatch(requested, expected):
    from types import SimpleNamespace
    from app.domain.matching import extra_constraint_checks
    from app.domain.schemas import RequirementSet
    assert numeric_attribute_status('installed_ram_gb', 16, requested) == expected
    product = SimpleNamespace(attributes={'installed_ram_gb': 16}, attribute_units={}, knowledge_evidence={})
    requirement = RequirementSet(request_type='SPECIFICATION', category='Notebook', quantity=1,
        extra_constraints={'installed_ram_gb': requested})
    assert extra_constraint_checks(product, requirement)[0]['status'] == expected
