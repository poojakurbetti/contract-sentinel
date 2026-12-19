"""Robustness tests: the matcher engine must never crash, whatever it is given.

These are seeded random ("fuzz") tests: thousands of random JSON values are matched
against random specs. A crash, or an example that fails its own spec, is a bug.
"""

from __future__ import annotations

import json
import random

import pytest

from contractsentinel import matchers
from contractsentinel.contract import Contract, ContractError, lint_text
from contractsentinel.matchers import MISSING, example_of, infer_spec, lint, match
from contractsentinel.schema import contract_json_schema, schema_errors

SEEDS = range(60)


def random_json(rng: random.Random, depth: int = 0):
    kinds = ["null", "bool", "int", "float", "str"] + (["list", "dict"] if depth < 3 else [])
    kind = rng.choice(kinds)
    if kind == "null":
        return None
    if kind == "bool":
        return rng.random() < 0.5
    if kind == "int":
        return rng.randint(-1000, 1000)
    if kind == "float":
        return rng.uniform(-1e6, 1e6)
    if kind == "str":
        return rng.choice(["", "x", "lamp", "2026-01-01T00:00:00Z", "user@example.com", "ünïcødé", "$5.00", "{}"])
    if kind == "list":
        return [random_json(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    return {rng.choice(["id", "name", "type", "$weird", "items", "a b"]): random_json(rng, depth + 1) for _ in range(rng.randint(0, 4))}


def random_spec(rng: random.Random, depth: int = 0):
    """A random *valid* spec together with nothing else (its example is generated)."""
    choice = rng.randint(0, 11 if depth < 3 else 7)
    if choice == 0:
        return {"$type": rng.choice(["string", "integer", "number", "boolean", "any"])}
    if choice == 1:
        return {"$type": "integer", "$min": 0, "$max": 100}
    if choice == 2:
        return {"$format": rng.choice(sorted(matchers.FORMATS))}
    if choice == 3:
        return {"$enum": ["A", "B", 3]}
    if choice == 4:
        return {"$regex": "^[a-z]+$", "$example": "abc"}
    if choice == 5:
        return {"$type": "string", "$nullable": True}
    if choice == 6:
        return rng.choice(["literal", 7, True, None])
    if choice == 7:
        return {"$like": random_json(rng, 2)}
    if choice == 8:
        fields = {f"f{i}": random_spec(rng, depth + 1) for i in range(rng.randint(0, 3))}
        if fields and rng.random() < 0.5:
            key = next(iter(fields))
            spec = fields[key] if matchers.is_matcher(fields[key]) else {"$equals": fields[key]}
            fields[key] = {**spec, "$optional": True}
        return fields
    if choice == 9:
        return {"$eachLike": random_spec(rng, depth + 1), "$minItems": rng.randint(0, 2)}
    if choice == 10:
        return {"$oneOf": [random_spec(rng, depth + 1), random_spec(rng, depth + 1)]}
    return [random_spec(rng, depth + 1) for _ in range(rng.randint(0, 2))]


@pytest.mark.parametrize("seed", SEEDS)
def test_match_never_crashes_on_random_values(seed):
    rng = random.Random(seed)
    for _ in range(150):
        spec, value = random_spec(rng), random_json(rng)
        mismatches = match(spec, value)
        assert isinstance(mismatches, list)
        for m in mismatches:
            assert m.path.startswith("$")
            json.dumps(m.to_dict(), default=str)  # always serialisable
            assert str(m)


@pytest.mark.parametrize("seed", SEEDS)
def test_generated_examples_satisfy_their_own_spec(seed):
    rng = random.Random(1000 + seed)
    for _ in range(100):
        spec = random_spec(rng)
        example = example_of(spec)
        if example is MISSING:
            continue
        assert match(spec, example) == [], f"example {example!r} fails its spec {spec!r}"


@pytest.mark.parametrize("seed", SEEDS)
def test_inferred_specs_accept_every_sample(seed):
    rng = random.Random(2000 + seed)
    for _ in range(40):
        samples = [random_json(rng) for _ in range(rng.randint(1, 5))]
        spec = infer_spec(samples)
        assert lint(spec) == [] or all("$regex" in p for p in lint(spec))
        for sample in samples:
            assert match(spec, sample) == [], f"inferred {spec!r} rejects its own sample {sample!r}"


def test_lint_never_crashes_on_garbage():
    rng = random.Random(7)
    for _ in range(500):
        assert isinstance(lint(random_json(rng)), list)


def test_mismatch_limit_protects_against_huge_payloads():
    spec = {"$eachLike": {"$type": "integer"}}
    mismatches = match(spec, ["x"] * 10_000)
    assert len(mismatches) == matchers.MatchOptions().max_mismatches


def test_deeply_nested_values_do_not_crash():
    value: object = 1
    spec: object = {"$type": "integer"}
    for _ in range(200):
        value = {"child": value}
        spec = {"child": spec}
    assert match(spec, value) == []


@pytest.mark.parametrize(
    "text, expected",
    [
        ("consumer: [unclosed", "not valid YAML"),
        ("- just\n- a list\n", "schema"),
        ("consumer: a\nprovider: b\ninteractions:\n  - request: {methd: GET, path: /a}\n    response: {status: 200}\n", "did you mean 'method'"),
        ("consumer: a\nprovider: b\ninteractions:\n  - request: {path: a}\n    response: {status: 200}\n", "path"),
        ("consumer: a\nprovider: b\ninteractions:\n  - request: {path: /a}\n    response: {status: 42}\n", "status"),
        ("consumer: a\nprovider: b\n", "no interactions"),
        ("contractsentinel: 9\nconsumer: a\nprovider: b\n", "contractsentinel"),
    ],
)
def test_lint_text_reports_problems_clearly(text, expected):
    problems = lint_text(text)
    assert problems, "expected at least one problem"
    assert any(expected in p for p in problems), problems


def test_unknown_keys_are_rejected_with_suggestions():
    with pytest.raises(ContractError, match="did you mean 'interactions'"):
        Contract.from_dict({"consumer": "a", "provider": "b", "interaction": []})
    with pytest.raises(ContractError, match="unknown key 'bodyy'"):
        Contract.from_dict(
            {"consumer": "a", "provider": "b",
             "interactions": [{"request": {"path": "/"}, "response": {"status": 200, "bodyy": {}}}]}
        )
    with pytest.raises(ContractError, match="did you mean 'payload'"):
        Contract.from_dict({"consumer": "a", "provider": "b", "messages": [{"id": "m", "payloads": {}}]})


def test_json_schema_accepts_every_example_contract():
    from pathlib import Path

    import yaml

    files = list(Path("examples").rglob("*.yaml"))
    contracts = [f for f in files if "contractsentinel:" in f.read_text() or "\nconsumer:" in f.read_text()]
    assert contracts, "expected example contracts"
    for path in contracts:
        data = yaml.safe_load(path.read_text())
        if not isinstance(data, dict) or "consumer" not in data:
            continue
        assert schema_errors(data) == [], f"{path}: {schema_errors(data)}"
        assert lint_text(path.read_text()) == [], f"{path}: {lint_text(path.read_text())}"


def test_json_schema_is_valid_draft_2020_12():
    from jsonschema import Draft202012Validator

    Draft202012Validator.check_schema(contract_json_schema())


def test_json_schema_and_parser_agree_on_matcher_keys():
    schema_keys = set(contract_json_schema()["$defs"]["matcher"]["propertyNames"]["enum"])
    assert schema_keys == set(matchers.MATCHER_KEYS) | {"$ref"}  # $ref is resolved at load time


@pytest.mark.parametrize(
    "pattern",
    [
        r"^[A-Z]{2,8}-[0-9]{4}$",
        r"^/products/\d+$",
        r"(foo|bar)-\w+",
        r"[^abc]{3}",
        r"^\S+@\S+\.\S+$",
        r"^v[0-9]+(\.[0-9]+){2}$",
        r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        r"a{0}b?c*",
    ],
)
def test_regex_examples_are_generated_and_match(pattern):
    import re

    value = matchers.example_for_regex(pattern)
    assert value is not None and re.fullmatch(pattern, value)
    spec = {"$regex": pattern}
    assert match(spec, example_of(spec)) == []
    assert lint(spec) == []


@pytest.mark.parametrize("pattern", [r"(a)\1x", "[", r"(?=a)b"])
def test_regex_example_generation_fails_safely(pattern):
    assert matchers.example_for_regex(pattern) is None
