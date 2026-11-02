"""Bounded AND/OR expansion preserving explicit capability groups."""
import re


def specification_branches(text, *, slash_or=False):
    if len(text) > 2048:
        return None
    separator = r"(\(|\)|\band\b|\bor\b|และ|หรือ" + (r"|/" if slash_or else "") + r")"
    tokens = [part.strip() for part in re.split(separator, text, flags=re.I) if part.strip()]
    if not tokens or len(tokens) > 128:
        return None
    tokens = [{"และ": "and", "หรือ": "or", "/": "or"}.get(token.casefold(), token) for token in tokens]
    position = 0

    def combine(left, right, operator):
        if operator == "or":
            result = left + right
        else:
            if len(left) * len(right) > 32:
                raise ValueError
            result = [f"{first} and {second}" for first in left for second in right]
        if len(result) > 32:
            raise ValueError
        return result

    def group(depth):
        nonlocal position
        if depth > 12:
            raise ValueError
        result, operator = None, None
        while position < len(tokens) and tokens[position] != ")":
            token = tokens[position]
            if token.casefold() in {"and", "or"}:
                raise ValueError
            position += 1
            if token == "(":
                value = group(depth + 1)
                if position >= len(tokens) or tokens[position] != ")":
                    raise ValueError
                position += 1
            else:
                value = [token]
            result = value if result is None else combine(result, value, operator)
            if position == len(tokens) or tokens[position] == ")":
                break
            next_operator = tokens[position].casefold()
            if next_operator in {"and", "or"}:
                position += 1
                if position == len(tokens) or tokens[position] == ")":
                    raise ValueError
            else:
                # Adjacent qualifier groups, e.g. NVMe (PCIe 4.0), require both.
                next_operator = "and"
            if operator is not None and operator != next_operator:
                # Natural-language mixed operators need grouping; do not guess precedence.
                raise ValueError
            operator = next_operator
        if result is None:
            raise ValueError
        return result

    try:
        result = group(0)
        return result if position == len(tokens) else None
    except ValueError:
        return None
