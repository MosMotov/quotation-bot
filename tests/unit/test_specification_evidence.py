import pytest

from app.services.jib_advice_search import constraint_evidence, finder_arguments, RetailerSupplierSearch
from app.domain.catalogue_contract import needs_attribute_review
from app.domain.schemas import RequirementSet
from app.domain.enums import RequestType
from app.services import jib_advice_product_finder as finder


@pytest.mark.parametrize("requested,observed,expected", [
    ("2.4GHz", "Connection: 2.4 GHz wireless", "matched"),
    ("2.4 GHz", "Connection: 2.4G Wireless", "matched"),
    ("Bluetooth", "Connection: BT 5.0", "matched"),
    ("Bluetooth 5.0", "Bluetooth 5.2", "mismatch"),
    ("Bluetooth", "No Bluetooth support. 2.4GHz wireless", "mismatch"),
    ("2.4GHz", "Bluetooth only, operating in the 2.4 GHz band", "mismatch"),
    ("2.4GHz", "Wireless mouse", "unverified"),
    ("USB receiver", "USB cable for charging; Bluetooth mouse", "unverified"),
    ("USB receiver", "Connection: Wired USB", "mismatch"),
    ("USB receiver", "Wireless mouse with USB dongle", "matched"),
    ("2.4GHz USB receiver", "Connection: 2.4 GHz wireless", "unverified"),
    ("2.4GHz USB receiver", "2.4G wireless via a USB nano receiver", "matched"),
    ("2.4GHz USB receiver included", "2.4GHz via USB receiver, receiver sold separately", "mismatch"),
    ("Bluetooth and 2.4GHz", "Dual mode: Bluetooth + 2.4G wireless", "matched"),
    ("Bluetooth and 2.4GHz", "Bluetooth only", "mismatch"),
    ("Bluetooth or 2.4GHz", "Bluetooth only", "matched"),
    ("Bluetooth", "Bluetooth unsupported", "mismatch"),
    ("ไร้สาย 2.4 GHz พร้อมตัวรับ USB", "Wireless 2.4G with USB receiver included", "matched"),
    ("Bluetooth USB-C receiver", "Bluetooth, USB-A receiver", "mismatch"),
    ("USB receiver included", "Compatible with USB receiver; Bluetooth mouse", "unverified"),
    ("USB receiver included", "USB receiver available. Battery included", "unverified"),
    ("2.4GHz", "Wireless mouse. Minimum system requirements: CPU 2.4GHz", "unverified"),
    ("Bluetooth", "Bluetooth: Not supported", "mismatch"),
    ("2.4GHz", "No Bluetooth or 2.4GHz", "mismatch"),
    ("2.4GHz", "Operating frequency: 2.4GHz; Connectivity: Bluetooth 5.0", "unverified"),
    ("2.4GHz", "Bluetooth 5.0 operating at 2.4 GHz", "unverified"),
    ("Bluetooth", "Bluetooth: No", "mismatch"),
    ("Bluetooth", "Bluetooth support: No", "mismatch"),
    ("USB receiver included", "Without included USB receiver", "mismatch"),
    ("USB receiver included", "No included USB receiver", "mismatch"),
    ("USB receiver included", "USB receiver included: No", "mismatch"),
])
def test_connection_compares_capabilities_without_inventing_missing_evidence(requested, observed, expected):
    assert constraint_evidence("connection", requested, observed)[0] == expected


@pytest.mark.parametrize("key,requested,observed,expected", [
    ("interface", "PCIe 4.0", "Interface: PCI Express Gen 4 x4 NVMe", "matched"),
    ("interface", "PCIe4.0", "PCI-E 4.0 x4 NVMe", "matched"),
    ("interface", "PCIe 4.0", "PCIe 3.0 x4 NVMe", "mismatch"),
    ("interface", "PCIe 4.0", "NVMe SSD", "unverified"),
    ("interface", "PCIe 4.0", "PCIe 14.0", "mismatch"),
    ("interface", "PCIe 4.0 NVMe", "PCIe 4.0", "unverified"),
    ("interface", "SATA III", "SATA 6 Gb/s", "matched"),
    ("form_factor", "M.2 2280", "Form factor: M2-2280", "matched"),
    ("form_factor", "M.2 2280", "M.2 2242", "mismatch"),
    ("form_factor", "M.2 2280", "M.2 SSD", "unverified"),
    ("read_speed_mb_s_min", 6000, "Sequential Read: 7 GB/s", "matched"),
    ("write_speed_mb_s_min", "5,000 MB/s", "Sequential Write: 4.8 GB/s", "mismatch"),
    ("read_speed_mb_s_min", 6000, "Read speed: 7000 Mbps", "unverified"),
    ("dpi_min", 1000, "Resolution: DPI 1,600", "matched"),
    ("dpi_min", "1,000 DPI", "800 DPI", "mismatch"),
    ("dpi_min", 1000, "No DPI information", "unverified"),
    ("interface", "PCIe 4.0 with heatsink", "PCIe 4.0", "unverified"),
    ("read_speed_mb_s_min", 6000, "Read: unavailable; Write: 7000 MB/s", "unverified"),
    ("write_speed_mb_s_min", 6500, "Read / Write: 7000 MB/s / 6000 MB/s", "mismatch"),
    ("read_speed_mb_s_min", 6000, "Read / Write: 7000 MB/s / 6000 MB/s", "matched"),
    ("read_speed_mb_s_min", 6000, "Read: 7000 DPI", "unverified"),
    ("dpi_min", "1000 MB/s", "1600 DPI", "unverified"),
    ("dpi_min", 1000, "Does not support 1600 DPI", "unverified"),
])
def test_storage_and_numeric_constraints_preserve_units_and_model_distinctions(key, requested, observed, expected):
    assert constraint_evidence(key, requested, observed)[0] == expected


def test_search_keyword_uses_bluetooth_alias_without_inventing_part_number():
    req = RequirementSet(request_type=RequestType.SPECIFICATION, category="Mouse", quantity=2,
                         extra_constraints={"connectivity": "BT 5.0"})
    args = finder_arguments(req)
    assert args.search_term == "Mouse Bluetooth"
    assert args.exact_sku == ""


def test_unsupported_connection_qualifier_requires_manual_review():
    assert needs_attribute_review({"connection": "low latency preferred"}, {"connection"})


def test_spec_mismatch_is_removed_before_screenshot_shortlisting():
    product = finder.Product("banana", "Wired Mouse", "https://www.bnn.in.th/th/p/mouse_1",
        299, None, None, None, None, None, "in_stock", 10, "in stock", "2026-10-05",
        category="Mouse", source_excerpt="Connection: Wired USB")
    args = finder_arguments(RequirementSet(request_type=RequestType.SPECIFICATION, quantity=1,
                                          category="Mouse", extra_constraints={"connection": "2.4GHz"}))
    assert not finder._spec_matches_dict(product, vars(args))
    product.source_excerpt = "Wireless 2.4G via USB receiver"
    assert finder._spec_matches_dict(product, vars(args))


@pytest.mark.parametrize("requested,observed,selected", [
    ("2.4GHz", "Wireless 2.4 GHz", True),
    ("Bluetooth", "BT 5.0 + 2.4GHz USB receiver", True),
    ("Bluetooth and 2.4GHz", "Bluetooth only", False),
    ("USB receiver", "Bluetooth, USB charging cable", False),
])
def test_catalogue_uses_same_connection_semantics(requested, observed, selected):
    from app.clock import TRIAL_NOW
    from app.domain.schemas import CatalogueOffer, SupplierOffer
    from app.domain.matching import select_offer
    from app.domain.enums import EnquiryStatus
    product = CatalogueOffer(id=1, sku_normalized="MOUSE", brand=None, category="Mouse",
        cpu_family=None, installed_ram_gb=None, max_ram_gb=None, ssd_gb=None,
        os_edition=None, included_warranty_years=None, screen_size_inches=None,
        lifecycle="Active", attributes={"connectivity": observed})
    offer = SupplierOffer(id=1, supplier_id=1, sku_normalized="MOUSE", unit_cost_thb=100,
        stock_qty=2, currency_normalized="THB", source_timestamp=TRIAL_NOW,
        is_valid=True, validation_codes=[], has_open_conflict=False)
    req = RequirementSet(request_type=RequestType.SPECIFICATION, quantity=1, category="Mouse",
                         extra_constraints={"connection": requested})
    assert (select_offer(req, [product], [offer], TRIAL_NOW).status == EnquiryStatus.OFFER_SELECTED) == selected


def test_catalogue_numeric_minimum_uses_explicit_dimension_and_threshold():
    from app.domain.catalogue_contract import attribute_matches
    assert attribute_matches("dpi_min", 1600, 1000)
    assert not attribute_matches("dpi_min", "1600 MB/s", 1000)
    assert attribute_matches("read_speed_mb_s_min", "7 GB/s", 6000)
    assert not attribute_matches("write_speed_mb_s_min", "4 GB/s", 5000)
    assert not needs_attribute_review({"dpi_min": 1000}, {"dpi"})
