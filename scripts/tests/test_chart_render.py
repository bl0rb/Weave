"""Render-Tests fuer die Skalierungsteile des Helm-Charts: kein gemeinsames
Volume, zwei Worker-Pools, KEDA-Schalter und Verbindungsbudget.

Uebersprungen, wenn helm nicht im PATH ist.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import tempfile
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
] + ["ingestWorker.resources.limits.cpu=1"]  # OCR-HPA nach CPU braucht ein CPU-Limit

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm nicht im PATH")


def _render(*sets: str, api_versions: tuple[str, ...] = (), values_file: Path | None = None) -> subprocess.CompletedProcess:
    cmd = ["helm", "template", "t", str(CHART), "--set", "secrets.existingSecret=s"]
    if values_file is not None:
        cmd += ["-f", str(values_file)]
    for value in sets:
        cmd += ["--set", value]
    for api in api_versions:
        cmd += ["--api-versions", api]
    return subprocess.run(cmd, capture_output=True, text=True)


def _docs(*sets: str, api_versions: tuple[str, ...] = (), values_file: Path | None = None) -> list[dict]:
    proc = _render(*sets, api_versions=api_versions, values_file=values_file)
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
    # The OCR pool serves the bulk and the interactive lane.
    assert ocr["CELERY_QUEUES"] == "weave.ingest.ocr,weave.ingest.ocr.interactive"
    assert io["CELERY_QUEUES"] == "weave.ingest.default"
    assert io["CELERY_WORKER_CONCURRENCY"] == "4"
    assert ocr["WORKER_TMP_DIR"] == io["WORKER_TMP_DIR"] == "/scratch/tasks"
    # RollingUpdate: a running OCR job may run to Celery's hard limit.
    assert deployments["t-weave-ingest-worker"]["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 1830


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


def test_documented_connection_sum_is_the_budget_boundary() -> None:
    text = re.sub(r"\s*\n\s*#\s*", " ", (CHART / "values.yaml").read_text(encoding="utf-8"))
    sums = [int(n) for n in re.findall(r"mit allen Autoscalern (?:am Maximum|an) (\d+)", text)]
    assert len(sums) == 2 and len(set(sums)) == 1
    total = sums[0]
    assert _render(*ALL_AUTOSCALING, f"postgresql.maxConnections={total}").returncode == 0
    assert "Verbindungsbudget ueberschritten" in _render(
        *ALL_AUTOSCALING, f"postgresql.maxConnections={total - 1}").stderr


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
    triggers = {trigger["name"]: trigger for trigger in scaled["spec"]["triggers"]}
    assert triggers["waiting"]["metadata"]["listName"] == "weave.ingest.ocr"
    # Jobs waiting on the interactive lane count as work too.
    assert triggers["interactive"]["metadata"]["listName"] == "weave.ingest.ocr.interactive"
    assert "RUNNING" in triggers["running"]["metadata"]["query"]
    auths = [doc for doc in docs if doc["kind"] == "TriggerAuthentication"]
    assert {ref["key"] for doc in auths for ref in doc["spec"]["secretTargetRef"]} == {
        "REDIS_PASSWORD", "KEDA_DB_PASSWORD",
    }
    # The scaler logs in as the column-scoped role, not as a service role.
    assert triggers["running"]["metadata"]["userName"] == "weave_keda_ro"
    # In-cluster database: no TLS, like the services.
    assert triggers["running"]["metadata"]["sslmode"] == "disable"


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


def _scaled_object(*sets: str) -> dict:
    docs = _docs(
        "autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda", *sets,
        api_versions=(KEDA_API,),
    )
    return next(doc for doc in docs if doc["kind"] == "ScaledObject")


def test_keda_sums_waiting_and_running_jobs() -> None:
    """KEDA adds waiting and running jobs instead of taking the larger of
    the two: 2 running plus 3 waiting need 5 replicas, not 3."""
    scaled = _scaled_object()
    names = sorted(trigger.get("name") for trigger in scaled["spec"]["triggers"])
    assert names == ["interactive", "running", "waiting"]
    modifiers = scaled["spec"]["advanced"]["scalingModifiers"]
    assert modifiers == {"formula": "waiting + interactive + running", "target": "1", "metricType": "AverageValue"}
    # Every trigger counts: the formula names each trigger exactly once.
    terms = [term.strip() for term in modifiers["formula"].split("+")]
    assert sorted(terms) == names
    # The scale-down window stays next to the formula.
    assert scaled["spec"]["advanced"]["horizontalPodAutoscalerConfig"]["behavior"]
    # jobsPerReplica is the target of the summed metric, as a string.
    assert _scaled_object("autoscaling.ingestWorker.keda.jobsPerReplica=2")[
        "spec"]["advanced"]["scalingModifiers"]["target"] == "2"


# --- HPA-Verhalten -------------------------------------------------

HPA_KEYS = {
    "ingestBackend": "ingest-backend", "ingestWorker": "ingest-worker", "ingestWorkerIo": "ingest-worker-io",
    "ingestFrontend": "ingest-frontend", "knowledge": "knowledge", "knowledgeWorker": "knowledge-worker",
    "retrieval": "retrieval", "runtime": "runtime", "api": "api", "toolsBackend": "tools-backend",
    "toolsMcp": "tools-mcp", "chat": "chat",
}
WORKER_HPAS = {"ingest-worker", "ingest-worker-io", "knowledge-worker"}
SCALE_UP = {"policies": [{"type": "Pods", "value": 4, "periodSeconds": 30}]}


def _hpas(*sets: str) -> dict[str, dict]:
    docs = _docs(*(f"autoscaling.{key}.enabled=true" for key in HPA_KEYS),
                 "ingestWorker.resources.limits.cpu=1", *sets)
    return {doc["metadata"]["name"].removeprefix("t-weave-"): doc for doc in docs
            if doc["kind"] == "HorizontalPodAutoscaler"}


def test_worker_hpas_scale_down_one_pod_at_a_time() -> None:
    """Workers lose at most one pod per 120 s after 10 min of low load (a
    pod in scale-in may be draining a long task); HTTP services one per 60 s
    after 5 min. Every HPA scales up by at most 4 pods per 30 s."""
    hpas = _hpas()
    assert set(hpas) == set(HPA_KEYS.values())
    for name, hpa in hpas.items():
        behavior = hpa["spec"]["behavior"]
        if name in WORKER_HPAS:
            expected = {"stabilizationWindowSeconds": 600,
                        "policies": [{"type": "Pods", "value": 1, "periodSeconds": 120}]}
        else:
            expected = {"stabilizationWindowSeconds": 300,
                        "policies": [{"type": "Pods", "value": 1, "periodSeconds": 60}]}
        assert behavior == {"scaleDown": expected, "scaleUp": SCALE_UP}, name


def test_hpa_behavior_can_be_overridden_per_workload() -> None:
    hpas = _hpas("autoscaling.api.behavior.scaleDown.stabilizationWindowSeconds=120",
                 "autoscaling.chat.behavior=null")
    # A single key is merged into the default; the rest stays.
    assert hpas["api"]["spec"]["behavior"]["scaleDown"] == {
        "stabilizationWindowSeconds": 120, "policies": [{"type": "Pods", "value": 1, "periodSeconds": 60}]}
    assert hpas["api"]["spec"]["behavior"]["scaleUp"] == SCALE_UP
    # null drops the block: Kubernetes defaults apply.
    assert "behavior" not in hpas["chat"]["spec"]


def test_autoscaled_deployments_leave_replicas_to_the_hpa() -> None:
    """While an HPA (or KEDA) scales a Deployment, the manifest carries no
    replicas: otherwise every helm upgrade or GitOps sync resets the count
    the autoscaler has set."""
    docs = _docs(*(f"autoscaling.{key}.enabled=true" for key in HPA_KEYS),
                 "ingestWorker.resources.limits.cpu=1")
    deployments = {doc["metadata"]["name"]: doc for doc in docs if doc["kind"] == "Deployment"}
    targets = [doc["spec"]["scaleTargetRef"]["name"] for doc in docs if doc["kind"] == "HorizontalPodAutoscaler"]
    assert len(targets) == len(HPA_KEYS)
    for name in targets:
        assert "replicas" not in deployments[name]["spec"], name
    scaled = _scaled_object()
    keda_target = _deployment(_docs("autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda",
                                    api_versions=(KEDA_API,)), scaled["spec"]["scaleTargetRef"]["name"])
    assert "replicas" not in keda_target["spec"]
    # Without autoscaling the configured count is written as before.
    fixed = _docs("api.replicas=2", "chat.replicas=2", "runtime.replicas=2", "toolsBackend.replicas=2",
                  "toolsBackend.mcp.replicas=2")
    for name in ("t-weave-api", "t-weave-chat", "t-weave-runtime", "t-weave-tools-backend", "t-weave-tools-mcp"):
        assert _deployment(fixed, name)["spec"]["replicas"] == 2, name
    # Each deployment follows its own switch (tools-mcp: autoscaling.toolsMcp, not toolsBackend).
    own = {"api": "t-weave-api", "chat": "t-weave-chat", "runtime": "t-weave-runtime",
           "toolsBackend": "t-weave-tools-backend", "toolsMcp": "t-weave-tools-mcp"}
    for key, target in own.items():
        docs = _docs(f"autoscaling.{key}.enabled=true")
        for name in own.values():
            assert ("replicas" in _deployment(docs, name)["spec"]) is (name != target), (key, name)


def test_ocr_cpu_hpa_requires_cpu_limit() -> None:
    """Without a CPU limit one OCR job uses several cores, far above its
    request of 1 CPU, and the HPA scales up several replicas for one job."""
    proc = _render("autoscaling.ingestWorker.enabled=true")
    assert proc.returncode != 0
    assert "ingestWorker.resources.limits.cpu" in proc.stderr
    assert _render("autoscaling.ingestWorker.enabled=true", "ingestWorker.resources.limits.cpu=1").returncode == 0
    # KEDA scales on jobs, not CPU: no limit needed.
    proc = _render("autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda",
                   api_versions=(KEDA_API,))
    assert proc.returncode == 0, proc.stderr


def test_keda_keeps_legacy_scale_down_stabilization() -> None:
    """The ScaledObject takes autoscaling.ingestWorker.behavior like the HPA;
    the old keda.scaleDownStabilizationSeconds only wins when it is set."""
    advanced = _scaled_object()["spec"]["advanced"]
    assert advanced["horizontalPodAutoscalerConfig"]["behavior"] == {
        "scaleDown": {"stabilizationWindowSeconds": 600,
                      "policies": [{"type": "Pods", "value": 1, "periodSeconds": 120}]},
        "scaleUp": SCALE_UP,
    }
    legacy = _scaled_object("autoscaling.ingestWorker.keda.scaleDownStabilizationSeconds=900")
    scale_down = legacy["spec"]["advanced"]["horizontalPodAutoscalerConfig"]["behavior"]["scaleDown"]
    assert scale_down == {"stabilizationWindowSeconds": 900,
                          "policies": [{"type": "Pods", "value": 1, "periodSeconds": 120}]}
    # 0 is a valid window; a quoted number stays a number (the CRD field is an integer).
    zero = _scaled_object("autoscaling.ingestWorker.keda.scaleDownStabilizationSeconds=0")
    assert zero["spec"]["advanced"]["horizontalPodAutoscalerConfig"]["behavior"]["scaleDown"][
        "stabilizationWindowSeconds"] == 0
    proc = subprocess.run(
        ["helm", "template", "t", str(CHART), "--set", "secrets.existingSecret=s",
         "--set", "autoscaling.ingestWorker.enabled=true", "--set", "autoscaling.ingestWorker.engine=keda",
         "--set-string", "autoscaling.ingestWorker.keda.scaleDownStabilizationSeconds=900",
         "--api-versions", KEDA_API],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    quoted = next(doc for doc in yaml.safe_load_all(proc.stdout) if doc and doc["kind"] == "ScaledObject")
    assert quoted["spec"]["advanced"]["horizontalPodAutoscalerConfig"]["behavior"]["scaleDown"][
        "stabilizationWindowSeconds"] == 900
    proc = _render("autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda",
                   "autoscaling.ingestWorker.keda.scaleDownStabilizationSeconds=10m", api_versions=(KEDA_API,))
    assert proc.returncode != 0
    assert "scaleDownStabilizationSeconds" in proc.stderr


def test_keda_jobs_per_replica_must_be_a_positive_integer() -> None:
    base = ("autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda")
    for bad in ("0", "-1", "1.5", "null"):
        proc = _render(*base, f"autoscaling.ingestWorker.keda.jobsPerReplica={bad}",
                       api_versions=(KEDA_API,))
        assert proc.returncode != 0, bad
        assert "jobsPerReplica" in proc.stderr, bad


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
    assert bundled["spec"]["template"]["spec"]["containers"][0]["args"] == ["-c", "max_connections=270"]
    cnpg = next(
        doc for doc in _docs("postgresql.mode=cnpg", "dbBootstrap.enabled=false") if doc["kind"] == "Cluster"
    )
    assert cnpg["spec"]["postgresql"]["parameters"]["max_connections"] == "270"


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
        "t-weave-knowledge-worker-background": ("weave_knowledge", "KNOWLEDGE_DB_PASSWORD", "weave_knowledge"),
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
    assert "NOCREATEDB NOCREATEROLE PASSWORD" in script
    for attribute, column in (("NOSUPERUSER", "rolsuper"), ("NOREPLICATION", "rolreplication"), ("NOBYPASSRLS", "rolbypassrls")):
        assert script.count(attribute) == 1 and f"WHEN {column} THEN ' {attribute}'" in script, attribute
    assert script.index("GRANT %I TO CURRENT_USER") < script.index("CREATE DATABASE %I OWNER %I")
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
        assert _env(_deployment(docs, name))["DATABASE_URL"].endswith(
            "?sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt")
    spec = next(d for d in docs if d["kind"] == "Job")["spec"]["template"]["spec"]
    (init,), (job,) = spec["initContainers"], spec["containers"]
    env = {e["name"]: e.get("value") for e in job["env"]}
    assert (env["PGSSLMODE"], env["PGSSLROOTCERT"]) == ("verify-full", "/etc/weave/system-cas/ca.crt")
    assert init["image"] == _deployment(docs, "t-weave-api")["spec"]["template"]["spec"]["containers"][0]["image"]
    assert init["command"] == ["cp", "/etc/ssl/certs/ca-certificates.crt", env["PGSSLROOTCERT"]]
    assert init["volumeMounts"] == [{"name": "system-cas", "mountPath": "/etc/weave/system-cas"}]
    assert job["volumeMounts"] == [{"name": "system-cas", "mountPath": "/etc/weave/system-cas", "readOnly": True}]
    assert spec["volumes"] == [{"name": "system-cas", "emptyDir": {}}]
    for sets in ((), ("postgresql.mode=external", "postgresql.external.host=db.example.org",
                      "postgresql.external.sslMode=require"),
                 ("postgresql.mode=external", "postgresql.external.host=db.example.org",
                  "postgresql.external.caSecret.name=pg-ca-secret")):
        plain = next(d for d in _docs(*sets) if d["kind"] == "Job")["spec"]["template"]["spec"]
        assert "initContainers" not in plain, sets
        assert "system-cas" not in {v["name"] for v in plain.get("volumes", [])}, sets
    relaxed = _docs("postgresql.mode=external", "postgresql.external.host=db.example.org",
                    "postgresql.external.sslMode=require")
    assert _env(_deployment(relaxed, "t-weave-api"))["DATABASE_URL"].endswith("?sslmode=require")
    proc = _render("postgresql.mode=external", "postgresql.external.host=db.example.org",
                   "postgresql.external.sslMode=disable")
    assert proc.returncode != 0 and "Eine unverschluesselte Verbindung zu einem fremden Server bietet dieses Chart nicht an" in proc.stderr


def test_external_database_private_ca_is_mounted_where_it_is_used() -> None:
    """postgresql.external.caSecret reaches every pod with a
    DATABASE_URL and the bootstrap job, read-only, and replaces the system CAs."""
    ext = ("postgresql.mode=external", "postgresql.external.host=db.example.org")
    docs = _docs(*ext, "postgresql.external.caSecret.name=pg-ca-secret")
    pods = {d["metadata"]["name"]: d["spec"]["template"]["spec"] for d in docs if d["kind"] in ("Deployment", "Job")}
    users = {name for name, spec in pods.items()
             if "DATABASE_URL" in {e["name"] for e in spec["containers"][0].get("env", [])}}
    assert users == {"t-weave-api", "t-weave-ingest-backend", "t-weave-ingest-worker", "t-weave-ingest-worker-io",
                     "t-weave-knowledge", "t-weave-knowledge-worker", "t-weave-knowledge-worker-background",
                     "t-weave-retrieval"}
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
    knowledge = {"knowledge", "knowledge-worker", "knowledge-worker-background"}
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


def test_config_numbers_and_lists_reach_the_container_as_parseable_text(tmp_path: Path) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(yaml.safe_dump({"config": {
        "api": {
            "MAX_REQUEST_BODY_BYTES": 4194304, "RATE_LIMIT_PER_MINUTE": 60, "NATIVE_LOGIN_ENABLED": True,
            "QUALITY_EXPORT_COLLECTIONS": ["hr", "it"], "TRUSTED_PROXY_IPS": [],
        },
        "runtime": {"LLM_TIMEOUT_SECONDS": 0.5},
        "tools": {"MCP_ALLOWED_HOSTS": ["mcp.example.org", "weave-tools-mcp:*"]},
    }}), encoding="utf-8")
    docs = _docs("config.retrieval.SEARCH_TOP_K=1000000", values_file=values)
    api = _env(_deployment(docs, "t-weave-api"))
    assert api["MAX_REQUEST_BODY_BYTES"] == "4194304"
    assert api["RATE_LIMIT_PER_MINUTE"] == "60"
    assert api["NATIVE_LOGIN_ENABLED"] == "true"
    assert json.loads(api["QUALITY_EXPORT_COLLECTIONS"]) == ["hr", "it"]
    assert api["TRUSTED_PROXY_IPS"] == "[]"
    assert _env(_deployment(docs, "t-weave-runtime"))["LLM_TIMEOUT_SECONDS"] == "0.5"
    assert _env(_deployment(docs, "t-weave-retrieval"))["SEARCH_TOP_K"] == "1000000"
    hosts = _env(_deployment(docs, "t-weave-tools-mcp"))["MCP_ALLOWED_HOSTS"]
    assert json.loads(hosts) == ["mcp.example.org", "t-weave-tools-mcp:*"]


def test_strict_secrets_leave_only_the_switched_off_features_optional() -> None:
    always_optional = {"OTEL_EXPORTER_OTLP_HEADERS", "QUALITY_EXPORT_TOKEN"}
    seen = set()
    for doc in _docs("secrets.optional=false"):
        if doc["kind"] != "Deployment":
            continue
        for container in doc["spec"]["template"]["spec"]["containers"]:
            for entry in container.get("env", []):
                ref = (entry.get("valueFrom") or {}).get("secretKeyRef")
                if ref is None:
                    continue
                seen.add(ref["key"])
                assert ref.get("optional", False) is (ref["key"] in always_optional), (doc["metadata"]["name"], ref)
    assert always_optional < seen


def test_search_top_k_above_the_reranker_limit_fails() -> None:
    too_many = "config.retrieval.SEARCH_TOP_K=80"
    proc = _render("reranker.enabled=true", too_many)
    assert proc.returncode != 0
    assert "config.reranker.RERANKER_MAX_DOCUMENTS" in proc.stderr
    assert _render("reranker.enabled=true", too_many, "config.reranker.RERANKER_MAX_DOCUMENTS=80").returncode == 0
    assert _render(too_many).returncode == 0


def test_bundled_reranker_address_yields_to_a_configured_one() -> None:
    env = _env(_deployment(_docs("reranker.enabled=true"), "t-weave-retrieval"))
    assert env["RERANK_BASE_URL"].startswith("http://t-weave-reranker:")
    own = "http://rerank.example.org"
    docs = _docs("reranker.enabled=true", f"config.retrieval.RERANK_BASE_URL={own}", f"config.ingest.RERANK_BASE_URL={own}")
    assert _env(_deployment(docs, "t-weave-retrieval"))["RERANK_BASE_URL"] == own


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


# --- Ressourcen: Requests ab Werk, optionale Pflichtpruefung ------------------

# Jeder resources-Block, den das Chart in einen Pod schreibt.
RESOURCE_PATHS = (
    "ingestBackend", "ingestWorker", "ingestWorkerIo", "ingestFrontend",
    "knowledge", "knowledgeWorker", "knowledgeWorkerBackground", "retrieval", "runtime", "api",
    "toolsBackend", "toolsBackend.mcp", "chat", "embeddings", "reranker",
    "redis.bundled", "postgresql.bundled", "dbBootstrap",
)
# Die beiden per Vorgabe abgeschalteten Modelldienste, damit jeder Block rendert.
MODEL_SERVICES_ON = ("embeddings.enabled=true", "reranker.enabled=true")
FULLY_SIZED = tuple(
    f"{path}.resources.{field}={value}"
    for path in RESOURCE_PATHS
    for field, value in (
        ("requests.cpu", "100m"), ("requests.memory", "128Mi"), ("limits.memory", "256Mi"),
    )
)


def _pod_specs(docs: list[dict]) -> dict[str, dict]:
    return {
        doc["metadata"]["name"]: doc["spec"]["template"]["spec"]
        for doc in docs if doc["kind"] in ("Deployment", "Job")
    }


def test_every_workload_has_requests_by_default() -> None:
    specs = _pod_specs(_docs(*MODEL_SERVICES_ON))
    # Jede Komponente, auch mcp, redis, postgres und der Bootstrap-Job.
    assert {"t-weave-tools-mcp", "t-weave-redis", "t-weave-postgres", "t-weave-db-bootstrap",
            "t-weave-embeddings", "t-weave-reranker"} <= set(specs)
    for name, spec in specs.items():
        for container in spec["containers"]:
            resources = container.get("resources") or {}
            requests = resources.get("requests") or {}
            # Ohne Requests ist der Pod BestEffort: zuerst verdraengt, und
            # eine HPA auf ihn meldet "missing request for cpu".
            assert requests.get("cpu") and requests.get("memory"), (name, container["name"], resources)
            # Ein CPU-Limit drosselt; ab Werk gibt es keins.
            assert "cpu" not in (resources.get("limits") or {}), (name, container["name"])
    # Das OCR-Speicherlimit bleibt bis zur Messung offen.
    ocr = specs["t-weave-ingest-worker"]["containers"][0]["resources"]
    assert (str(ocr["requests"]["cpu"]), ocr["requests"]["memory"]) == ("1", "2Gi")
    assert "limits" not in ocr
    io = specs["t-weave-ingest-worker-io"]["containers"][0]["resources"]
    assert io["requests"] == {"cpu": "100m", "memory": "512Mi"}


def test_cnpg_cluster_has_requests_by_default() -> None:
    cluster = next(
        doc for doc in _docs("postgresql.mode=cnpg", "dbBootstrap.enabled=false") if doc["kind"] == "Cluster"
    )
    requests = cluster["spec"]["resources"]["requests"]
    assert requests["cpu"] and requests["memory"]
    assert "cpu" not in (cluster["spec"]["resources"].get("limits") or {})


def test_latency_critical_pods_request_cpu_and_memory() -> None:
    specs = _pod_specs(_docs(*MODEL_SERVICES_ON))
    expected = {
        # Startwerte bis zur Messung.
        "t-weave-api": ("200m", "384Mi", "1Gi"),
        "t-weave-runtime": ("250m", "384Mi", "1Gi"),
        "t-weave-retrieval": ("250m", "256Mi", None),
        "t-weave-knowledge": ("200m", "384Mi", "1Gi"),
        "t-weave-chat": ("100m", "256Mi", "512Mi"),
        "t-weave-tools-backend": ("100m", "256Mi", "512Mi"),
        "t-weave-tools-mcp": ("100m", "256Mi", "512Mi"),
        "t-weave-embeddings": ("1", "1Gi", "2560Mi"),
        "t-weave-reranker": ("2", "1536Mi", "2560Mi"),
    }
    for name, (cpu, memory, limit) in expected.items():
        resources = specs[name]["containers"][0]["resources"]
        assert str(resources["requests"]["cpu"]) == cpu, name
        assert resources["requests"]["memory"] == memory, name
        assert (resources.get("limits") or {}).get("memory") == limit, name


def test_require_resources_is_off_by_default_and_passes_when_everything_is_sized() -> None:
    assert _render().returncode == 0
    proc = _render("global.requireResources=true", *MODEL_SERVICES_ON, *FULLY_SIZED)
    assert proc.returncode == 0, proc.stderr


def test_require_resources_flags_the_open_ocr_memory_limit_of_the_defaults() -> None:
    # Ab Werk fehlt das OCR-Speicherlimit absichtlich: wer die
    # Pruefung einschaltet, muss es selbst setzen.
    proc = _render("global.requireResources=true")
    assert proc.returncode != 0
    assert "ingestWorker.resources.limits.memory" in proc.stderr


@pytest.mark.parametrize("path", RESOURCE_PATHS)
@pytest.mark.parametrize("field", ["requests.cpu", "requests.memory", "limits.memory"])
def test_require_resources_names_the_workload(path: str, field: str) -> None:
    proc = _render(
        "global.requireResources=true", *MODEL_SERVICES_ON, *FULLY_SIZED,
        f"{path}.resources.{field}=null",
    )
    assert proc.returncode != 0
    assert f"{path}.resources.{field}" in proc.stderr


def test_require_resources_checks_the_cnpg_cluster() -> None:
    sized = [s for s in FULLY_SIZED if not s.startswith("postgresql.bundled.")]
    base = ("global.requireResources=true", "postgresql.mode=cnpg", "dbBootstrap.enabled=false")
    proc = _render(*base, *sized)
    assert proc.returncode != 0
    assert "postgresql.cnpg.resources.limits.memory" in proc.stderr
    cnpg = (
        "postgresql.cnpg.resources.requests.cpu=1", "postgresql.cnpg.resources.requests.memory=1Gi",
        "postgresql.cnpg.resources.limits.memory=2Gi",
    )
    assert _render(*base, *sized, *cnpg).returncode == 0


@pytest.mark.parametrize("sets", [
    # Abgeschaltete Workloads, externer Redis, externer Postgres und der
    # Bootstrap-Job ohne dbBootstrap.enabled zaehlen nicht.
    ("embeddings.enabled=false", "embeddings.resources=null"),
    ("toolsBackend.mcp.enabled=false", "toolsBackend.mcp.resources=null"),
    ("redis.mode=external", "redis.external.host=redis.example", "redis.bundled.resources=null"),
    ("dbBootstrap.enabled=false", "dbBootstrap.resources=null"),
    ("postgresql.mode=external", "postgresql.external.host=db.example.org", "postgresql.bundled.resources=null"),
])
def test_require_resources_ignores_what_is_not_rolled_out(sets: tuple[str, ...]) -> None:
    proc = _render("global.requireResources=true", "reranker.enabled=true", "embeddings.enabled=true",
                   *FULLY_SIZED, *sets)
    assert proc.returncode == 0, proc.stderr


_CNPG_BARMAN = (
    "postgresql.mode=cnpg", "postgresql.cnpg.superuserSecret.name=su",
    "postgresql.cnpg.barmanCloudPlugin.enabled=true", "postgresql.cnpg.barmanCloudPlugin.destinationPath=s3://b/",
    "postgresql.cnpg.resources.limits.memory=2Gi",
)
_CNPG_APIS = ("postgresql.cnpg.io/v1/Cluster", "barmancloud.cnpg.io/v1/ObjectStore")


def test_require_resources_checks_the_barman_cloud_sidecar() -> None:
    # Der Sidecar laeuft im Postgres-Pod; ohne Speicherlimit wird er beim
    # Basis-Backup oft von einer LimitRange-Vorgabe OOM-gekillt.
    sized = [s for s in FULLY_SIZED if not s.startswith("postgresql.bundled.")]
    base = ("global.requireResources=true", *_CNPG_BARMAN, *sized)
    proc = _render(*base, api_versions=_CNPG_APIS)
    assert proc.returncode != 0
    assert "postgresql.cnpg.barmanCloudPlugin.sidecarResources.requests.cpu" in proc.stderr
    sidecar = tuple(
        f"postgresql.cnpg.barmanCloudPlugin.sidecarResources.{field}"
        for field in ("requests.cpu=100m", "requests.memory=256Mi", "limits.memory=1Gi")
    )
    proc = _render(*base, *sidecar, api_versions=_CNPG_APIS)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(("sets", "field"), [
    # Frueher galt "nur limits": Kubernetes uebernahm sie als Requests. Jetzt
    # kommen die Vorgaben dazu und liegen ueber dem Limit.
    (("reranker.enabled=true", "reranker.resources.limits.cpu=1"), "reranker.resources.requests.cpu"),
    (("ingestWorker.resources.limits.memory=1536Mi",), "ingestWorker.resources.requests.memory"),
    (("api.resources.limits.cpu=100m",), "api.resources.requests.cpu"),
    (("toolsBackend.mcp.resources.limits.memory=128Mi",), "toolsBackend.mcp.resources.requests.memory"),
    # Dezimale Einheit: 2G sind weniger als 2Gi.
    (("ingestWorker.resources.limits.memory=2G",), "ingestWorker.resources.requests.memory"),
    (("api.resources.limits.cpu=0.1",), "api.resources.requests.cpu"),
    # Ganze Bytes als Zahl (--set liefert int64): 1 GiB unter dem Request von 2Gi.
    (("ingestWorker.resources.limits.memory=1073741824",), "ingestWorker.resources.requests.memory"),
])
def test_requests_above_limits_fail_naming_the_field(sets: tuple[str, ...], field: str) -> None:
    proc = _render(*sets)
    assert proc.returncode != 0
    assert field in proc.stderr


@pytest.mark.parametrize("sets", [
    ("ingestWorker.resources.limits.memory=2048Mi", "ingestWorker.resources.limits.cpu=1"),
    ("ingestWorker.resources.limits.memory=2147483648",),
    ("ingestWorker.resources.limits.memory=2.5Gi", "api.resources.limits.cpu=1"),
    # Eigene Requests unter dem Limit ersetzen die Vorgabe.
    ("reranker.enabled=true", "reranker.resources.limits.cpu=1", "reranker.resources.requests.cpu=500m"),
    # Ein abgeschalteter Workload wird nicht ausgerollt und nicht geprueft.
    ("embeddings.resources.limits.cpu=100m",),
])
def test_requests_within_limits_render(sets: tuple[str, ...]) -> None:
    proc = _render(*sets)
    assert proc.returncode == 0, proc.stderr


# --- HPA-Bezugswert, Ingest-Pools, replikasichere Volumes ------------

@pytest.mark.parametrize(("key", "path"), [
    ("ingestBackend", "ingestBackend"),
    ("ingestWorker", "ingestWorker"),
    ("api", "api"),
    ("toolsMcp", "toolsBackend.mcp"),
])
def test_hpa_without_cpu_request_fails(key: str, path: str) -> None:
    proc = _render(f"autoscaling.{key}.enabled=true", f"{path}.resources.requests.cpu=null")
    assert proc.returncode != 0
    assert f"{path}.resources.requests.cpu" in proc.stderr


def test_keda_does_not_need_a_cpu_request() -> None:
    # KEDA skaliert nach Auftraegen, nicht nach CPU.
    proc = _render(
        "autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda",
        "ingestWorker.resources.requests.cpu=null", api_versions=(KEDA_API,),
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("pool", ["ingestWorker", "ingestWorkerIo"])
def test_ingest_without_io_pool_fails(pool: str) -> None:
    # Ohne OCR-Pool bleibt jeder Upload liegen, ohne IO-Pool laufen weder
    # Importe noch Webhooks, Freigaben, Ticks oder der Reaper.
    proc = _render(f"{pool}.enabled=false")
    assert proc.returncode != 0
    assert f"{pool}.enabled" in proc.stderr


def test_ingest_switched_off_entirely_renders() -> None:
    proc = _render("ingestBackend.enabled=false", "ingestWorker.enabled=false", "ingestWorkerIo.enabled=false")
    assert proc.returncode == 0, proc.stderr


# Je Volume: (Pfad des persistence-Blocks, Schalter zum Einschalten, Replikenschluessel, autoscaling-Schluessel)
_VOLUMES = {
    "embeddings": ("embeddings.persistence", ("embeddings.enabled=true",), "embeddings.replicas", None),
    "reranker": ("reranker.persistence", ("reranker.enabled=true",), "reranker.replicas", None),
    "runtimeBots": ("runtime.botsPersistence", ("runtime.botsPersistence.enabled=true",), "runtime.replicas", "runtime"),
    "ocrCache": ("ingestWorker.modelCache.persistence", ("ingestWorker.modelCache.persistence.enabled=true",),
                 "ingestWorker.replicas", "ingestWorker"),
}


def _several_replicas_cases() -> list:
    cases = []
    for name, (path, on, replicas, auto) in _VOLUMES.items():
        cases.append(pytest.param(path, replicas, (*on, f"{replicas}=2"), id=f"{name}-replicas"))
        cases.append(pytest.param(path, replicas, (*on, f"{path}.existingClaim=claim", f"{replicas}=2"),
                                  id=f"{name}-existingClaim"))
        # Ein vom Chart angelegtes ReadOnlyMany-PVC waere leer und nicht beschreibbar.
        cases.append(pytest.param(path, replicas, (*on, f"{path}.accessModes={{ReadOnlyMany}}", f"{replicas}=2"),
                                  id=f"{name}-rox-without-claim"))
        if auto:
            cases.append(pytest.param(path, f"autoscaling.{auto}.maxReplicas",
                                      (*on, f"autoscaling.{auto}.enabled=true", f"autoscaling.{auto}.maxReplicas=3"),
                                      id=f"{name}-autoscaling"))
    return cases


@pytest.mark.parametrize(("path", "field", "sets"), _several_replicas_cases())
def test_rwo_volume_with_several_replicas_fails(path: str, field: str, sets: tuple[str, ...]) -> None:
    proc = _render(*sets)
    assert proc.returncode != 0
    # Nur Feldnamen: der Replikenschluessel, der gerade zaehlt, accessModes
    # (auch bei existingClaim) und der Ausweg.
    assert proc.stderr.split("Error: ")[-1].split(": ", 1)[-1].startswith(f"{field} ist groesser als 1"), proc.stderr
    assert f"{path}.accessModes" in proc.stderr
    assert f"{path}.existingClaim" in proc.stderr
    assert f"{path}.sameNodeReplicas" in proc.stderr


@pytest.mark.parametrize("sets", [
    # Abgeschaltete Dienste bzw. ein abgeschalteter Cache zaehlen nicht.
    ("embeddings.replicas=2",),
    ("reranker.replicas=2",),
    ("runtime.enabled=false", "runtime.botsPersistence.enabled=true", "runtime.replicas=2"),
    ("ingestWorker.modelCache.enabled=false", "ingestWorker.modelCache.persistence.enabled=true",
     "ingestWorker.replicas=2"),
])
def test_rwo_check_ignores_what_is_not_mounted(sets: tuple[str, ...]) -> None:
    proc = _render(*sets)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("name", list(_VOLUMES))
def test_rwo_with_same_node_replicas_renders(name: str) -> None:
    path, on, replicas, _ = _VOLUMES[name]
    proc = _render(*on, f"{replicas}=2", f"{path}.sameNodeReplicas=true")
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("name", list(_VOLUMES))
@pytest.mark.parametrize("mode", ["ReadWriteMany", "ReadOnlyMany"])
def test_shared_access_mode_with_several_replicas_renders(name: str, mode: str) -> None:
    # ReadOnlyMany mit einem vorbefuellten fremden Claim.
    path, on, replicas, _ = _VOLUMES[name]
    proc = _render(*on, f"{replicas}=2", f"{path}.existingClaim=claim", f"{path}.accessModes={{{mode}}}")
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("sets", [
    # KEDA bis null herunter, hoechstens eine Replik: RWO genuegt.
    # replicas zaehlt unter Autoscaling nicht, auch wenn es noch auf 2 steht.
    ("ingestWorker.modelCache.persistence.enabled=true", "autoscaling.ingestWorker.enabled=true",
     "autoscaling.ingestWorker.engine=keda", "autoscaling.ingestWorker.minReplicas=0",
     "autoscaling.ingestWorker.maxReplicas=1", "ingestWorker.replicas=2"),
    ("runtime.botsPersistence.enabled=true", "autoscaling.runtime.enabled=true",
     "autoscaling.runtime.minReplicas=1", "autoscaling.runtime.maxReplicas=1", "runtime.replicas=2"),
])
def test_rwo_single_replica_autoscaling_max1_renders(sets: tuple[str, ...]) -> None:
    proc = _render(*sets, api_versions=(KEDA_API,))
    assert proc.returncode == 0, proc.stderr


def test_runtime_rwo_bots_use_recreate() -> None:
    runtime = _deployment(_docs("runtime.botsPersistence.enabled=true"), "t-weave-runtime")
    assert runtime["spec"]["strategy"] == {"type": "Recreate"}
    shared = _deployment(
        _docs("runtime.botsPersistence.enabled=true", "runtime.botsPersistence.accessModes={ReadWriteMany}"),
        "t-weave-runtime",
    )
    assert "strategy" not in shared["spec"]
    assert "strategy" not in _deployment(_docs(), "t-weave-runtime")["spec"]


def test_io_pool_grace_covers_the_import_chunk_budget() -> None:
    # A chunk holds its slot for at most IMPORT_CHUNK_BUDGET_SECONDS (300 s)
    # plus one page; the IO grace lets it finish on a warm shutdown.
    io = _deployment(_docs(), "t-weave-ingest-worker-io")
    assert io["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 360


def test_io_pool_recycles_children_less_often() -> None:
    # The IO pool loads no models; a tick every 30 s otherwise recycles a
    # child (and its DB pool) every few minutes. OCR keeps the
    # value from weave.yaml.
    docs = _docs()
    assert _env(_deployment(docs, "t-weave-ingest-worker-io"))["CELERY_MAX_TASKS_PER_CHILD"] == "100"
    assert _env(_deployment(docs, "t-weave-ingest-worker"))["CELERY_MAX_TASKS_PER_CHILD"] == "5"
    tuned = _docs("ingestWorkerIo.maxTasksPerChild=50", "config.ingest.CELERY_MAX_TASKS_PER_CHILD=3")
    assert _env(_deployment(tuned, "t-weave-ingest-worker-io"))["CELERY_MAX_TASKS_PER_CHILD"] == "50"
    assert _env(_deployment(tuned, "t-weave-ingest-worker"))["CELERY_MAX_TASKS_PER_CHILD"] == "3"


def test_io_pool_recycling_falls_back_or_fails_on_bad_values() -> None:
    # null: the IO pool takes the shared config.ingest value again.
    fallback = _docs("ingestWorkerIo.maxTasksPerChild=null", "config.ingest.CELERY_MAX_TASKS_PER_CHILD=7")
    assert _env(_deployment(fallback, "t-weave-ingest-worker-io"))["CELERY_MAX_TASKS_PER_CHILD"] == "7"
    # A value celery would refuse at start fails the render instead.
    proc = _render("ingestWorkerIo.maxTasksPerChild=-1")
    assert proc.returncode != 0
    assert "ingestWorkerIo.maxTasksPerChild" in proc.stderr



def _grace(docs: list[dict], name: str) -> int:
    return _deployment(docs, name)["spec"]["template"]["spec"]["terminationGracePeriodSeconds"]


def test_ocr_grace_follows_the_deployment_strategy() -> None:
    # RollingUpdate: the new pod starts beside the draining one, so the
    # running job may finish -- up to Celery's hard limit (1800 s) plus 30 s.
    rolling = _docs()
    assert "strategy" not in _deployment(rolling, "t-weave-ingest-worker")["spec"]
    assert _grace(rolling, "t-weave-ingest-worker") == 1830
    # Recreate (RWO model cache): the whole pool stops at once; a long
    # grace would stall all OCR for up to 30 min, so it stays short.
    recreate = _docs("ingestWorker.modelCache.persistence.enabled=true")
    assert _deployment(recreate, "t-weave-ingest-worker")["spec"]["strategy"] == {"type": "Recreate"}
    assert _grace(recreate, "t-weave-ingest-worker") == 120
    shared = _docs("ingestWorker.modelCache.persistence.enabled=true",
                   "ingestWorker.modelCache.persistence.accessModes={ReadWriteMany}")
    assert _grace(shared, "t-weave-ingest-worker") == 1830
    # A raised hard limit raises the automatic grace with it; so does a soft
    # limit above it (the worker runs with max(soft, hard), celery_app.py).
    longer = _docs("config.ingest.CELERY_TASK_TIME_LIMIT_SECONDS=3600")
    assert _grace(longer, "t-weave-ingest-worker") == 3630
    soft_only = _docs("config.ingest.CELERY_TASK_SOFT_TIME_LIMIT_SECONDS=3000")
    assert _grace(soft_only, "t-weave-ingest-worker") == 3030
    below_soft = _docs("config.ingest.CELERY_TASK_TIME_LIMIT_SECONDS=0")
    assert _grace(below_soft, "t-weave-ingest-worker") == 1530
    # An explicit value wins, with either strategy.
    assert _grace(_docs("ingestWorker.terminationGracePeriodSeconds=600"), "t-weave-ingest-worker") == 600
    explicit_recreate = _docs("ingestWorker.modelCache.persistence.enabled=true",
                              "ingestWorker.terminationGracePeriodSeconds=600")
    assert _grace(explicit_recreate, "t-weave-ingest-worker") == 600
    # The IO pool keeps its own value.
    assert _grace(rolling, "t-weave-ingest-worker-io") == 360


def test_worker_pools_wait_for_running_tasks_on_scale_in() -> None:
    assert _grace(_docs(), "t-weave-knowledge-worker") == 300
    assert _grace(_docs("knowledgeWorker.terminationGracePeriodSeconds=900"), "t-weave-knowledge-worker") == 900
    proc = _render("knowledgeWorker.terminationGracePeriodSeconds=null")
    assert proc.returncode != 0
    assert "knowledgeWorker.terminationGracePeriodSeconds" in proc.stderr
    # Compose gives the same worker the same time.
    compose = yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.weave.yml").read_text())
    assert compose["services"]["weave-knowledge-worker"]["stop_grace_period"] == "300s"



def test_io_and_knowledge_workers_use_recreate() -> None:
    docs = _docs()
    assert _deployment(docs, "t-weave-ingest-worker-io")["spec"]["strategy"] == {"type": "Recreate"}
    assert _deployment(docs, "t-weave-knowledge-worker")["spec"]["strategy"] == {"type": "Recreate"}
    rolling = _docs("ingestWorkerIo.strategyType=RollingUpdate", "knowledgeWorker.strategyType=RollingUpdate")
    assert "strategy" not in _deployment(rolling, "t-weave-ingest-worker-io")["spec"]
    assert _deployment(rolling, "t-weave-knowledge-worker")["spec"]["strategy"] == {"type": "RollingUpdate"}
    for pool in ("ingestWorkerIo", "knowledgeWorker"):
        proc = _render(f"{pool}.strategyType=recreate")
        assert proc.returncode != 0 and f"{pool}.strategyType" in proc.stderr


# The overlap tests below were sized for the old ceiling of 200; they pin it
# so they keep testing the overlap rules, not the default's headroom.
_CEILING_200 = "postgresql.maxConnections=200"


def _overlap_pools(stderr: str) -> list[str]:
    match = re.search(r"Ueberlappung drainender Pods von ([\w, ]+) \(", stderr)
    assert match, stderr
    return match.group(1).split(", ")


@pytest.mark.parametrize(("pool", "replicas"), [("ingestWorkerIo", 3), ("knowledgeWorker", 4)])
def test_worker_drain_overlap_counts_every_pool(pool: str, replicas: int) -> None:
    # A pool with fixed replicas: Recreate never runs old and new pods side
    # by side, RollingUpdate may drain every replica beside its successor
    # for the whole grace -- and then the defaults no longer fit.
    sets = (*ALL_AUTOSCALING, _CEILING_200, f"autoscaling.{pool}.enabled=false", f"{pool}.replicas={replicas}")
    assert _render(*sets).returncode == 0
    proc = _render(*sets, f"{pool}.strategyType=RollingUpdate")
    assert proc.returncode != 0
    assert pool in _overlap_pools(proc.stderr)


def test_ocr_drain_overlap_counts_in_the_budget() -> None:
    # RollingUpdate with 1830 s grace: 6 OCR replicas count twice and
    # overrun 200 together with the other defaults.
    proc = _render(*ALL_AUTOSCALING, _CEILING_200, "autoscaling.ingestWorker.maxReplicas=6")
    assert proc.returncode != 0
    assert "ingestWorker" in _overlap_pools(proc.stderr)
    # Recreate (RWO cache, 120 s grace): no overlap, 6 replicas fit.
    proc = _render(*ALL_AUTOSCALING, _CEILING_200, "autoscaling.ingestWorker.maxReplicas=6",
                   "ingestWorker.modelCache.persistence.enabled=true",
                   "ingestWorker.modelCache.persistence.sameNodeReplicas=true")
    assert proc.returncode == 0, proc.stderr
    # A short explicit grace drains within the reserve: no overlap either.
    proc = _render(*ALL_AUTOSCALING, _CEILING_200, "autoscaling.ingestWorker.maxReplicas=6",
                   "ingestWorker.terminationGracePeriodSeconds=120")
    assert proc.returncode == 0, proc.stderr


def test_recreate_with_autoscaling_still_counts_the_drain() -> None:
    # Without an HPA scale-down policy every pod above minReplicas can go at
    # once and come back within the grace: Recreate only removes the
    # overlap for fixed replicas.
    base = (*ALL_AUTOSCALING, "autoscaling.knowledgeWorker.maxReplicas=4")
    proc = _render(*base, "postgresql.maxConnections=205")
    assert proc.returncode != 0
    assert "knowledgeWorker" in _overlap_pools(proc.stderr)
    # 219 = 216 plus the knowledge background pool (1 pod x 3).
    assert _render(*base, "postgresql.maxConnections=218").returncode != 0
    assert _render(*base, "postgresql.maxConnections=219").returncode == 0


@pytest.mark.parametrize("sets", [
    ("ingestWorker.terminationGracePeriodSeconds=1800s",),
    ("knowledgeWorker.terminationGracePeriodSeconds=5m",),
])
def test_non_numeric_grace_fails(sets: tuple[str, ...]) -> None:
    proc = _render(*sets)
    assert proc.returncode != 0
    assert "terminationGracePeriodSeconds muss eine ganze Zahl" in proc.stderr


# --- PodDisruptionBudgets und Autoscaler-Schutz ----------------------

# Je Workload: (Schalter zum Einschalten, Replikenschluessel, autoscaling-Schluessel, Komponente)
_PDB_WORKLOADS = {
    "ingestBackend": ((), "ingestBackend.replicas", "ingestBackend", "ingest-backend"),
    "ingestWorker": ((), "ingestWorker.replicas", "ingestWorker", "ingest-worker"),
    "ingestWorkerIo": ((), "ingestWorkerIo.replicas", "ingestWorkerIo", "ingest-worker-io"),
    "ingestFrontend": ((), "ingestFrontend.replicas", "ingestFrontend", "ingest-frontend"),
    "knowledge": ((), "knowledge.replicas", "knowledge", "knowledge"),
    "knowledgeWorker": ((), "knowledgeWorker.replicas", "knowledgeWorker", "knowledge-worker"),
    "retrieval": ((), "retrieval.replicas", "retrieval", "retrieval"),
    "runtime": ((), "runtime.replicas", "runtime", "runtime"),
    "api": ((), "api.replicas", "api", "api"),
    "toolsBackend": ((), "toolsBackend.replicas", "toolsBackend", "tools-backend"),
    "toolsMcp": ((), "toolsBackend.mcp.replicas", "toolsMcp", "tools-mcp"),
    "chat": ((), "chat.replicas", "chat", "chat"),
    "embeddings": (("embeddings.enabled=true", "embeddings.persistence.enabled=false"),
                   "embeddings.replicas", None, "embeddings"),
    "reranker": (("reranker.enabled=true", "reranker.persistence.enabled=false"),
                 "reranker.replicas", None, "reranker"),
}


def _pdbs(docs: list[dict]) -> dict[str, dict]:
    return {doc["metadata"]["name"].removeprefix("t-weave-"): doc for doc in docs
            if doc["kind"] == "PodDisruptionBudget"}


@pytest.mark.parametrize("key", list(_PDB_WORKLOADS))
def test_pdbs_only_for_multi_replica_workloads(key: str) -> None:
    """A PDB with maxUnavailable 1 exists for every workload that can run
    more than one replica (replicas, or maxReplicas under autoscaling): a
    drain then takes one pod at a time. With 1 replica it would protect
    nothing. Unready pods never block a drain (AlwaysAllow)."""
    on, replicas, auto, component = _PDB_WORKLOADS[key]
    assert component not in _pdbs(_docs(*on))
    docs = _docs(*on, f"{replicas}=2")
    pdbs = _pdbs(docs)
    assert set(pdbs) == {component}
    pdb = pdbs[component]
    assert pdb["apiVersion"] == "policy/v1"
    assert pdb["spec"]["maxUnavailable"] == 1
    assert pdb["spec"]["unhealthyPodEvictionPolicy"] == "AlwaysAllow"
    assert pdb["spec"]["selector"]["matchLabels"] == _deployment(docs, f"t-weave-{component}")[
        "spec"]["selector"]["matchLabels"]
    # Switched off chart-wide: none.
    assert not _pdbs(_docs(*on, f"{replicas}=2", "podDisruptionBudgets.enabled=false"))
    if auto:
        extra = ("ingestWorker.resources.limits.cpu=1",) if key == "ingestWorker" else ()
        # Under autoscaling maxReplicas counts, not replicas: a scaled-out
        # workload is protected even with minReplicas 1.
        assert set(_pdbs(_docs(*on, *extra, f"autoscaling.{auto}.enabled=true",
                               f"autoscaling.{auto}.minReplicas=1"))) == {component}
        assert not _pdbs(_docs(*on, *extra, f"{replicas}=3", f"autoscaling.{auto}.enabled=true",
                               f"autoscaling.{auto}.maxReplicas=1"))


def test_pdbs_skip_workloads_that_do_not_run() -> None:
    assert not _pdbs(_docs("chat.enabled=false", "chat.replicas=2"))
    # The MCP server only runs with toolsBackend.
    assert not _pdbs(_docs("toolsBackend.enabled=false", "toolsBackend.mcp.replicas=2"))
    assert not _pdbs(_docs("toolsBackend.mcp.enabled=false", "toolsBackend.mcp.replicas=2"))
    # KEDA with at most one replica: no PDB, whatever replicas says.
    assert not _pdbs(_docs("autoscaling.ingestWorker.enabled=true", "autoscaling.ingestWorker.engine=keda",
                           "autoscaling.ingestWorker.minReplicas=0", "autoscaling.ingestWorker.maxReplicas=1",
                           "ingestWorker.replicas=2", api_versions=(KEDA_API,)))


@pytest.mark.parametrize(("sets", "component"), [
    (("embeddings.enabled=true", "embeddings.replicas=2", "embeddings.persistence.sameNodeReplicas=true"),
     "embeddings"),
    (("reranker.enabled=true", "reranker.replicas=2", "reranker.persistence.sameNodeReplicas=true"), "reranker"),
    (("runtime.botsPersistence.enabled=true", "runtime.replicas=2",
      "runtime.botsPersistence.sameNodeReplicas=true"), "runtime"),
    (("ingestWorker.modelCache.persistence.enabled=true", "ingestWorker.replicas=2",
      "ingestWorker.modelCache.persistence.sameNodeReplicas=true"), "ingest-worker"),
])
def test_no_pdb_for_replicas_sharing_one_rwo_volume(sets: tuple[str, ...], component: str) -> None:
    """Replicas on one ReadWriteOnce volume cannot move one at a time: the
    replacement of an evicted pod cannot attach the volume elsewhere (or the
    node is cordoned), and a PDB would hold the drain forever."""
    assert component not in _pdbs(_docs(*sets))


def test_pdb_for_replicas_on_a_shared_volume() -> None:
    docs = _docs("embeddings.enabled=true", "embeddings.replicas=2",
                 "embeddings.persistence.accessModes={ReadWriteMany}")
    assert "embeddings" in _pdbs(docs)


def test_ocr_pods_opt_out_of_autoscaler_eviction() -> None:
    """Cluster autoscaler and Karpenter must not evict an OCR pod mid-job to
    consolidate its node; the IO pool keeps its short tasks evictable."""
    docs = _docs()
    ocr = _deployment(docs, "t-weave-ingest-worker")["spec"]["template"]["metadata"]["annotations"]
    assert ocr["cluster-autoscaler.kubernetes.io/safe-to-evict"] == "false"
    assert ocr["karpenter.sh/do-not-disrupt"] == "true"
    io = _deployment(docs, "t-weave-ingest-worker-io")["spec"]["template"]["metadata"].get("annotations") or {}
    assert "cluster-autoscaler.kubernetes.io/safe-to-evict" not in io
    assert "karpenter.sh/do-not-disrupt" not in io
    # Opt back in per key with null.
    off = _deployment(_docs(r"ingestWorker.podAnnotations.karpenter\.sh/do-not-disrupt=null"),
                      "t-weave-ingest-worker")["spec"]["template"]["metadata"]["annotations"]
    assert "karpenter.sh/do-not-disrupt" not in off
    assert off["cluster-autoscaler.kubernetes.io/safe-to-evict"] == "false"


# --- Chat-Pfad: Grace und preStop ------------------------------------

_CHAT_PATH = {"runtime": (210, 10), "api": (240, 10), "retrieval": (30, 5), "chat": (240, 10)}


def test_chat_path_pods_drain_before_stopping() -> None:
    """runtime, api, retrieval and chat finish running turns on SIGTERM: a
    preStop pause keeps the pod reachable until it is out of the endpoints,
    and the grace covers a full agent turn. The api waits at least as long
    as the runtime it streams from."""
    docs = _docs()
    for key, (grace, pause) in _CHAT_PATH.items():
        spec = _deployment(docs, f"t-weave-{key}")["spec"]["template"]["spec"]
        assert spec["terminationGracePeriodSeconds"] == grace, key
        container = spec["containers"][0]
        assert container["lifecycle"]["preStop"]["exec"]["command"] == ["sleep", str(pause)], key
    assert _CHAT_PATH["api"][0] >= _CHAT_PATH["runtime"][0]
    # Compose: the same graces (no preStop there, no endpoints to leave). The
    # chat frontend runs only in the Helm path.
    services = yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.weave.yml").read_text())["services"]
    for key in ("runtime", "api", "retrieval"):
        assert services[f"weave-{key}"]["stop_grace_period"] == f"{_CHAT_PATH[key][0]}s", key


def test_chat_path_drain_values_are_checked() -> None:
    # A pause of 0 drops the preStop hook.
    runtime = _deployment(_docs("runtime.preStopSleepSeconds=0"), "t-weave-runtime")
    assert "lifecycle" not in runtime["spec"]["template"]["spec"]["containers"][0]
    # Pause 0 for the grace cases, so only the grace check can reject them.
    for bad, *rest in (("runtime.terminationGracePeriodSeconds=3m", "runtime.preStopSleepSeconds=0"),
                       ("runtime.terminationGracePeriodSeconds=null", "runtime.preStopSleepSeconds=0"),
                       ("api.preStopSleepSeconds=10s",)):
        proc = _render(bad, *rest)
        assert proc.returncode != 0, bad
        assert f"{bad.split('=')[0]} muss eine ganze Zahl" in proc.stderr, bad
    # The pause counts against the grace: it must be shorter.
    proc = _render("retrieval.preStopSleepSeconds=30")
    assert proc.returncode != 0
    assert "retrieval.preStopSleepSeconds" in proc.stderr
    # Numbers that would overflow to 0 are rejected, not rendered as 0.
    for bad in ("runtime.terminationGracePeriodSeconds=99999999999999999999", "chat.preStopSleepSeconds=99999999999999999999"):
        proc = _render(bad, "runtime.preStopSleepSeconds=0")
        assert proc.returncode != 0, bad
        assert f"{bad.split('=')[0]} muss eine ganze Zahl" in proc.stderr, bad


def test_recreated_runtime_skips_the_pre_stop_pause() -> None:
    """With bots on ReadWriteOnce the runtime is recreated: no other pod takes
    over traffic, so a pause would only lengthen the chat outage."""
    runtime = _deployment(_docs("runtime.botsPersistence.enabled=true"), "t-weave-runtime")
    assert runtime["spec"]["strategy"] == {"type": "Recreate"}
    pod = runtime["spec"]["template"]["spec"]
    assert pod["terminationGracePeriodSeconds"] == 210
    assert "lifecycle" not in pod["containers"][0]
    shared = _deployment(_docs("runtime.botsPersistence.enabled=true",
                               "runtime.botsPersistence.accessModes={ReadWriteMany}"), "t-weave-runtime")
    assert shared["spec"]["template"]["spec"]["containers"][0]["lifecycle"]["preStop"]["exec"]["command"] == [
        "sleep", "10"]


def _notes(*sets: str) -> str:
    """NOTES.txt rendered with the given values. `helm template` skips
    NOTES.txt and `helm install --dry-run=client` still wants a cluster on
    Helm 3 (CI), so a copy of the chart renders the same text as a
    ConfigMap instead."""
    with tempfile.TemporaryDirectory() as tmp:
        chart = Path(tmp) / "weave"
        shutil.copytree(CHART, chart)
        notes = chart / "templates" / "NOTES.txt"
        (chart / "templates" / "_zz_test_notes.tpl").write_text(
            '{{- define "test.notes" -}}\n' + notes.read_text(encoding="utf-8") + "\n{{- end -}}\n", encoding="utf-8")
        notes.unlink()
        (chart / "templates" / "zz-test-notes.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: test-notes\n"
            'data:\n  notes: {{ include "test.notes" . | quote }}\n', encoding="utf-8")
        cmd = ["helm", "template", "t", str(chart), "--show-only", "templates/zz-test-notes.yaml",
               "--set", "secrets.existingSecret=s"]
        for value in sets:
            cmd += ["--set", value]
        proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return yaml.safe_load(proc.stdout)["data"]["notes"]


def test_notes_warn_when_bundled_redis_runs_without_persistence() -> None:
    """The default (bundled Redis, no persistence) loses queued tasks
    on every Redis restart; NOTES says what heals itself and when."""
    warning = "Redis ohne Persistenz"
    notes = _notes()
    assert warning in notes
    assert "nach etwa 10 Minuten" in notes
    assert "redis.bundled.persistence.enabled" in notes
    flat = " ".join(notes.split())
    assert "keinen Watchdog" not in flat and "rollout restart" not in flat
    assert warning not in _notes("redis.bundled.persistence.enabled=true")
    assert warning not in _notes("redis.mode=external", "redis.external.host=redis.example")



# --- Hintergrund-Pool fuer Weave-Knowledge ---------------------------


def _worker_command(docs: list[dict], name: str) -> list[str]:
    return _deployment(docs, name)["spec"]["template"]["spec"]["containers"][0]["command"]


def test_services_that_migrate_at_start_are_not_restarted_by_liveness_for_an_hour() -> None:
    docs = _docs()
    for name in ("t-weave-ingest-backend", "t-weave-knowledge", "t-weave-api"):
        container = _deployment(docs, name)["spec"]["template"]["spec"]["containers"][0]
        assert "RUN_ALEMBIC_ON_STARTUP" in _env(_deployment(docs, name)), name
        startup, liveness = container["startupProbe"], container["livenessProbe"]
        assert startup["httpGet"] == liveness["httpGet"], name
        assert startup["periodSeconds"] * startup["failureThreshold"] == 3600, name
    without = _deployment(_docs("api.probes.startup.enabled=false"), "t-weave-api")
    assert "startupProbe" not in without["spec"]["template"]["spec"]["containers"][0]


def test_values_of_a_release_without_startup_probes_still_render() -> None:
    sections = {"t-weave-ingest-backend": "ingestBackend", "t-weave-knowledge": "knowledge", "t-weave-api": "api"}
    reused = _docs(*(f"{section}.probes.startup=null" for section in sections.values()))
    current = _docs()
    for name in sections:
        assert _deployment(reused, name) == _deployment(current, name)


def test_knowledge_worker_pools_split_queues_and_grace() -> None:
    """reindex_all and build_memory run in their own pool, so they never
    hold the slots that index new releases."""
    docs = _docs()
    index = _worker_command(docs, "t-weave-knowledge-worker")
    background = _worker_command(docs, "t-weave-knowledge-worker-background")
    assert index[index.index("-Q") + 1] == "weave.knowledge.index"
    assert background[background.index("-Q") + 1] == "weave.knowledge.background"
    assert "--concurrency=2" in index and "--concurrency=1" in background
    # No -n: the liveness probe pings celery@$HOSTNAME in both pools.
    assert "-n" not in background
    for name in ("t-weave-knowledge-worker", "t-weave-knowledge-worker-background"):
        probe = _deployment(docs, name)["spec"]["template"]["spec"]["containers"][0]["livenessProbe"]
        assert probe["exec"]["command"] == ["sh", "-c", "celery -A app.workers.tasks inspect ping -d celery@$HOSTNAME"]
    assert _grace(docs, "t-weave-knowledge-worker") == 300
    assert _grace(docs, "t-weave-knowledge-worker-background") == 120
    assert _deployment(docs, "t-weave-knowledge-worker-background")["spec"]["strategy"] == {"type": "Recreate"}
    # A long reindex is not evicted by the cluster autoscaler.
    annotations = _deployment(docs, "t-weave-knowledge-worker-background")["spec"]["template"]["metadata"]["annotations"]
    assert annotations["cluster-autoscaler.kubernetes.io/safe-to-evict"] == "false"
    assert _env(_deployment(docs, "t-weave-knowledge-worker-background"))["REDIS_URL"].endswith("/1")


def test_knowledge_index_worker_takes_both_queues_without_the_background_pool() -> None:
    docs = _docs("knowledgeWorkerBackground.enabled=false")
    assert "t-weave-knowledge-worker-background" not in _kinds(docs, "Deployment")
    index = _worker_command(docs, "t-weave-knowledge-worker")
    assert index[index.index("-Q") + 1] == "weave.knowledge.index,weave.knowledge.background"


def test_knowledge_background_pool_has_replicas_while_the_index_pool_autoscales() -> None:
    docs = _docs("autoscaling.knowledgeWorker.enabled=true")
    assert "replicas" not in _deployment(docs, "t-weave-knowledge-worker")["spec"]
    assert _deployment(docs, "t-weave-knowledge-worker-background")["spec"]["replicas"] == 1
    assert "t-weave-knowledge-worker-background" not in {
        d["metadata"]["name"] for d in docs if d["kind"] == "HorizontalPodAutoscaler"}


def test_knowledge_background_concurrency_from_weave_yaml_or_override() -> None:
    docs = _docs("knowledgeWorkerBackground.concurrency=3")
    assert "--concurrency=3" in _worker_command(docs, "t-weave-knowledge-worker-background")
    proc = _render("knowledgeWorkerBackground.terminationGracePeriodSeconds=null")
    assert proc.returncode != 0 and "knowledgeWorkerBackground.terminationGracePeriodSeconds" in proc.stderr


def test_knowledge_background_pool_follows_its_parent_in_every_check() -> None:
    """Without knowledgeWorker the background pool does not run; config and
    resource checks must not treat it as running."""
    sized = [value for value in FULLY_SIZED if not value.startswith("knowledgeWorkerBackground.")]
    proc = _render("knowledgeWorker.enabled=false", "global.requireResources=true",
                   "knowledgeWorkerBackground.resources=null", *sized)
    assert proc.returncode == 0, proc.stderr
    assert "t-weave-knowledge-worker-background" not in _kinds(_docs("knowledgeWorker.enabled=false"), "Deployment")


def test_knowledge_background_pool_rejects_autoscaling_and_name_collisions() -> None:
    proc = _render("autoscaling.knowledgeWorkerBackground.enabled=true")
    assert proc.returncode != 0 and "autoscaling.knowledgeWorkerBackground" in proc.stderr
    proc = _render("fullnameOverride=" + "x" * 46)
    assert proc.returncode != 0 and "Release-Name ist zu lang" in proc.stderr


# ---------------------------------------------------------------------------
# Compose trennt OCR- und IO-Worker
# ---------------------------------------------------------------------------


def test_compose_splits_ocr_and_io_workers() -> None:
    """Ticks, release deliveries and webhooks no longer wait behind a running
    OCR: two worker services with disjoint queues, each with a stop grace
    that covers its longest task, sharing one environment anchor."""
    text = (REPO_ROOT / "deploy" / "docker-compose.weave.yml").read_text()
    services = yaml.safe_load(text)["services"]
    ocr, io = services["weave-ingest-worker"], services["weave-ingest-worker-io"]

    ocr_queues = set(ocr["environment"]["CELERY_QUEUES"].split(","))
    io_queues = set(io["environment"]["CELERY_QUEUES"].split(","))
    assert io_queues == {"weave.ingest.default"}
    # The OCR worker serves both OCR lanes.
    assert ocr_queues == {"weave.ingest.ocr", "weave.ingest.ocr.interactive"} and not ocr_queues & io_queues
    # Together they consume what the image consumes without CELERY_QUEUES.
    dockerfile = (REPO_ROOT / "services" / "ingest" / "backend" / "worker.Dockerfile").read_text()
    image_default = dockerfile.split("CELERY_QUEUES:-", 1)[1].split("}", 1)[0]
    assert set(image_default.split(",")) == ocr_queues | io_queues

    assert ocr["stop_grace_period"] == "120s" and io["stop_grace_period"] == "360s"
    assert io["image"] == ocr["image"]
    assert io["environment"]["CELERY_WORKER_CONCURRENCY"] == "${INGEST_IO_WORKER_CONCURRENCY:-2}"
    assert io["mem_limit"] == "${WORKER_IO_MEMORY_LIMIT:-1g}"
    # No models in the IO pool: no model volume, and its children are not
    # recycled every few ticks like an OCR child.
    assert "volumes" not in io
    assert io["environment"]["CELERY_MAX_TASKS_PER_CHILD"] == "100"
    # Small pools like the chart's (dbPool 2/0): the split costs no connections.
    for worker in (ocr, io):
        assert worker["environment"]["DB_POOL_SIZE"] == "2" and worker["environment"]["DB_MAX_OVERFLOW"] == "0"

    # One shared environment (anchor), only the pool knobs differ.
    shared = {k: v for k, v in ocr["environment"].items()
              if k not in {"CELERY_QUEUES", "CELERY_WORKER_CONCURRENCY", "CELERY_MAX_TASKS_PER_CHILD"}}
    assert shared.items() <= io["environment"].items()
    assert "x-ingest-worker-env: &ingest-worker-env" in text

    local = yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.local.yml").read_text())["services"]
    for name in ("weave-ingest-worker", "weave-ingest-worker-io"):
        assert local[name]["profiles"] == ["ocr"]
        assert local[name]["build"]["dockerfile"] == "worker.Dockerfile"


def test_compose_chat_path_waits_for_running_answers() -> None:
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    services = yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.weave.yml").read_text())["services"]
    services |= yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.chat-scale-test.yml").read_text())["services"]
    for name, key in (
        ("weave-retrieval", "retrieval"), ("weave-runtime", "runtime"), ("weave-api", "api"),
        ("weave-tools-frontend", "chat"), ("weave-tools-frontend-2", "chat"),
    ):
        assert services[name].get("stop_grace_period") == f"{values[key]['terminationGracePeriodSeconds']}s", name


# ---------------------------------------------------------------------------
# Modell-Warmup im initContainer des OCR-Pools
# ---------------------------------------------------------------------------


def test_ocr_pool_warms_models_in_an_init_container_with_the_cache_mounted() -> None:
    docs = _docs("ingestWorker.modelWarmup.profiles={ppocrv6_small_structurev3}")
    spec = _deployment(docs, "t-weave-ingest-worker")["spec"]["template"]["spec"]
    (init,) = spec["initContainers"]
    worker = spec["containers"][0]
    assert init["name"] == "model-warmup"
    assert init["image"] == worker["image"]
    assert init["command"] == ["python", "-m", "app.workers.model_warmup"]
    # The models land where the worker reads them: the model cache at $HOME.
    mounts = {m["name"]: m["mountPath"] for m in init["volumeMounts"]}
    assert mounts["model-cache"] == "/home/weave-ingest"
    env = {e["name"]: e.get("value") for e in init["env"]}
    assert env["HOME"] == "/home/weave-ingest"
    assert env["MODEL_WARMUP_PROFILES"] == "ppocrv6_small_structurev3"
    assert env["MODEL_WARMUP_REQUIRED"] == "false"
    # The worker's own environment (database for the admin default profile).
    worker_env = {e["name"] for e in worker["env"]}
    assert worker_env <= {e["name"] for e in init["env"]}
    assert init.get("resources") == worker.get("resources")
    # Only the OCR pool loads models.
    io_spec = _deployment(docs, "t-weave-ingest-worker-io")["spec"]["template"]["spec"]
    assert "initContainers" not in io_spec


def test_model_warmup_can_be_disabled_and_needs_the_cache() -> None:
    for sets in (("ingestWorker.modelWarmup.enabled=false",), ("ingestWorker.modelCache.enabled=false",)):
        spec = _deployment(_docs(*sets), "t-weave-ingest-worker")["spec"]["template"]["spec"]
        assert "initContainers" not in spec, sets
    spec = _deployment(_docs("ingestWorker.modelWarmup.required=true"), "t-weave-ingest-worker")["spec"]["template"]["spec"]
    env = {e["name"]: e.get("value") for e in spec["initContainers"][0]["env"]}
    assert env["MODEL_WARMUP_REQUIRED"] == "true" and env["MODEL_WARMUP_PROFILES"] == ""


def test_numeric_secret_values_are_not_rewritten(tmp_path) -> None:
    keys = {"WEAVE_DELEGATION_SECRET": "d" * 40, "WEAVE_N8N_WEBHOOK_SECRET": "n" * 40}

    def render(password: object) -> subprocess.CompletedProcess:
        values = tmp_path / "values.yaml"
        values.write_text(yaml.safe_dump({"secrets": {
            "existingSecret": "", "create": True, "values": {**keys, "POSTGRES_PASSWORD": password},
        }}))
        return subprocess.run(["helm", "template", "t", str(CHART), "-f", str(values)], capture_output=True, text=True)

    refused = render(12345678)
    assert refused.returncode != 0 and "secrets.values.POSTGRES_PASSWORD ist eine Zahl" in refused.stderr
    assert "12345678" not in refused.stderr and "1.2345678e+07" not in refused.stderr
    for password in ("12345678", 123456):
        proc = render(password)
        assert proc.returncode == 0, proc.stderr
        secret = next(d for d in yaml.safe_load_all(proc.stdout) if d and d["kind"] == "Secret")
        assert base64.b64decode(secret["data"]["POSTGRES_PASSWORD"]).decode() == str(password)
