"""Render-Tests fuer die Haertung des eigenstaendigen Weave-Ingest-Charts
(services/ingest/charts/weave-ingest): NetworkPolicies, Pod-Haertung,
Pflicht-Auth fuer Redis, TLS zur Datenbank, oeffentliche Ingress-Pfade und
der Pre-Install-Migrationshook.

Uebersprungen, wenn helm nicht im PATH ist.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CHART = REPO_ROOT / "services" / "ingest" / "charts" / "weave-ingest"
BASE = (
    "database.host=postgres",
    "database.passwordSecret.name=db",
    "auth.secretKey.existingSecret=auth",
    "redis.auth.existingSecret=redis-auth",
)
SELECTOR = {"app.kubernetes.io/name": "weave-ingest", "app.kubernetes.io/instance": "t"}

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm nicht im PATH")


def _render(*sets: str, values_file: Path | None = None) -> subprocess.CompletedProcess:
    cmd = ["helm", "template", "t", str(CHART)]
    if values_file is not None:
        cmd += ["-f", str(values_file)]
    for value in (*BASE, *sets):
        cmd += ["--set", value]
    return subprocess.run(cmd, capture_output=True, text=True)


def _docs(*sets: str, values_file: Path | None = None) -> list[dict]:
    proc = _render(*sets, values_file=values_file)
    assert proc.returncode == 0, proc.stderr
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def _by_kind(docs: list[dict], kind: str) -> dict[str, dict]:
    return {doc["metadata"]["name"]: doc for doc in docs if doc["kind"] == kind}


def _pod_specs(docs: list[dict]) -> dict[str, dict]:
    return {
        doc["metadata"]["name"]: doc["spec"]["template"]["spec"]
        for doc in docs
        if doc["kind"] in ("Deployment", "Job")
    }


def _env(pod_spec: dict) -> dict[str, dict]:
    return {e["name"]: e for e in pod_spec["containers"][0].get("env", [])}


def test_network_policies_deny_by_default_and_open_only_the_call_graph() -> None:
    policies = _by_kind(_docs(), "NetworkPolicy")
    assert set(policies) == {
        "t-weave-ingest-default-deny-ingress",
        "t-weave-ingest-frontend",
        "t-weave-ingest-backend",
        "t-weave-ingest-redis",
    }

    deny = policies["t-weave-ingest-default-deny-ingress"]["spec"]
    assert deny["podSelector"] == {"matchLabels": SELECTOR}
    assert deny["policyTypes"] == ["Ingress"]
    assert "ingress" not in deny

    for component in ("frontend", "backend"):
        spec = policies[f"t-weave-ingest-{component}"]["spec"]
        assert spec["podSelector"] == {"matchLabels": {**SELECTOR, "app.kubernetes.io/component": component}}
        # Oeffentliche Komponenten: nur der http-Port, von jeder Quelle.
        assert spec["ingress"] == [{"ports": [{"port": "http", "protocol": "TCP"}]}]

    redis = policies["t-weave-ingest-redis"]["spec"]
    assert redis["podSelector"] == {"matchLabels": {**SELECTOR, "app.kubernetes.io/component": "redis"}}
    assert redis["ingress"] == [{
        "from": [{"podSelector": {
            "matchLabels": SELECTOR,
            "matchExpressions": [{
                "key": "app.kubernetes.io/component", "operator": "In", "values": ["backend", "worker"],
            }],
        }}],
        "ports": [{"port": "redis", "protocol": "TCP"}],
    }]


def test_network_policy_ports_match_container_port_names() -> None:
    docs = _docs()
    pods = _pod_specs(docs)
    for component, port in (("frontend", "http"), ("backend", "http"), ("redis", "redis")):
        names = [p["name"] for p in pods[f"t-weave-ingest-{component}"]["containers"][0]["ports"]]
        assert port in names, (component, names)


def test_external_redis_has_no_bundled_redis_policy() -> None:
    docs = _docs("redis.enabled=false", "redis.host=redis.example", "redis.auth.existingSecret=redis-auth")
    assert "t-weave-ingest-redis" not in _by_kind(docs, "NetworkPolicy")


def test_external_redis_without_auth_fails() -> None:
    proc = _render("redis.enabled=false", "redis.host=redis.example", "redis.auth.existingSecret=")
    assert proc.returncode != 0
    assert "redis.auth.existingSecret" in proc.stderr


def test_external_redis_uses_existing_secret_and_renders_stably() -> None:
    sets = ("redis.enabled=false", "redis.host=redis.example", "redis.auth.existingSecret=redis-auth")
    first, second = _render(*sets), _render(*sets)
    assert first.returncode == 0, first.stderr
    # Kein zufaellig erzeugtes Passwort: zwei Renderings sind identisch.
    assert first.stdout == second.stdout
    docs = [doc for doc in yaml.safe_load_all(first.stdout) if doc]
    assert "t-weave-ingest-redis-auth" not in _by_kind(docs, "Secret")
    for name in ("t-weave-ingest-backend", "t-weave-ingest-worker"):
        env = _env(_pod_specs(docs)[name])
        assert env["REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"] == {"name": "redis-auth", "key": "password"}
        assert env["REDIS_URL"]["value"] == "redis://:$(REDIS_PASSWORD)@redis.example:6379/0"


def test_bundled_redis_password_is_stable_via_existing_secret() -> None:
    sets = ("redis.auth.existingSecret=redis-auth",)
    first, second = _render(*sets), _render(*sets)
    assert first.returncode == 0, first.stderr
    assert first.stdout == second.stdout
    docs = [doc for doc in yaml.safe_load_all(first.stdout) if doc]
    assert "t-weave-ingest-redis-auth" not in _by_kind(docs, "Secret")
    redis = _pod_specs(docs)["t-weave-ingest-redis"]["containers"][0]
    assert redis["command"] == ["redis-server", "--save", "", "--requirepass", "$(REDIS_PASSWORD)"]
    assert redis["env"][0]["valueFrom"]["secretKeyRef"] == {"name": "redis-auth", "key": "password"}


def test_bundled_redis_without_password_fails() -> None:
    """No generated password -- it would differ per render."""
    proc = _render("redis.auth.existingSecret=")
    assert proc.returncode != 0
    assert "redis.auth.existingSecret" in proc.stderr and "The chart no longer generates one" in proc.stderr


def test_bundled_redis_password_from_values_renders_stably() -> None:
    sets = ("redis.auth.existingSecret=", "redis.auth.password=pw")
    first, second = _render(*sets), _render(*sets)
    assert first.returncode == 0, first.stderr
    assert first.stdout == second.stdout
    docs = [doc for doc in yaml.safe_load_all(first.stdout) if doc]
    secret = _by_kind(docs, "Secret")["t-weave-ingest-redis-auth"]
    assert secret["data"] == {"password": "cHc="}
    env = _env(_pod_specs(docs)["t-weave-ingest-backend"])
    assert env["REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"] == {"name": "t-weave-ingest-redis-auth", "key": "password"}


def test_redis_existing_secret_wins_over_password() -> None:
    docs = _docs("redis.auth.password=pw")
    assert "t-weave-ingest-redis-auth" not in _by_kind(docs, "Secret")
    env = _env(_pod_specs(docs)["t-weave-ingest-worker"])
    assert env["REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"] == {"name": "redis-auth", "key": "password"}


def test_database_is_reached_over_verified_tls() -> None:
    """verify-full by default, require on request, no plaintext;
    a private CA is mounted into every pod that connects."""
    pods = _pod_specs(_docs("migrationJob.enabled=true"))
    for name in ("t-weave-ingest-backend", "t-weave-ingest-worker", "t-weave-ingest-migrate"):
        assert _env(pods[name])["DATABASE_URL"]["value"].endswith(
            "?sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt"), name
        assert "pg-ca" not in {v["name"] for v in pods[name].get("volumes", [])}, name
    relaxed = _pod_specs(_docs("database.sslMode=require"))
    assert _env(relaxed["t-weave-ingest-backend"])["DATABASE_URL"]["value"].endswith("@postgres:5432/weave_ingest?sslmode=require")
    proc = _render("database.sslMode=disable")
    assert proc.returncode != 0 and "A plaintext connection to the database is not offered" in proc.stderr

    pods = _pod_specs(_docs("migrationJob.enabled=true", "database.caSecret.name=pg-ca-secret"))
    for name in ("t-weave-ingest-backend", "t-weave-ingest-worker", "t-weave-ingest-migrate"):
        spec = pods[name]
        assert _env(spec)["DATABASE_URL"]["value"].endswith("?sslmode=verify-full&sslrootcert=/etc/weave/pg-ca/ca.crt"), name
        (volume,) = [v for v in spec["volumes"] if v["name"] == "pg-ca"]
        assert volume["secret"] == {"secretName": "pg-ca-secret", "items": [{"key": "ca.crt", "path": "ca.crt"}]}, name
        (mount,) = [m for m in spec["containers"][0]["volumeMounts"] if m["name"] == "pg-ca"]
        assert mount == {"name": "pg-ca", "mountPath": "/etc/weave/pg-ca", "readOnly": True}, name


def _backend_ingress_paths(*sets: str) -> list[tuple[str, str]]:
    ingress = _by_kind(_docs("ingress.backend.enabled=true", *sets), "Ingress")["t-weave-ingest-backend"]
    return [(p["path"], p["pathType"]) for p in ingress["spec"]["rules"][0]["http"]["paths"]]


def test_backend_ingress_publishes_only_public_paths() -> None:
    """By default the token-only /api/v1/internal and
    /api/v1/quality routes are not routed; own paths cannot re-open them."""
    paths = _backend_ingress_paths()
    assert ("/api/v1/portal", "Prefix") in paths and ("/api/v1/auth", "Prefix") in paths
    for path, _ in paths:
        assert path.startswith("/api/v1/") and path.split("/")[3] not in ("internal", "quality"), path
    # Ein eigener Host ohne paths bekommt dieselbe Liste.
    assert _backend_ingress_paths("ingress.backend.hosts[0].host=api.example.org") == paths
    for bad in ("/", "/api", "/api/v1", "/api/v1/", "/api/v1/internal", "/api/v1/quality/signals"):
        proc = _render("ingress.backend.enabled=true", "ingress.backend.hosts[0].host=api.example.org",
                       f"ingress.backend.hosts[0].paths[0].path={bad}",
                       "ingress.backend.hosts[0].paths[0].pathType=Prefix")
        assert proc.returncode != 0 and "would publish the internal routes" in proc.stderr, bad
    assert _backend_ingress_paths(
        "ingress.backend.hosts[0].host=api.example.org",
        "ingress.backend.hosts[0].paths[0].path=/api/v1/portal",
        "ingress.backend.hosts[0].paths[0].pathType=Prefix",
    ) == [("/api/v1/portal", "Prefix")]


def test_pods_are_hardened_and_get_no_service_account_token() -> None:
    docs = _docs("migrationJob.enabled=true", "persistence.enabled=false")
    assert _by_kind(docs, "ServiceAccount")["t-weave-ingest"]["automountServiceAccountToken"] is False

    pods = _pod_specs(docs)
    assert set(pods) == {
        "t-weave-ingest-frontend", "t-weave-ingest-backend", "t-weave-ingest-worker",
        "t-weave-ingest-redis", "t-weave-ingest-migrate",
    }
    for name, spec in pods.items():
        assert spec["automountServiceAccountToken"] is False, name
        assert spec["securityContext"]["runAsNonRoot"] is True, name
        assert spec["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}, name
        for container in spec["containers"]:
            ctx = container["securityContext"]
            assert ctx["allowPrivilegeEscalation"] is False, name
            assert ctx["capabilities"]["drop"] == ["ALL"], name
        for volume in spec.get("volumes", []):
            if "emptyDir" in volume:
                assert volume["emptyDir"].get("sizeLimit"), (name, volume)

    assert pods["t-weave-ingest-redis"]["containers"][0]["securityContext"]["readOnlyRootFilesystem"] is True


def test_migration_hook_references_only_pre_existing_objects() -> None:
    docs = _docs("migrationJob.enabled=true")
    job = _pod_specs(docs)["t-weave-ingest-migrate"]
    assert "serviceAccountName" not in job
    env = _env(job)
    assert env["SECRET_KEY"]["valueFrom"]["secretKeyRef"]["name"] == "auth"
    assert "REDIS_PASSWORD" not in env and "REDIS_URL" not in env

    proc = _render("migrationJob.enabled=true", "auth.secretKey.existingSecret=", "auth.secretKey.value=x")
    assert proc.returncode != 0
    assert "auth.secretKey.existingSecret" in proc.stderr


@pytest.mark.parametrize("example", sorted((CHART / "examples").glob("*.yaml")), ids=lambda p: p.name)
def test_examples_render(example: Path) -> None:
    docs = _docs(values_file=example)
    assert "t-weave-ingest-default-deny-ingress" in _by_kind(docs, "NetworkPolicy")


def test_large_numbers_from_a_values_file_render_as_integers(tmp_path) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(yaml.safe_dump({
        "backend": {"maxUploadBytes": 209715200},
        "worker": {"celery": {
            "taskSoftTimeLimitSeconds": 1000000, "taskTimeLimitSeconds": 2000000, "visibilityTimeoutSeconds": 3000000,
        }},
    }), encoding="utf-8")
    pods = _pod_specs(_docs(values_file=values))
    assert _env(pods["t-weave-ingest-backend"])["MAX_UPLOAD_BYTES"]["value"] == "209715200"
    worker = _env(pods["t-weave-ingest-worker"])
    assert worker["CELERY_TASK_SOFT_TIME_LIMIT_SECONDS"]["value"] == "1000000"
    assert worker["CELERY_TASK_TIME_LIMIT_SECONDS"]["value"] == "2000000"
    assert worker["CELERY_BROKER_VISIBILITY_TIMEOUT_SECONDS"]["value"] == "3000000"
    assert "MAX_UPLOAD_BYTES" not in _env(_pod_specs(_docs())["t-weave-ingest-backend"])


def test_backend_that_migrates_at_start_is_not_restarted_by_liveness_for_an_hour() -> None:
    container = _pod_specs(_docs())["t-weave-ingest-backend"]["containers"][0]
    startup = container["startupProbe"]
    assert startup["httpGet"] == container["livenessProbe"]["httpGet"]
    assert startup["periodSeconds"] * startup["failureThreshold"] == 3600
