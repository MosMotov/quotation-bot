import argparse
import hashlib
import json
import shutil
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from app.config import Settings
from app.parsers.codex_enquiries import CodexEnquiryParser


def differences(actual, expected, path=""):
    errors = []
    if isinstance(expected, dict):
        for key, value in expected.items():
            location = f"{path}.{key}" if path else key
            if not isinstance(actual, dict) or key not in actual:
                errors.append(f"{location}: missing")
            else:
                errors.extend(differences(actual[key], value, location))
        if path == "extra_constraints" and isinstance(actual, dict):
            errors.extend(f"{path}.{key}: unexpected constraint" for key in actual.keys() - expected.keys())
    elif isinstance(expected, list):
        if not any(not differences(actual, value, path) for value in expected):
            errors.append(f"{path}: {actual!r} is not an accepted value {expected!r}")
    elif isinstance(expected, (int, float)) and not isinstance(expected, bool):
        try:
            equal = actual is not None and not isinstance(actual, bool) and Decimal(str(actual)) == Decimal(str(expected))
        except InvalidOperation:
            equal = False
        if not equal:
            errors.append(f"{path}: expected {expected!r}, got {actual!r}")
    elif actual != expected:
        errors.append(f"{path}: expected {expected!r}, got {actual!r}")
    return errors


def evaluate(items, expected):
    if len(items) != len(expected):
        return [f"item count: expected {len(expected)}, got {len(items)}"]
    errors = []
    for index, (item, specification) in enumerate(zip(items, expected), 1):
        errors.extend(f"item {index}: {error}" for error in differences(item.model_dump(mode="json"), specification["requirements"]))
        questions = item.raw_extraction.get("clarification_questions", [])
        if specification.get("needs_clarification") and not questions:
            errors.append(f"item {index}: clarification required")
        words = specification.get("clarification_contains", [])
        if words and not any(word.casefold() in " ".join(questions).casefold() for word in words):
            errors.append(f"item {index}: clarification does not address the missing field")
    return errors


def load_suite(path):
    path = Path(path).resolve()
    suite = json.loads(path.read_text(encoding="utf-8"))
    if not suite.get("cases"):
        raise ValueError("Regression suite must contain image cases")
    for case in suite["cases"]:
        if not case.get("expected"):
            raise ValueError(f"Expected product lines are required: {case['id']}")
        image = (path.parent / case["image"]).resolve()
        if not image.is_relative_to(path.parent):
            raise ValueError("Fixture image must be inside the suite directory")
        if hashlib.sha256(image.read_bytes()).hexdigest() != case["image_sha256"]:
            raise ValueError(f"Fixture checksum changed: {case['id']}")
    return suite


def run_suite(parser, manifest, *, candidate=False, repeat=1, output=None):
    if repeat < 1:
        raise ValueError("repeat must be at least 1")
    manifest = Path(manifest).resolve()
    suite = load_suite(manifest)
    contract = parser.contract()
    matches = contract == suite["approved_contract"]
    if not matches and not candidate:
        raise ValueError("Model, effort, prompt or schema differs from the approved contract; use --candidate to evaluate an intentional change")
    report = {"started_at": datetime.now(timezone.utc).isoformat(), "contract": contract,
              "approved_contract": suite["approved_contract"], "baseline_match": matches,
              "suite_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(), "results": [],
              "total_runs": len(suite["cases"]) * 2 * repeat, "complete": False, "passed": False}
    for iteration in range(1, repeat + 1):
        for case in suite["cases"]:
            for mode in ("with_catalogue", "without_catalogue"):
                source = {**case.get("email", {}), "catalogue_context": suite["catalogue_context"] if mode == "with_catalogue" else {},
                          "image_attachments": [{"stored_path": str(manifest.parent / case["image"]), "sha256": case["image_sha256"]}]}
                result = {"case": case["id"], "mode": mode, "iteration": iteration}
                try:
                    items = parser.parse_many(source)
                    result.update(actual=[item.model_dump(mode="json") for item in items], errors=evaluate(items, case["expected"]))
                except Exception as error:
                    result.update(errors=[f"{type(error).__name__}: {error}"])
                result["passed"] = not result["errors"]
                report["results"].append(result)
                report["completed_runs"] = len(report["results"])
                report["complete"] = report["completed_runs"] == report["total_runs"]
                report["passed"] = report["complete"] and all(row["passed"] for row in report["results"])
                if report["complete"]:
                    report["completed_at"] = datetime.now(timezone.utc).isoformat()
                if output:
                    target = Path(output)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"{'PASS' if result['passed'] else 'FAIL'} {case['id']} / {mode} / run {iteration}", flush=True)
    return report


def main():
    args = argparse.ArgumentParser(description="Read-only enquiry image regression gate; does not send messages or create quotations")
    args.add_argument("--manifest", type=Path, default=Path("tests/fixtures/enquiry_images/manifest.json"))
    args.add_argument("--output", type=Path, default=Path("data/enquiry-ai-eval.json"))
    args.add_argument("--model")
    args.add_argument("--reasoning-effort", choices=["low", "medium", "high", "xhigh"])
    args.add_argument("--candidate", action="store_true")
    args.add_argument("--repeat", type=int, default=1)
    options = args.parse_args()
    if options.repeat < 1:
        args.error("--repeat must be at least 1")
    settings = Settings()
    parser = CodexEnquiryParser(shutil.which(settings.codex_cli_path) or settings.codex_cli_path,
        settings.codex_timeout_seconds, model=options.model or settings.codex_enquiry_model,
        reasoning_effort=options.reasoning_effort or settings.codex_enquiry_reasoning_effort)
    try:
        report = run_suite(parser, options.manifest, candidate=options.candidate, repeat=options.repeat, output=options.output)
    except (ValueError, OSError) as error:
        args.exit(1, f"{error}\n")
    args.exit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
