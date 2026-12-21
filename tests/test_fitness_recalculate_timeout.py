"""The fitness score waits for one LLM call, which outlasts the request timeout on local models."""

import ast
from pathlib import Path


def _exempt_prefixes() -> tuple:
    tree = ast.parse(Path("app.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            getattr(target, "id", None) == "_TIMEOUT_EXEMPT_PREFIXES" for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("_TIMEOUT_EXEMPT_PREFIXES not found in app.py")


def test_recalculate_is_exempt_from_the_request_timeout():
    assert "/api/fitness_coach/recalculate".startswith(_exempt_prefixes())


def test_other_fitness_routes_keep_the_request_timeout():
    for path in ("/api/fitness_coach/dashboard", "/api/fitness_coach/notes", "/api/fitness_coach/files/x.md"):
        assert not path.startswith(_exempt_prefixes())
