"""Google search CLI; script discovery, captured-page Codex analysis, JSON output."""
import argparse
import html
import json
from decimal import Decimal
from pathlib import Path

from app.domain.schemas import RequirementSet
from app.services.google_supplier_search import GoogleSupplierSearch


def parser():
    p = argparse.ArgumentParser(description="Search Google through Serper API, scrape discovered pages and analyse products")
    p.add_argument("--requirements", type=Path, help="RequirementSet JSON file")
    p.add_argument("--exact-sku", default=None)
    p.add_argument("--category", default=None)
    p.add_argument("--brand", default=None)
    p.add_argument("--cpu", default=None)
    p.add_argument("--min-ram", type=int, default=None)
    p.add_argument("--min-ssd", type=int, default=None)
    p.add_argument("--quantity", type=int, default=1)
    p.add_argument("--budget", type=Decimal, default=None, help="Total THB for all units")
    p.add_argument("--os-edition", default=None)
    p.add_argument("--min-warranty", type=int, default=None)
    p.add_argument("--screen-size", type=Decimal, default=None)
    p.add_argument("--constraints", type=json.loads, default={}, help="Extra constraints JSON object")
    p.add_argument("--timeout", type=int, default=120)
    p.add_argument("--max-details", type=int, default=6)
    p.add_argument("--report", type=Path, help="Optional HTML evidence report with source links and analysis")
    return p


def requirements_from_args(args):
    if args.requirements:
        return RequirementSet.model_validate_json(args.requirements.read_text(encoding="utf-8-sig"))
    return RequirementSet(
        request_type="EXACT_SKU" if args.exact_sku else "SPECIFICATION",
        exact_sku=args.exact_sku, category=args.category, brand=args.brand,
        cpu_family=args.cpu, installed_ram_gb_min=args.min_ram, ssd_gb_min=args.min_ssd,
        quantity=args.quantity, budget=args.budget, os_edition=args.os_edition,
        included_warranty_years_min=args.min_warranty, screen_size_inches=args.screen_size,
        extra_constraints=args.constraints,
    )


def write_report(path, result, products):
    if path.suffix.lower() != ".html":
        raise ValueError("--report must be an .html file")
    if path.exists():
        raise ValueError("Evidence reports must not overwrite an existing file")
    sections = []
    urls = {offer["url"] for offer in result["offers"]}
    for product in products:
        if product.url not in urls or not product.evidence:
            continue
        sections.append(f'<h2>{html.escape(product.name)}</h2>'
                        f'<p>{html.escape(product.checked_at)}</p>'
                        f'<img style="max-width:100%" src="{product.evidence}" alt="Product page screenshot">')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('<!doctype html><meta charset="utf-8"><title>Google product search evidence</title>'
                    '<h1>Google product search evidence</h1><p>Published inventory and specification limits are included below.</p>'
                    '<pre style="white-space:pre-wrap">'
                    + html.escape(json.dumps(result, ensure_ascii=False, indent=2)) + '</pre>'
                    + ''.join(sections), encoding="utf-8")


def main():
    p = parser()
    args = p.parse_args()
    if not 1 <= args.max_details <= 30 or not 10 <= args.timeout <= 300:
        p.error("Use max-details 1..30 and timeout 10..300 seconds")
    try:
        requirements = requirements_from_args(args)
        if not requirements.exact_sku and not requirements.category:
            p.error("Specify --exact-sku or --category, or provide a requirements JSON file")
        if args.report and (args.report.exists() or args.report.suffix.lower() != ".html"):
            p.error("--report must be a new .html file")
        search = GoogleSupplierSearch(timeout_seconds=args.timeout, max_results=args.max_details)
        result = search.search(requirements)
        result["requirements"] = requirements.model_dump(mode="json", exclude={"raw_extraction"})
        if args.report:
            write_report(args.report, result, [])
            result["evidence_report"] = str(args.report.resolve())
        print(json.dumps(result, ensure_ascii=True, indent=2))
    except (ValueError, OSError) as exc:
        p.error(str(exc))


if __name__ == "__main__":
    main()
