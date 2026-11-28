"""Persist interpretation separately from inventory evidence and commercial availability."""


def requirement_plan(requirements, original_text):
    serialized = requirements.model_dump(mode="json")
    hard = []
    for key, value in requirements.model_dump(mode="json", exclude_none=True,
            exclude={"raw_extraction", "preferences", "extra_constraints", "request_type"}).items():
        hard.append({"key": key, "value": value, "operator": ">=" if key.endswith("_min") else
            "<=" if key == "budget" else "=", "scope": "order" if key in {"quantity", "budget"} else "per_item"})
    hard.extend({"key": key, "value": value, "operator": "expression", "scope": "as_stated"}
        for key, value in serialized["extra_constraints"].items())
    return {"version": 1, "original_text": original_text, "hard_requirements": hard,
        "preferences": serialized["preferences"], "rule": "Missing inventory evidence is not missing customer intent"}
