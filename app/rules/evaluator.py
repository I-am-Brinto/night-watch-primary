import unicodedata


def _kind(value):
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "number"
    if isinstance(value, str):
        return "string"
    return None


def _fold(text):
    return unicodedata.normalize("NFC", text).lower()


def evaluate(node, facts):
    if "all" in node:
        return all(evaluate(child, facts) for child in node["all"])
    if "any" in node:
        return any(evaluate(child, facts) for child in node["any"])
    if "not" in node:
        return not evaluate(node["not"], facts)

    op = node["op"]
    actual = facts.get(node["fact"])

    if op == "is_missing":
        return actual is None

    kind = _kind(actual)
    if kind is None:
        return False
    expected = node["value"]

    if op in ("eq", "neq"):
        if _kind(expected) != kind:
            return False
        return (actual == expected) == (op == "eq")

    if op in ("gt", "gte", "lt", "lte"):
        if kind != "number" or _kind(expected) != "number":
            return False
        if op == "gt":
            return actual > expected
        if op == "gte":
            return actual >= expected
        if op == "lt":
            return actual < expected
        return actual <= expected

    if op in ("in", "not_in"):
        if not isinstance(expected, list):
            return False

        matched = any(
            _kind(item) == kind and actual == item
            for item in expected
        )

        return matched if op == "in" else not matched

    if op == "contains_any":
        if kind != "string":
            return False
        text = _fold(actual)
        return any(isinstance(w, str) and _fold(w) in text for w in expected)

    raise ValueError(f"unknown operator: {op}")
