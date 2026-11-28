import logging
import shutil
import subprocess
import sys
from collections.abc import Callable
from copy import copy
from datetime import timedelta
from importlib.resources import as_file, files
from pathlib import Path

import pypdfium2 as pdfium
from PIL import ImageChops
from openpyxl import load_workbook
from openpyxl.workbook.properties import CalcProperties
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.domain.schemas import DocumentPaths
from app.clock import BANGKOK
from app.config import get_settings
from app.services.peak_documents import load_seller_profile, quotation_html, quotation_pdf
from app.persistence.models import (
    Enquiry,
    EnquiryItem,
    EnquiryRequirement,
    Quotation,
    QuotationLine,
    QuotationVersion,
)

logger = logging.getLogger(__name__)
PdfExporter = Callable[[Path, Path], None]


def export_quotation_pdf_with_excel(workbook_path: Path, pdf_path: Path) -> None:
    if sys.platform != "win32":
        raise RuntimeError("Microsoft Excel is required to render quotation templates")
    powershell = shutil.which("powershell.exe")
    if powershell is None:
        raise RuntimeError("Windows PowerShell is required to render quotation PDFs")
    script = files("app").joinpath("render_quotation_pdf.ps1")
    try:
        with as_file(script) as script_path:
            result = subprocess.run(
                [
                    powershell,
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-STA",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script_path),
                    "-WorkbookPath",
                    str(workbook_path.resolve()),
                    "-PdfPath",
                    str(pdf_path.resolve()),
                ],
                capture_output=True,
                check=False,
                timeout=90,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "Excel quotation rendering could not start: %s", type(exc).__name__
        )
        raise RuntimeError("Excel could not render the quotation template") from None
    if result.returncode or not pdf_path.is_file():
        logger.warning(
            "Excel quotation rendering failed with exit code %s", result.returncode
        )
        raise RuntimeError("Excel could not render the quotation template")


def render_first_page_preview(pdf_path: Path, preview_path: Path) -> None:
    document = page = bitmap = None
    try:
        document = pdfium.PdfDocument(str(pdf_path))
        if len(document) == 0:
            raise RuntimeError("quotation PDF has no pages")
        page = document[0]
        bitmap = page.render(scale=1.5)
        preview = bitmap.to_pil().convert("RGB")
        background = preview.copy()
        background.paste("white", (0, 0, preview.width, preview.height))
        bounds = ImageChops.difference(preview, background).getbbox()
        if bounds:
            left, top, right, bottom = bounds
            preview = preview.crop((max(0, left - 20), max(0, top - 20),
                min(preview.width, right + 20), min(preview.height, bottom + 20)))
        preview.save(preview_path, format="PNG", optimize=True)
    except Exception as exc:
        logger.warning("Quotation preview rendering failed: %s", type(exc).__name__)
        raise RuntimeError("The quotation preview could not be rendered") from None
    finally:
        for resource in (bitmap, page, document):
            if resource is not None:
                resource.close()


class QuotationDocumentService:
    def __init__(
        self, factory: sessionmaker[Session], pdf_exporter: PdfExporter | None = None
    ) -> None:
        self.factory = factory
        self.pdf_exporter = pdf_exporter

    def generate(
        self, version_id: int, template: Path, output_dir: Path
    ) -> DocumentPaths:
        with self.factory() as session:
            version = session.get(QuotationVersion, version_id)
            quote = session.get(Quotation, version.quotation_id) if version else None
            enquiry = session.get(Enquiry, quote.enquiry_id) if quote else None
            enquiry_item = (
                session.scalar(
                    select(EnquiryItem)
                    .join(
                        QuotationLine, QuotationLine.enquiry_item_id == EnquiryItem.id
                    )
                    .where(QuotationLine.quotation_version_id == version_id)
                    .order_by(QuotationLine.line_no)
                    .limit(1)
                )
                if enquiry
                else None
            )
            requirement = (
                session.scalar(
                    select(EnquiryRequirement).where(
                        EnquiryRequirement.enquiry_item_id == enquiry_item.id
                    )
                )
                if enquiry_item
                else None
            )
            lines = session.scalars(
                select(QuotationLine)
                .where(QuotationLine.quotation_version_id == version_id)
                .order_by(QuotationLine.line_no)
            ).all()
            if version is None or quote is None or enquiry is None or not lines:
                raise ValueError("quotation version is incomplete")
            values = {
                "quote_number": quote.quote_number,
                "version": version.version_no,
                "request_id": enquiry.request_id,
                "customer": version.customer_name or "Fictional customer",
                "customer_email": enquiry.customer_email or "",
                "date": version.created_at.astimezone(BANGKOK).date().isoformat(),
                "status": version.status,
                "scope": self._scope_summary(requirement),
                "tax_status": version.tax_status, "vat_type": version.vat_type, "vat_amount": version.vat_amount,
                "grand_total": version.grand_total or version.line_total,
                "total": version.line_total,
            }
            line_values = [
                (
                    line.sku,
                    line.description,
                    line.quantity,
                    line.unit_selling_price,
                    line.line_total,
                )
                for line in lines
            ]
            if len(lines) > 1:
                values["scope"] = f"{len(lines)} requested items; specifications are shown on each line."
        output_dir.mkdir(parents=True, exist_ok=True)
        stem = f"{values['quote_number']}-V{values['version']}"
        xlsx_path = output_dir / f"{stem}.xlsx"
        pdf_path = output_dir / f"{stem}.pdf"
        preview_path = output_dir / f"{stem}-preview.png"
        workbook = load_workbook(template)
        sheet = workbook["Draft Quote"]
        sheet["A1"] = "DRAFT - NOT FOR CUSTOMER ISSUE"
        sheet["B5"], sheet["E5"] = values["quote_number"], values["version"]
        sheet["B6"], sheet["E6"] = (
            values["request_id"],
            str(values["status"]).replace("_", " "),
        )
        sheet["B7"], sheet["E7"] = values["customer"], values["date"]
        sheet["E8"] = ("No VAT" if values["tax_status"] == 2 else
            "VAT exempt" if values["vat_type"] == 1 else
            "VAT 0%" if values["vat_type"] == 2 else
            "7% VAT added" if values["tax_status"] == 0 else "7% VAT included")
        sheet["A10"] = values["scope"]
        scope_alignment = copy(sheet["A10"].alignment)
        scope_alignment.wrap_text = True
        sheet["A10"].alignment = scope_alignment
        sheet.row_dimensions[10].height = 34
        extra_rows = max(0, len(line_values) - 5)
        if extra_rows:
            merges = [str(region) for region in sheet.merged_cells.ranges if region.min_row >= 18]
            for region in merges:
                sheet.unmerge_cells(region)
            sheet.insert_rows(18, extra_rows)
            from openpyxl.worksheet.cell_range import CellRange
            for region in merges:
                shifted = CellRange(region)
                shifted.shift(row_shift=extra_rows)
                sheet.merge_cells(str(shifted))
            for row in range(18, 18 + extra_rows):
                for column in range(1, 7):
                    sheet.cell(row, column)._style = copy(sheet.cell(17, column)._style)
                sheet.row_dimensions[row].height = sheet.row_dimensions[17].height
        for row in range(13, 18 + extra_rows):
            for column in range(2, 7):
                sheet.cell(row, column).value = None
        for internal_row in (23, 25, 27, 29):
            sheet.cell(internal_row + extra_rows, 1).value = None
        sheet.cell(19 + extra_rows, 1, "ITEM TOTAL (THB)")
        sheet.cell(19 + extra_rows, 6, f"=SUM(F13:F{17 + extra_rows})")
        sheet.cell(20 + extra_rows, 1, "VAT (THB)")
        sheet.cell(20 + extra_rows, 6, values["vat_amount"])
        sheet.cell(21 + extra_rows, 1, {0: "Prices exclude VAT", 1: "Prices include VAT", 2: "No VAT"}[values["tax_status"]])
        sheet.cell(22 + extra_rows, 1, "GRAND TOTAL (THB)")
        sheet.cell(22 + extra_rows, 6, values["grand_total"])
        for row in (20, 22):
            row += extra_rows
            sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=5)
            sheet.cell(row, 1)._style = copy(sheet.cell(19 + extra_rows, 1)._style)
            sheet.cell(row, 6)._style = copy(sheet.cell(19 + extra_rows, 6)._style)
            sheet.row_dimensions[row].height = 22
        for offset, (sku, description, quantity, unit_price, total) in enumerate(
            line_values, start=13
        ):
            sheet.cell(offset, 1, offset - 12)
            sheet.cell(offset, 2, sku).data_type = "s"
            sheet.cell(offset, 3, description).data_type = "s"
            sheet.cell(offset, 4, quantity)
            sheet.cell(offset, 5, unit_price)
            sheet.cell(offset, 6, total)
        sheet.print_area = f"A1:F{30 + extra_rows}"
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0 if extra_rows else 1
        if extra_rows:
            sheet.print_title_rows = "1:12"
        sheet.page_margins.left = 0.25
        sheet.page_margins.right = 0.25
        sheet.page_margins.top = 0.35
        sheet.page_margins.bottom = 0.35
        workbook.calculation = CalcProperties(
            calcMode="auto", fullCalcOnLoad=True, forceFullCalc=True
        )
        workbook.save(xlsx_path)
        if self.pdf_exporter is not None:
            self.pdf_exporter(xlsx_path, pdf_path)
        else:
            config = get_settings()
            issued = version.created_at.astimezone(BANGKOK).date()
            visual = {"code": stem, "reference": values["request_id"],
                      "issuedDate": issued.strftime("%Y%m%d"),
                      "dueDate": (issued + timedelta(days=config.peak_quotation_valid_days)).strftime("%Y%m%d"),
                      "status": values["status"], "remark": values["scope"], "taxStatus": values["tax_status"],
                      "preTaxAmount": values["total"] - values["vat_amount"] if values["tax_status"] == 1 else values["total"],
                      "vatAmount": values["vat_amount"], "netAmount": values["grand_total"],
                      "products": [{"productCode": sku, "description": description, "quantity": quantity,
                                    "price": price, "discount": "0", "vatType": values["vat_type"]}
                                   for sku, description, quantity, price, total in line_values]}
            html = quotation_html(visual, preview=True, seller=load_seller_profile(config.quotation_seller_profile_file),
                                  customer={"name": values["customer"], "email": values["customer_email"]})
            pdf_path.write_bytes(quotation_pdf(html, preview=True))
        render_first_page_preview(pdf_path, preview_path)
        return DocumentPaths(xlsx=xlsx_path, pdf=pdf_path, preview=preview_path)

    @staticmethod
    def _scope_summary(requirement: EnquiryRequirement | None) -> str:
        values = []
        if requirement is not None:
            if requirement.category:
                values.append(requirement.category)
            if requirement.brand:
                values.append(requirement.brand)
            if requirement.cpu_family:
                values.append(requirement.cpu_family)
            if requirement.installed_ram_gb_min is not None:
                values.append(f"Installed RAM >= {requirement.installed_ram_gb_min} GB")
            if requirement.ssd_gb_min is not None:
                values.append(f"SSD >= {requirement.ssd_gb_min} GB")
            if requirement.os_edition:
                values.append(requirement.os_edition)
            if requirement.included_warranty_years_min is not None:
                values.append(
                    f"Included warranty >= {requirement.included_warranty_years_min} years"
                )
            if requirement.screen_size_inches is not None:
                values.append(f"{requirement.screen_size_inches}-inch screen")
        scope = " | ".join(values) if values else "Exact SKU as requested"
        return f"Scope / assumptions: {scope}"
