from app.persistence.models import CatalogueProduct
from app.services.quotations import QuotationService


def test_printer_description_omits_absent_computer_specs():
    product = CatalogueProduct(brand="HP", model="LaserJet Pro 4003dw", sku_normalized="2Z610A")
    assert QuotationService._description(product) == "HP LaserJet Pro 4003dw"


def test_populated_description_preserves_existing_format():
    product = CatalogueProduct(brand="HP", model="ProBook", cpu_family="Core i5",
        installed_ram_gb=16, ssd_gb=512, os_edition="Windows 11 Pro", included_warranty_years=3)
    assert QuotationService._description(product) == (
        "HP ProBook; Core i5; 16GB RAM; 512GB SSD; Windows 11 Pro; 3-year included warranty")


def test_description_retains_identifier_when_brand_and_model_are_unknown():
    product = CatalogueProduct(sku_normalized="SKU-123", product_name="Printer bundle")
    assert QuotationService._description(product) == "Printer bundle"
    product.product_name = None
    assert QuotationService._description(product) == "SKU-123"
