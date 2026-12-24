"""Struktur von .github/workflows/pr-ci.yml.

Der Pfadfilter entscheidet, welche Suiten ein PR ueberhaupt startet. Fehlt
einem Dienst ein Filter oder ein Pfad, auf den seine Tests bauen, wird der
Job uebersprungen -- und ein uebersprungener Job meldet sich wie ein
bestandener. Diese Tests pruefen nur die Datei, nicht GitHub.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

import yaml

from check_weave_mark import CSS_COPIES, MARK_COPIES
from test_service_copies_sync import COMPARED_FILES

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOW = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "pr-ci.yml").read_text(encoding="utf-8"))
JOBS = WORKFLOW["jobs"]
SERVICES = sorted(p.name for p in (REPO_ROOT / "services").iterdir() if p.is_dir() and not p.name.startswith("."))


def _filters() -> dict[str, list[str]]:
    step = next(s for s in JOBS["changes"]["steps"] if s.get("id") == "filter")
    return yaml.safe_load(step["with"]["filters"])


def test_helm_is_installed_before_the_platform_tests() -> None:
    names = [step.get("name", "") for step in JOBS["platform"]["steps"]]
    runs = [step.get("run", "") for step in JOBS["platform"]["steps"]]
    tests = next(i for i, run in enumerate(runs) if "scripts/tests" in run)
    assert names.index("Install Helm") < tests


def test_every_service_has_a_filter_and_a_gated_job() -> None:
    filters = _filters()
    outputs = JOBS["changes"]["outputs"]
    for service in SERVICES:
        assert f"services/{service}/**" in filters[service], service
        assert outputs[service] == f"${{{{ steps.filter.outputs.{service} }}}}", service
        assert f"needs.changes.outputs.{service} == 'true'" in JOBS[service]["if"], service


def test_service_filters_include_the_workflow_and_the_contracts() -> None:
    filters = _filters()
    for name in [*SERVICES, "platform"]:
        assert ".github/workflows/**" in filters[name], name
        assert "contracts/**" in filters[name], name
    for name in ("tools", "runtime"):
        assert "scripts/weave_config.py" in filters[name], name
    assert "docs/betrieb.md" in filters["tools"]


def test_filters_cover_the_foreign_files_the_suites_read() -> None:
    filters = _filters()
    for name, paths in {
        "ingest": ["docs/betrieb.md", "deploy/charts/weave/templates/_helpers.tpl"],
        "api": ["services/ingest/backend/app/schemas/technical_identities.py"],
        "runtime": ["services/retrieval/backend/eval/golden.example.yaml"],
        "platform": [
            "docs/betrieb.md", "services/ingest/backend/worker.Dockerfile",
            "services/knowledge/backend/alembic/versions/0014_retrieval_read_grants.py",
        ],
    }.items():
        for path in paths:
            assert (REPO_ROOT / path).is_file(), path
            assert path in filters[name], (name, path)


def test_platform_filter_covers_the_weave_mark_copies() -> None:
    platform = _filters()["platform"]
    assert "packages/**" in platform
    for copy in (*MARK_COPIES, *CSS_COPIES):
        assert copy.relative_to(REPO_ROOT).as_posix() in platform, copy


def test_platform_filter_covers_the_compared_service_copies() -> None:
    platform = _filters()["platform"]
    for relative in COMPARED_FILES:
        path = PurePosixPath("services", relative.as_posix())
        assert any(path.match(pattern) for pattern in platform), path


def test_ci_ok_aggregates_every_job() -> None:
    ci_ok = JOBS["ci-ok"]
    assert set(ci_ok["needs"]) == set(JOBS) - {"ci-ok"}
    assert ci_ok["if"].replace(" ", "") == "${{always()}}"
