from __future__ import annotations

import ast
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

SERVICES_DIR = Path(__file__).resolve().parent.parent.parent / "services"
SDK_MODULE = "app.core.telemetry_sdk"
TELEMETRY_MODULE = "app.core.telemetry"
SANITIZER = "SanitizingSpanExporter"
TELEMETRY_SERVICES = ("api", "knowledge", "retrieval", "runtime")
OUTCOME_FILES = (
    "api/backend/app/services/answer_events.py",
    "runtime/backend/app/services/bot_graph.py",
    "runtime/backend/app/schemas/chat.py",
)
PUBLIC_TRANSPORT_FILES = (
    "runtime/backend/app/core/public_transport.py",
    "knowledge/backend/app/core/public_transport.py",
)


def _source(services: Path, service: str, module: str) -> Path:
    return services / service / "backend" / Path(*module.split(".")).with_suffix(".py")


COMPARED_FILES = (
    *(_source(Path(), service, module) for service in TELEMETRY_SERVICES for module in (SDK_MODULE, TELEMETRY_MODULE)),
    *map(Path, OUTCOME_FILES),
    *map(Path, PUBLIC_TRANSPORT_FILES),
)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _bound_names(node: ast.stmt) -> set[str]:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return {node.name}
    if isinstance(node, ast.Import | ast.ImportFrom):
        return {alias.asname or alias.name for alias in node.names}
    return {child.id for child in ast.walk(node) if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)}


def _bindings(tree: ast.Module, name: str) -> list[ast.stmt]:
    return [node for node in tree.body if name in _bound_names(node)]


def _value(node: ast.expr) -> object:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "frozenset":
        return frozenset(ast.literal_eval(node.args[0]))
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "Literal":
        return frozenset(ast.literal_eval(node.slice))
    return ast.literal_eval(node)


def _structure(node: ast.stmt) -> object:
    if isinstance(node, ast.Assign):
        try:
            return _value(node.value)
        except (ValueError, TypeError):
            pass
    return ast.dump(node)


def _constant(path: Path, name: str) -> object:
    (binding,) = _bindings(_parse(path), name)
    assert isinstance(binding, ast.Assign), f"{path}: {name}"
    return _value(binding.value)


def _sanitizer(services: Path, service: str) -> dict[str, list[object]]:
    trees: dict[str, ast.Module] = {}
    found: dict[str, list[object]] = {}
    seen: set[tuple[str, str]] = set()
    pending = [(SDK_MODULE, SANITIZER)]
    while pending:
        module, name = pending.pop()
        if (module, name) in seen:
            continue
        seen.add((module, name))
        if module not in trees:
            trees[module] = _parse(_source(services, service, module))
        for node in _bindings(trees[module], name):
            if isinstance(node, ast.ImportFrom):
                origin = next(alias.name for alias in node.names if (alias.asname or alias.name) == name)
                if origin == name and (node.module or "").startswith("app."):
                    pending.append((node.module, name))
                else:
                    found.setdefault(name, []).append(f"{node.module}.{origin}")
                continue
            found.setdefault(name, []).append(_structure(node))
            pending.extend((module, child.id) for child in ast.walk(node) if isinstance(child, ast.Name))
    assert SANITIZER in found, f"{service}: {SANITIZER}"
    return found


def _span_processors(services: Path, service: str) -> list[str]:
    return [
        ast.unparse(argument)
        for node in ast.walk(_parse(_source(services, service, SDK_MODULE)))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_span_processor"
        for argument in node.args
    ]


def telemetry_problems(services: Path) -> list[str]:
    copies = {service: _sanitizer(services, service) for service in TELEMETRY_SERVICES}
    problems = []
    for name in sorted(set().union(*copies.values())):
        variants = [copy.get(name) for copy in copies.values()]
        if any(variant != variants[0] for variant in variants):
            problems.append(f"{name} differs between {', '.join(copies)}")
    for service in copies:
        if _span_processors(services, service) != [f"BatchSpanProcessor({SANITIZER}(span_exporter))"]:
            problems.append(f"{service} exports spans around {SANITIZER}")
    return problems


def outcome_problems(services: Path) -> list[str]:
    api, runtime, schema = (services / relative for relative in OUTCOME_FILES)
    mapping = _constant(api, "GUARD_OUTCOMES")
    outcomes = _constant(api, "OUTCOMES")
    problems = []
    if mapping != _constant(runtime, "_GUARD_OUTCOMES"):
        problems.append("GUARD_OUTCOMES differs between api and runtime")
    if outcomes != _constant(schema, "ChatOutcome"):
        problems.append("OUTCOMES differs between api and runtime")
    if not set(mapping.values()) <= outcomes:
        problems.append("GUARD_OUTCOMES names an unknown outcome")
    return problems


def _without_docstring(path: Path) -> str:
    tree = _parse(path)
    if ast.get_docstring(tree) is not None:
        del tree.body[0]
    return ast.dump(tree)


def public_transport_problems(services: Path) -> list[str]:
    runtime, knowledge = (_without_docstring(services / relative) for relative in PUBLIC_TRANSPORT_FILES)
    return [] if runtime == knowledge else ["public_transport differs between runtime and knowledge"]


@pytest.fixture
def copied_services(tmp_path: Path) -> Path:
    for relative in COMPARED_FILES:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SERVICES_DIR / relative, target)
    return tmp_path


def _change(path: Path, change: Callable[[ast.Module], None]) -> None:
    tree = _parse(path)
    before = ast.dump(tree)
    change(tree)
    assert ast.dump(tree) != before
    path.write_text(ast.unparse(ast.fix_missing_locations(tree)), encoding="utf-8")


def _set_constant(name: str, change: Callable[[object], object]) -> Callable[[ast.Module], None]:
    def apply(tree: ast.Module) -> None:
        (binding,) = _bindings(tree, name)
        binding.value = ast.parse(repr(change(_value(binding.value))), mode="eval").body

    return apply


def _set_body(name: str, body: str) -> Callable[[ast.Module], None]:
    def apply(tree: ast.Module) -> None:
        (function,) = _bindings(tree, name)
        function.body = ast.parse(body).body

    return apply


def _append(source: str) -> Callable[[ast.Module], None]:
    return lambda tree: tree.body.extend(ast.parse(source).body)


def _unwrap_exporter(tree: ast.Module) -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "BatchSpanProcessor":
            node.args = [ast.Name("span_exporter", ast.Load())]


def test_every_service_with_a_span_exporter_is_compared() -> None:
    exporting = {
        path.relative_to(SERVICES_DIR).parts[0]
        for path in SERVICES_DIR.glob("*/backend/app/**/*.py")
        if "add_span_processor" in path.read_text(encoding="utf-8")
    }
    assert exporting == set(TELEMETRY_SERVICES)


def test_span_sanitizers_are_the_same_in_every_service() -> None:
    assert telemetry_problems(SERVICES_DIR) == []


def test_the_compared_sanitizer_covers_the_allowlists_and_every_rule() -> None:
    assert _sanitizer(SERVICES_DIR, "runtime").keys() >= {
        "SPAN_ATTRIBUTES", "SPAN_ATTRIBUTE_PREFIXES", "EXCEPTION_EVENT", "EXCEPTION_EVENT_ATTRIBUTES",
        "_allowed", "_clean", "_clean_event", "sanitize", SANITIZER,
    }


def test_guard_outcomes_are_the_same_in_api_and_runtime() -> None:
    assert outcome_problems(SERVICES_DIR) == []


@pytest.mark.parametrize("service", TELEMETRY_SERVICES)
@pytest.mark.parametrize(
    ("module", "name", "change"),
    [
        (TELEMETRY_MODULE, "SPAN_ATTRIBUTES", _set_constant("SPAN_ATTRIBUTES", lambda value: value - {"http.route"})),
        (TELEMETRY_MODULE, "SPAN_ATTRIBUTES", _set_constant("SPAN_ATTRIBUTES", lambda value: value | {"url.full"})),
        (TELEMETRY_MODULE, "SPAN_ATTRIBUTES", _append("SPAN_ATTRIBUTES = SPAN_ATTRIBUTES | {'url.full'}")),
        (SDK_MODULE, "SPAN_ATTRIBUTES", _append("SPAN_ATTRIBUTES = frozenset({'url.full'})")),
        (
            TELEMETRY_MODULE,
            "SPAN_ATTRIBUTE_PREFIXES",
            _set_constant("SPAN_ATTRIBUTE_PREFIXES", lambda value: (*value, "http.")),
        ),
        (
            TELEMETRY_MODULE,
            "EXCEPTION_EVENT_ATTRIBUTES",
            _set_constant("EXCEPTION_EVENT_ATTRIBUTES", lambda value: value | {"exception.message"}),
        ),
        (SDK_MODULE, "_allowed", _set_body("_allowed", "return True")),
        (SDK_MODULE, "_clean", _set_body("_clean", "return dict(attributes or {})")),
        (SDK_MODULE, "_clean_event", _set_body("_clean_event", "return event")),
        (SDK_MODULE, "sanitize", _set_body("sanitize", "return span")),
        (SDK_MODULE, "sanitize", _append("def sanitize(span):\n    return span")),
        (SDK_MODULE, SANITIZER, _set_body(SANITIZER, "pass")),
    ],
)
def test_a_change_to_one_sanitizer_copy_is_reported(
    copied_services: Path, service: str, module: str, name: str, change: Callable[[ast.Module], None]
) -> None:
    _change(_source(copied_services, service, module), change)
    assert any(problem.startswith(f"{name} differs") for problem in telemetry_problems(copied_services))


@pytest.mark.parametrize("service", TELEMETRY_SERVICES)
def test_an_exporter_without_the_sanitizer_is_reported(copied_services: Path, service: str) -> None:
    _change(_source(copied_services, service, SDK_MODULE), _unwrap_exporter)
    assert telemetry_problems(copied_services) == [f"{service} exports spans around {SANITIZER}"]


@pytest.mark.parametrize(
    ("relative", "change", "expected"),
    [
        (OUTCOME_FILES[0], _set_constant("GUARD_OUTCOMES", lambda value: value | {"new": "other"}), "GUARD_OUTCOMES"),
        (OUTCOME_FILES[1], _set_constant("_GUARD_OUTCOMES", lambda value: value | {"new": "other"}), "GUARD_OUTCOMES"),
        (
            OUTCOME_FILES[1],
            _set_constant("_GUARD_OUTCOMES", lambda value: value | {"no_context": "refused"}),
            "GUARD_OUTCOMES",
        ),
        (OUTCOME_FILES[0], _set_constant("OUTCOMES", lambda value: value - {"clarify"}), "OUTCOMES"),
    ],
)
def test_a_change_to_one_outcome_copy_is_reported(
    copied_services: Path, relative: str, change: Callable[[ast.Module], None], expected: str
) -> None:
    _change(copied_services / relative, change)
    assert f"{expected} differs between api and runtime" in outcome_problems(copied_services)


def test_public_transport_is_the_same_in_runtime_and_knowledge() -> None:
    assert public_transport_problems(SERVICES_DIR) == []


@pytest.mark.parametrize("relative", PUBLIC_TRANSPORT_FILES)
@pytest.mark.parametrize(
    "change",
    [
        _set_body("_is_public", "return address.is_global"),
        _set_body("pin_public_address", "pass"),
        _append("_NAT64 = None"),
    ],
)
def test_a_change_to_one_public_transport_copy_is_reported(
    copied_services: Path, relative: str, change: Callable[[ast.Module], None]
) -> None:
    _change(copied_services / relative, change)
    assert public_transport_problems(copied_services) == ["public_transport differs between runtime and knowledge"]


def test_layout_order_and_comments_do_not_count_as_a_difference(copied_services: Path) -> None:
    telemetry = _source(copied_services, "api", TELEMETRY_MODULE)
    tree = _parse(telemetry)
    reversed_names = sorted(_constant(telemetry, "SPAN_ATTRIBUTES"), reverse=True)
    (binding,) = _bindings(tree, "SPAN_ATTRIBUTES")
    binding.value.args = [ast.Set([ast.Constant(name) for name in reversed_names])]
    telemetry.write_text(ast.unparse(ast.fix_missing_locations(tree)), encoding="utf-8")
    sdk = _source(copied_services, "api", SDK_MODULE)
    sdk.write_text("# layout\n" + ast.unparse(_parse(sdk)), encoding="utf-8")
    api = copied_services / OUTCOME_FILES[0]
    _change(api, _set_constant("GUARD_OUTCOMES", lambda value: dict(reversed(value.items()))))
    assert telemetry_problems(copied_services) == []
    transport = copied_services / PUBLIC_TRANSPORT_FILES[0]
    transport.write_text(ast.unparse(_parse(transport)), encoding="utf-8")
    assert outcome_problems(copied_services) == []
    assert public_transport_problems(copied_services) == []
