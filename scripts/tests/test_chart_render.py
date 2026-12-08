"""Render-Tests fuer die Skalierungsteile des Helm-Charts: kein gemeinsames
Volume, zwei Worker-Pools, KEDA-Schalter und Verbindungsbudget.

Uebersprungen, wenn helm nicht im PATH ist.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CHART = REPO_ROOT / "deploy" / "charts" / "weave"
KEDA_API = "keda.sh/v1alpha1/ScaledObject"
ALL_AUTOSCALING = [
    f"autoscaling.{key}.enabled=true"
    for key in (
        "ingestBackend", "ingestWorker", "ingestWorkerIo", "knowledge",
        "knowledgeWorker", "retrieval", "api", "toolsMcp",
    )
]

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm nicht im PATH")


def _render(*sets: str, api_versions: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    cmd = ["helm", "template", "t", str(CHART), "--set", "secrets.existingSecret=s"]
    for value in sets:
        cmd += ["--set", value]
    for api in api_versions:
        cmd += ["--api-versions", api]
    return subprocess.run(cmd, capture_output=True, text=True)


def _docs(*sets: str, api_versions: tuple[str, ...] = ()) -> list[dict]:
    proc = _render(*sets, api_versions=api_versions)
    assert proc.returncode == 0, proc.stderr
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def _kinds(docs: list[dict], kind: str) -> list[str]:
    return [doc["metadata"]["name"] for doc in docs if doc["kind"] == kind]


def _env(deployment: dict) -> dict[str, str]:
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e.get("value") for e in container.get("env", [])}


def test_no_shared_storage_and_two_worker_pools() -> None:
    docs = _docs()
    assert "t-weave-ingest-storage" not in _kinds(docs, "PersistentVolumeClaim")
    deployments = {doc["metadata"]["name"]: doc for doc in docs if doc["kind"] == "Deployment"}
    for name, doc in deployments.items():
        for volume in doc["spec"]["template"]["spec"].get("volumes", []):
            if "persistentVolumeClaim" in volume:
                # Nur zustandsbehaftete Dienste und Modell-Caches.
                assert name.endswith(("-postgres", "-redis", "-embeddings", "-reranker")) or volume["name"] == "model-cache", (name, volume)

    ocr = _env(deployments["t-weave-ingest-worker"])
    io = _env(deployments["t-weave-ingest-worker-io"])
    assert ocr["CELERY_QUEUES"] == "weave.ingest.ocr"
    assert io["CELERY_QUEUES"] == "weave.ingest.default"
    assert io["CELERY_WORKER_CONCURRENCY"] == "4"
    assert ocr["WORKER_TMP_DIR"] == io["WORKER_TMP_DIR"] == "/scratch/tasks"
    assert deployments["t-weave-ingest-worker"]["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 120


def test_default_autoscaling_maxima_fit_the_connection_budget() -> None:
    docs = _docs(*ALL_AUTOSCALING)
    assert "t-weave-tools-mcp" in _kinds(docs, "HorizontalPodAutoscaler")


def test_connection_budget_overrun_fails_naming_fields_not_values() -> None:
    proc = _render(*ALL_AUTOSCALING, "autoscaling.ingestWorker.maxReplicas=30")
    assert proc.returncode != 0
    assert "Verbindungsbudget ueberschritten" in proc.stderr
    message = proc.stderr.split("): ", 1)[-1]
    assert "ingestWorker" in message and "postgresql.maxConnections" in message
    assert not any(ch.isdigit() for ch in message)  # no input value, derived or not


def test_keda_needs_the_operator_api() -> None:
    proc = _render("autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda")
    assert proc.returncode != 0
    assert "keda.sh/v1alpha1 fehlt" in proc.stderr


def test_keda_replaces_the_ocr_hpa_and_keeps_passwords_out_of_the_manifest() -> None:
    docs = _docs(
        "autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda",
        api_versions=(KEDA_API,),
    )
    assert "t-weave-ingest-worker" not in _kinds(docs, "HorizontalPodAutoscaler")
    scaled = next(doc for doc in docs if doc["kind"] == "ScaledObject")
    triggers = {trigger["type"]: trigger for trigger in scaled["spec"]["triggers"]}
    assert triggers["redis"]["metadata"]["listName"] == "weave.ingest.ocr"
    assert "RUNNING" in triggers["postgresql"]["metadata"]["query"]
    auths = [doc for doc in docs if doc["kind"] == "TriggerAuthentication"]
    assert {ref["key"] for doc in auths for ref in doc["spec"]["secretTargetRef"]} == {
        "REDIS_PASSWORD", "KEDA_DB_PASSWORD",
    }
    # The scaler logs in as the column-scoped role, not as a service role.
    assert triggers["postgresql"]["metadata"]["userName"] == "weave_keda_ro"
    # In-cluster database: no TLS, like the services.
    assert triggers["postgresql"]["metadata"]["sslmode"] == "disable"


def test_keda_uses_the_external_database_ssl_mode() -> None:
    """The trigger follows postgresql.external.sslMode instead of
    a separate default of its own."""
    for mode in ("verify-full", "require"):
        docs = _docs(
            "autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda",
            "postgresql.mode=external", "postgresql.external.host=db.example.org",
            f"postgresql.external.sslMode={mode}", api_versions=(KEDA_API,),
        )
        scaled = next(doc for doc in docs if doc["kind"] == "ScaledObject")
        (trigger,) = [t for t in scaled["spec"]["triggers"] if t["type"] == "postgresql"]
        assert trigger["metadata"]["sslmode"] == mode


def test_tools_mcp_ingress_is_off_by_default_and_targets_the_mcp_service() -> None:
    assert "t-weave-tools-mcp" not in _kinds(_docs(), "Ingress")
    docs = _docs("ingress.toolsMcp.enabled=true", "ingress.toolsMcp.hosts[0].host=mcp.example.org")
    ingress = next(doc for doc in docs if doc["kind"] == "Ingress" and doc["metadata"]["name"] == "t-weave-tools-mcp")
    rule = ingress["spec"]["rules"][0]
    assert rule["host"] == "mcp.example.org"
    backend = rule["http"]["paths"][0]["backend"]["service"]
    assert backend == {"name": "t-weave-tools-mcp", "port": {"number": 8000}}
    # Die Discovery-Pfade der Clients laufen ueber die Vorgabe "/".
    assert rule["http"]["paths"][0]["path"] == "/"
    # requireIngressHosts und die Deployment-Pruefung gelten auch hier.
    assert _render("ingress.toolsMcp.enabled=true").returncode != 0
    assert _render(
        "ingress.toolsMcp.enabled=true", "ingress.toolsMcp.hosts[0].host=mcp.example.org", "toolsBackend.mcp.enabled=false",
    ).returncode != 0


_MCP_MTLS = (
    "ingress.toolsMcp.enabled=true", "ingress.toolsMcp.hosts[0].host=mcp.example.org",
    "ingress.toolsMcp.tls[0].hosts[0]=mcp.example.org", "ingress.toolsMcp.tls[0].secretName=mcp-tls",
    "ingress.toolsMcp.clientCertificates.enabled=true", "ingress.toolsMcp.clientCertificates.caSecret=weave/mcp-ca",
    "config.tools.MCP_CLIENT_CERT_TRUSTED_PROXIES=[\"10.42.0.0/16\"]",
)


def test_tools_mcp_client_certificates_render_auth_tls_and_a_network_policy() -> None:
    docs = _docs(*_MCP_MTLS)
    ingress = next(doc for doc in docs if doc["kind"] == "Ingress" and doc["metadata"]["name"] == "t-weave-tools-mcp")
    annotations = ingress["metadata"]["annotations"]
    assert annotations["nginx.ingress.kubernetes.io/auth-tls-secret"] == "weave/mcp-ca"
    assert annotations["nginx.ingress.kubernetes.io/auth-tls-verify-client"] == "optional_no_ca"
    assert annotations["nginx.ingress.kubernetes.io/auth-tls-verify-depth"] == "1"
    assert annotations["nginx.ingress.kubernetes.io/auth-tls-pass-certificate-to-upstream"] == "true"
    policy = next(doc for doc in docs if doc["kind"] == "NetworkPolicy" and doc["metadata"]["name"] == "t-weave-tools-mcp")
    (rule,) = policy["spec"]["ingress"]
    assert rule["from"][0] == {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}}}
    assert rule["from"][1]["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "ingest-backend"
    mcp = next(doc for doc in docs if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "t-weave-tools-mcp")
    container = mcp["spec"]["template"]["spec"]["containers"][0]
    assert "--no-proxy-headers" in container["command"]
    assert _env(mcp)["MCP_CLIENT_CERT_TRUSTED_PROXIES"] == '["10.42.0.0/16"]'
    # Without mTLS: no auth-tls annotations and no tools-mcp policy.
    plain = _docs("ingress.toolsMcp.enabled=true", "ingress.toolsMcp.hosts[0].host=mcp.example.org")
    plain_ingress = next(doc for doc in plain if doc["kind"] == "Ingress" and doc["metadata"]["name"] == "t-weave-tools-mcp")
    assert not [key for key in plain_ingress["metadata"].get("annotations", {}) if "auth-tls" in key]
    assert "t-weave-tools-mcp" not in _kinds(plain, "NetworkPolicy")


@pytest.mark.parametrize("override", [
    "ingress.toolsMcp.tls=null",
    "ingress.toolsMcp.clientCertificates.caSecret=",
    "ingress.toolsMcp.clientCertificates.verifyClient=on",
    "config.tools.MCP_CLIENT_CERT_TRUSTED_PROXIES=[]",
])
def test_half_configured_tools_mcp_client_certificates_fail(override: str) -> None:
    assert _render(*_MCP_MTLS, override).returncode != 0


def test_trusted_proxies_without_client_certificates_fail() -> None:
    # Without auth-tls annotations ingress-nginx would pass a client-supplied
    # ssl-client-cert header through to tools-mcp.
    proxies = "config.tools.MCP_CLIENT_CERT_TRUSTED_PROXIES=[\"10.0.0.0/8\"]"
    for sets in [(proxies,), ("ingress.toolsMcp.enabled=true", "ingress.toolsMcp.hosts[0].host=mcp.example.org", proxies)]:
        proc = _render(*sets)
        assert proc.returncode != 0
        assert "MCP_CLIENT_CERT_TRUSTED_PROXIES ist gesetzt" in proc.stderr


def test_client_certificates_require_network_policy_or_acknowledgement() -> None:
    proc = _render(*_MCP_MTLS, "networkPolicy.enabled=false")
    assert proc.returncode != 0
    assert "externalNetworkPolicy" in proc.stderr
    docs = _docs(*_MCP_MTLS, "networkPolicy.enabled=false", "ingress.toolsMcp.clientCertificates.externalNetworkPolicy=true")
    assert "t-weave-tools-mcp" not in _kinds(docs, "NetworkPolicy")


def test_client_certificates_without_chart_ingress_need_acknowledgement() -> None:
    # Without this chart's Ingress nobody renders the auth-tls annotations; a
    # foreign proxy would pass a client-supplied ssl-client-cert through.
    sets = ("ingress.toolsMcp.clientCertificates.enabled=true", "config.tools.MCP_CLIENT_CERT_TRUSTED_PROXIES=[\"10.42.0.0/16\"]")
    proc = _render(*sets)
    assert proc.returncode != 0
    assert "externalIngress" in proc.stderr
    assert _render(*sets, "ingress.toolsMcp.clientCertificates.externalIngress=true").returncode == 0


def test_client_certificates_on_a_non_nginx_class_need_acknowledgement() -> None:
    proc = _render(*_MCP_MTLS, "ingress.toolsMcp.className=traefik")
    assert proc.returncode != 0
    assert "nonNginxController" in proc.stderr
    assert _render(*_MCP_MTLS, "ingress.toolsMcp.className=traefik", "ingress.toolsMcp.clientCertificates.nonNginxController=true").returncode == 0
    assert _render(*_MCP_MTLS, "ingress.toolsMcp.className=nginx").returncode == 0


def test_max_connections_is_set_on_bundled_and_cnpg_postgres() -> None:
    bundled = next(
        doc for doc in _docs() if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "t-weave-postgres"
    )
    assert bundled["spec"]["template"]["spec"]["containers"][0]["args"] == ["-c", "max_connections=200"]
    cnpg = next(
        doc for doc in _docs("postgresql.mode=cnpg", "dbBootstrap.enabled=false") if doc["kind"] == "Cluster"
    )
    assert cnpg["spec"]["postgresql"]["parameters"]["max_connections"] == "200"


# --- Dienstrollen, TLS zum externen Server -------------------------------------

def _deployment(docs: list[dict], name: str) -> dict:
    return next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == name)


def _secret_refs(deployment: dict) -> dict[str, str]:
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e["valueFrom"]["secretKeyRef"]["key"]
            for e in container.get("env", []) if "valueFrom" in e}


def test_every_service_connects_with_its_own_role() -> None:
    """One fixed role per service; the administrative POSTGRES_PASSWORD
    reaches no application container."""
    docs = _docs()
    expected = {
        "t-weave-ingest-backend": ("weave_ingest", "INGEST_DB_PASSWORD", "weave_ingest"),
        "t-weave-ingest-worker": ("weave_ingest", "INGEST_DB_PASSWORD", "weave_ingest"),
        "t-weave-knowledge": ("weave_knowledge", "KNOWLEDGE_DB_PASSWORD", "weave_knowledge"),
        "t-weave-knowledge-worker": ("weave_knowledge", "KNOWLEDGE_DB_PASSWORD", "weave_knowledge"),
        "t-weave-retrieval": ("weave_retrieval_ro", "RETRIEVAL_DB_PASSWORD", "weave_knowledge"),
        "t-weave-api": ("weave_api", "API_DB_PASSWORD", "weave_api"),
    }
    for name, (role, var, database) in expected.items():
        deployment = _deployment(docs, name)
        url = _env(deployment)["DATABASE_URL"]
        assert url.startswith(f"postgresql+psycopg://{role}:$({var})@"), name
        assert url.endswith(f"/{database}"), name  # in-cluster: no TLS query
        assert _secret_refs(deployment).get(var) == var, name
    for deployment in (d for d in docs if d["kind"] == "Deployment"):
        if deployment["metadata"]["name"] != "t-weave-postgres":
            assert "POSTGRES_PASSWORD" not in _secret_refs(deployment), deployment["metadata"]["name"]


def test_db_bootstrap_creates_the_roles_with_the_contract_table_list() -> None:
    """The three places that grant weave_retrieval_ro its tables list the same
    contract tables: Compose init script, Knowledge migration 0014, this job."""
    import ast
    import re

    job = next(d for d in _docs() if d["kind"] == "Job")
    container = job["spec"]["template"]["spec"]["containers"][0]
    secrets = {e["name"] for e in container["env"] if "valueFrom" in e}
    assert {"INGEST_DB_PASSWORD", "KNOWLEDGE_DB_PASSWORD", "API_DB_PASSWORD", "RETRIEVAL_DB_PASSWORD"} <= secrets
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["ADOPT_EXISTING"] == "false"  # no automatic migration of an existing installation
    script = container["command"][-1]
    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE" in script
    assert "GRANT SELECT ON TABLES" not in script  # no default privilege for future tables

    def tables(text: str) -> list[str]:
        match = re.search(r"unnest\(ARRAY\[('collections'[^\]]*)\]\)", text)
        return re.findall(r"'([a-z_]+)'", match.group(1))

    init = (REPO_ROOT / "deploy/postgres-init/01-create-databases.sh").read_text(encoding="utf-8")
    migration = (REPO_ROOT / "services/knowledge/backend/alembic/versions/0014_retrieval_read_grants.py").read_text(encoding="utf-8")
    contract = list(ast.literal_eval(re.search(r"CONTRACT_TABLES = (\(.*\))", migration).group(1)))
    assert tables(script) == tables(init) == contract


def test_keda_role_is_only_rendered_with_keda() -> None:
    plain = next(d for d in _docs() if d["kind"] == "Job")["spec"]["template"]["spec"]["containers"][0]
    assert "KEDA_DB_PASSWORD" not in {e["name"] for e in plain["env"]}
    docs = _docs("autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda",
                 api_versions=(KEDA_API,))
    job = next(d for d in docs if d["kind"] == "Job")["spec"]["template"]["spec"]["containers"][0]
    assert {e["name"]: e["valueFrom"]["secretKeyRef"]["key"] for e in job["env"] if "valueFrom" in e}[
        "KEDA_DB_PASSWORD"] == "KEDA_DB_PASSWORD"


def test_external_database_is_reached_over_verified_tls() -> None:
    """An external server is verified by default; plaintext is not offered."""
    docs = _docs("postgresql.mode=external", "postgresql.external.host=db.example.org")
    for name in ("t-weave-api", "t-weave-ingest-backend", "t-weave-retrieval"):
        assert _env(_deployment(docs, name))["DATABASE_URL"].endswith("?sslmode=verify-full&sslrootcert=system")
    job = next(d for d in docs if d["kind"] == "Job")["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e.get("value") for e in job["env"]}
    assert (env["PGSSLMODE"], env["PGSSLROOTCERT"]) == ("verify-full", "system")
    relaxed = _docs("postgresql.mode=external", "postgresql.external.host=db.example.org",
                    "postgresql.external.sslMode=require")
    assert _env(_deployment(relaxed, "t-weave-api"))["DATABASE_URL"].endswith("?sslmode=require")
    proc = _render("postgresql.mode=external", "postgresql.external.host=db.example.org",
                   "postgresql.external.sslMode=disable")
    assert proc.returncode != 0 and "Eine unverschluesselte Verbindung zu einem fremden Server bietet dieses Chart nicht an" in proc.stderr


def test_external_database_private_ca_is_mounted_where_it_is_used() -> None:
    """postgresql.external.caSecret reaches every pod with a
    DATABASE_URL and the bootstrap job, read-only, and replaces 'system'."""
    ext = ("postgresql.mode=external", "postgresql.external.host=db.example.org")
    docs = _docs(*ext, "postgresql.external.caSecret.name=pg-ca-secret")
    pods = {d["metadata"]["name"]: d["spec"]["template"]["spec"] for d in docs if d["kind"] in ("Deployment", "Job")}
    users = {name for name, spec in pods.items()
             if "DATABASE_URL" in {e["name"] for e in spec["containers"][0].get("env", [])}}
    assert users == {"t-weave-api", "t-weave-ingest-backend", "t-weave-ingest-worker", "t-weave-ingest-worker-io",
                     "t-weave-knowledge", "t-weave-knowledge-worker", "t-weave-retrieval"}
    for name in users | {"t-weave-db-bootstrap"}:
        spec = pods[name]
        (volume,) = [v for v in spec["volumes"] if v["name"] == "pg-ca"]
        assert volume["secret"] == {"secretName": "pg-ca-secret", "items": [{"key": "ca.crt", "path": "ca.crt"}]}, name
        (mount,) = [m for m in spec["containers"][0]["volumeMounts"] if m["name"] == "pg-ca"]
        assert mount == {"name": "pg-ca", "mountPath": "/etc/weave/pg-ca", "readOnly": True}, name
    for name in users:
        url = {e["name"]: e.get("value") for e in pods[name]["containers"][0]["env"]}["DATABASE_URL"]
        assert url.endswith("?sslmode=verify-full&sslrootcert=/etc/weave/pg-ca/ca.crt"), name
    job = {e["name"]: e.get("value") for e in pods["t-weave-db-bootstrap"]["containers"][0]["env"]}
    assert (job["PGSSLMODE"], job["PGSSLROOTCERT"]) == ("verify-full", "/etc/weave/pg-ca/ca.crt")
    # Ohne caSecret (und im Cluster) kein Volume.
    for doc in (d for d in _docs(*ext) if d["kind"] in ("Deployment", "Job")):
        assert "pg-ca" not in {v["name"] for v in doc["spec"]["template"]["spec"].get("volumes", [])}


def test_internal_services_only_accept_their_callers() -> None:
    """Every internal service gets an ingress policy listing
    exactly the in-release callers the chart wires to it; the public five
    get none (they are reached through the Ingress)."""
    docs = _docs("autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda",
                 "embeddings.enabled=true", "reranker.enabled=true", api_versions=(KEDA_API,))
    policies = {}
    for doc in (d for d in docs if d["kind"] == "NetworkPolicy"):
        (rule,) = doc["spec"]["ingress"]
        callers = {
            peer["podSelector"]["matchLabels"]["app.kubernetes.io/component"] if "podSelector" in peer
            else "ns:" + peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
            for peer in rule["from"]
        }
        assert doc["spec"]["policyTypes"] == ["Ingress"]
        assert doc["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/instance"] == "t"
        policies[doc["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/component"]] = (
            callers, [p["port"] for p in rule["ports"]])
    workers = {"ingest-worker", "ingest-worker-io"}
    knowledge = {"knowledge", "knowledge-worker"}
    assert policies == {
        "knowledge": ({"ingest-backend"} | workers, ["http"]),
        "retrieval": ({"ingest-backend", "api", "runtime", "tools-backend", "tools-mcp"}, ["http"]),
        "runtime": ({"ingest-backend", "api"}, ["http"]),
        "tools-backend": ({"ingest-backend", "runtime"}, ["http"]),
        "embeddings": ({"ingest-backend", "retrieval"} | knowledge, ["http"]),
        "reranker": ({"ingest-backend", "retrieval"}, ["http"]),
        "redis": ({"ingest-backend", "ns:keda"} | workers | knowledge, ["redis"]),
        "postgres": ({"ingest-backend", "retrieval", "api", "db-bootstrap", "ns:keda"} | workers | knowledge,
                     ["postgres"]),
    }
    assert not [d for d in _docs("networkPolicy.enabled=false") if d["kind"] == "NetworkPolicy"]


def test_ingest_scratch_holds_a_restore() -> None:
    """/scratch is always bounded and never below what a restore
    needs (upload spool + verified copy, 2 x 2 GiB, plus upload headroom)."""
    backend = _deployment(_docs(), "t-weave-ingest-backend")
    (scratch,) = [v for v in backend["spec"]["template"]["spec"]["volumes"] if v["name"] == "scratch"]
    assert scratch["emptyDir"]["sizeLimit"] == "6Gi"
    assert _render("ingestBackend.scratch.sizeLimit=5Gi").returncode == 0
    for too_small in ("ingestBackend.scratch.sizeLimit=4Gi", "ingestBackend.scratch.sizeLimit=4999M",
                      "ingestBackend.scratch.sizeLimit="):
        proc = _render(too_small)
        assert proc.returncode != 0 and "ingestBackend.scratch.sizeLimit ist" in proc.stderr and "5Gi" in proc.stderr, too_small


def test_api_ingress_does_not_publish_internal_routes() -> None:
    """By default the API ingress routes /v1 and /health only;
    /internal, /docs and /openapi.json stay in the cluster."""
    docs = _docs("ingress.api.enabled=true", "ingress.api.hosts[0].host=api.example.org")
    ingress = next(d for d in docs if d["kind"] == "Ingress" and d["metadata"]["name"] == "t-weave-api")
    paths = [(p["path"], p["pathType"]) for p in ingress["spec"]["rules"][0]["http"]["paths"]]
    assert paths == [("/v1", "Prefix"), ("/health", "Exact")]
    for bad in ("/", "/internal", "/internal/tools"):
        proc = _render("ingress.api.enabled=true", "ingress.api.hosts[0].host=api.example.org",
                       f"ingress.api.hosts[0].paths[0].path={bad}")
        assert proc.returncode != 0 and "ingress.api.hosts[].paths:" in proc.stderr and "oeffentlich machen" in proc.stderr, bad


def test_ingest_backend_ingress_does_not_publish_internal_routes() -> None:
    """By default the ingest-backend ingress routes only public
    /api/v1/<segment> prefixes; /api/v1/internal and /api/v1/quality (service
    token only) stay in the cluster, and own paths cannot re-open them."""
    host = ("ingress.ingestBackend.enabled=true", "ingress.ingestBackend.hosts[0].host=ingest-api.example.org")
    ingress = next(d for d in _docs(*host) if d["kind"] == "Ingress")
    paths = [(p["path"], p["pathType"]) for p in ingress["spec"]["rules"][0]["http"]["paths"]]
    assert ("/api/v1/portal", "Prefix") in paths and ("/api/v1/health", "Exact") in paths
    for path, _ in paths:
        assert path.startswith("/api/v1/") and path.split("/")[3] not in ("internal", "quality"), path
    for bad in ("/", "/api", "/api/v1", "/api/v1/", "/api/v1/internal", "/api/v1/internal/bots", "/api/v1/quality"):
        proc = _render(*host, f"ingress.ingestBackend.hosts[0].paths[0].path={bad}")
        assert proc.returncode != 0 and "ingress.ingestBackend.hosts[].paths:" in proc.stderr and "oeffentlich machen" in proc.stderr, bad
    proc = _render(*host, "ingress.ingestBackend.hosts[0].paths[0].path=/api/v1/portal",
                   "ingress.ingestBackend.hosts[0].paths[0].pathType=ImplementationSpecific")
    assert proc.returncode != 0 and "pathType muss Prefix oder Exact sein" in proc.stderr
    assert _render(*host, "ingress.ingestBackend.hosts[0].paths[0].path=/api/v1/portal").returncode == 0


def test_public_services_need_their_own_hostnames() -> None:
    """Cookies are host-scoped (no port, no path), so two enabled
    ingresses on one host fail rendering."""
    proc = _render("ingress.chat.enabled=true", "ingress.chat.hosts[0].host=weave.example.org",
                   "ingress.api.enabled=true", "ingress.api.hosts[0].host=Weave.example.org")
    assert proc.returncode != 0 and "braucht einen eigenen Hostnamen" in proc.stderr
    # Ein abgeschalteter Ingress zaehlt nicht mit.
    assert _render("ingress.chat.enabled=true", "ingress.chat.hosts[0].host=weave.example.org",
                   "ingress.api.hosts[0].host=weave.example.org").returncode == 0
    assert _render("ingress.chat.enabled=true", "ingress.chat.hosts[0].host=chat.example.org",
                   "ingress.api.enabled=true", "ingress.api.hosts[0].host=api.example.org").returncode == 0


def test_a_release_not_named_weave_carries_no_compose_hostnames() -> None:
    """Every service address in the rendered env follows the
    release name; none of the Docker-Compose names (weave-<service>) is left."""
    import re

    proc = subprocess.run(
        ["helm", "template", "other", str(CHART), "--set", "secrets.existingSecret=s"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
    compose = re.compile(r"(?<![\w-])weave-(knowledge|runtime|retrieval|api|tools-mcp|tools-backend|tools-frontend"
                         r"|ingest-backend|ingest-frontend|embeddings|reranker)\b")
    for deployment in (d for d in docs if d["kind"] == "Deployment"):
        for name, value in _env(deployment).items():
            assert not compose.search(value or ""), (deployment["metadata"]["name"], name, value)
    backend = _env(_deployment(docs, "other-weave-ingest-backend"))
    assert backend["WEBHOOK_PRIVATE_HOST_ALLOWLIST"] == '["other-weave-knowledge:8000"]'
    assert backend["RUNTIME_BOTS_BASE_URL"] == "http://other-weave-runtime:8000"
    assert _env(_deployment(docs, "other-weave-tools-mcp"))["MCP_ALLOWED_HOSTS"] == '["other-weave-tools-mcp:*"]'


def test_chat_runs_the_image_start_command_and_its_ingress_sets_no_headers() -> None:
    """The chat pages' image CSP (img-src 'self' data:) is built into
    the image (services/chat/next.config.ts) and served by its own `next
    start`; the chart must neither replace that command nor add or strip
    response headers at the ingress by default. Compose likewise."""
    docs = _docs("ingress.chat.enabled=true", "ingress.chat.hosts[0].host=chat.example.org")
    container = _deployment(docs, "t-weave-chat")["spec"]["template"]["spec"]["containers"][0]
    assert "command" not in container and "args" not in container
    ingress = next(d for d in docs if d["kind"] == "Ingress" and d["metadata"]["name"] == "t-weave-chat")
    header_keys = [key for key in (ingress["metadata"].get("annotations") or {})
                   if any(word in key for word in ("snippet", "header", "csp"))]
    assert header_keys == []

    compose = yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.weave.yml").read_text())
    chat = compose["services"]["weave-tools-frontend"]
    assert "command" not in chat and "entrypoint" not in chat


# ---------------------------------------------------------------------------
# Geteilte Werte (sharedConfig, weave.requireSharedConfig)
# ---------------------------------------------------------------------------

PUBLIC_API = "https://weave-api.example.test"


def test_shared_value_set_for_one_service_only_fails_without_printing_it() -> None:
    # 0.7.37: WEAVE_API_PUBLIC_BASE_URL only for chat -> chat sends
    # __Host-weave_api_session, the API looks for weave_api_session: 401.
    proc = _render(f"config.chat.WEAVE_API_PUBLIC_BASE_URL={PUBLIC_API}")
    assert proc.returncode != 0
    assert "Geteilte Werte" in proc.stderr
    assert "config.api.WEAVE_API_PUBLIC_BASE_URL (leer)" in proc.stderr
    assert "config.chat.WEAVE_API_PUBLIC_BASE_URL (gesetzt)" in proc.stderr
    assert PUBLIC_API not in proc.stderr


def test_shared_value_set_alike_reaches_both_containers() -> None:
    docs = _docs(
        f"config.chat.WEAVE_API_PUBLIC_BASE_URL={PUBLIC_API}",
        f"config.api.WEAVE_API_PUBLIC_BASE_URL={PUBLIC_API}",
    )
    deployments = {doc["metadata"]["name"]: doc for doc in docs if doc["kind"] == "Deployment"}
    assert _env(deployments["t-weave-api"])["WEAVE_API_PUBLIC_BASE_URL"] == PUBLIC_API
    assert _env(deployments["t-weave-chat"])["WEAVE_API_PUBLIC_BASE_URL"] == PUBLIC_API


def test_shared_value_names_every_diverging_service() -> None:
    proc = _render("config.knowledge.EMBEDDING_MODEL=model-b")
    assert proc.returncode != 0
    message = proc.stderr
    for target in ("ingest", "knowledge", "retrieval"):
        assert f"config.{target}.EMBEDDING_MODEL (gesetzt)" in message
    assert "model-b" not in message


@pytest.mark.parametrize("sets", [
    # A service this release does not roll out does not take part.
    ("chat.enabled=false", f"config.api.WEAVE_API_PUBLIC_BASE_URL={PUBLIC_API}"),
    # env.exclude takes the variable out of every container.
    ("env.exclude={WEAVE_API_PUBLIC_BASE_URL}", f"config.chat.WEAVE_API_PUBLIC_BASE_URL={PUBLIC_API}"),
    # The chart never reads POSTGRES_PORT from config (weave.postgresPort).
    ("config.api.POSTGRES_PORT=6543",),
    # A number (--set) and the generated string "1" are the same value.
    ("config.api.TRUSTED_PROXY_HOPS=1",),
])
def test_shared_value_check_ignores_what_does_not_reach_a_container(sets: tuple[str, ...]) -> None:
    proc = _render(*sets)
    assert proc.returncode == 0, proc.stderr
