from app.rules.evaluator import evaluate


def leaf(operator, value=None, fact="x"):
    return {"fact": fact, "op": operator, "value": value}


def test_missing_is_false_except_is_missing():
    for op in ("eq", "neq", "gt", "in", "not_in", "contains_any"):
        assert evaluate(leaf(op, [1] if "in" in op else 1), {}) is False
    assert evaluate(leaf("is_missing"), {"x": None}) is True


def test_strict_types():
    assert evaluate(leaf("eq", 1), {"x": True}) is False
    assert evaluate(leaf("neq", 1), {"x": "1"}) is False
    assert evaluate(leaf("gt", 5), {"x": 10**20}) is True


def test_membership_and_text():
    assert evaluate(leaf("not_in", ["a"]), {"x": "b"}) is True
    assert evaluate(leaf("contains_any", ["OTP"]), {"x": "send otp now"}) is True


def test_groups():
    assert evaluate({"all": []}, {}) is True
    assert evaluate({"any": []}, {}) is False
    assert evaluate({"not": leaf("eq", 1)}, {"x": 2}) is True


def test_not_in_with_type_mismatch():
    assert evaluate(leaf("not_in", ["1"]), {"x": 1}) is True
    assert evaluate(leaf("in", ["1"]), {"x": 1}) is False


def test_not_in_with_mixed_types():
    assert evaluate(leaf("not_in", ["1", True]), {"x": 2}) is True
    assert evaluate(leaf("in", ["1", 2]), {"x": 2}) is True


def test_empty_membership_lists():
    assert evaluate(leaf("in", []), {"x": 1}) is False
    assert evaluate(leaf("not_in", []), {"x": 1}) is True


def test_missing_and_null():
    assert evaluate(leaf("is_missing"), {}) is True
    assert evaluate(leaf("is_missing"), {"x": None}) is True
    assert evaluate(leaf("neq", 1), {"x": None}) is False


def test_contains_any_empty_list():
    assert evaluate(leaf("contains_any", []), {"x": "hello"}) is False
