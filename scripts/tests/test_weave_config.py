"""Tests for scripts/weave_config.py.

Run with any Python that has pytest + PyYAML, e.g.:
    services/tools/.venv/bin/python -m pytest scripts/tests -q
"""

from __future__ import annotations

import secrets
from pathlib import Path

import pytest
import yaml

import weave_config as wc

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# A small, self-contained weave.yaml used by most tests below, independent
# of the real repo weave.yaml so these tests stay stable as that file grows.
MINIMAL_YAML = """
shared:
  SHARED_SECRET:
    secret: true
    env_var: TEST_SHARED_SECRET
    required: true
    targets:
      - {service: alpha, var: SHARED_SECRET}
      - {service: beta, var: SHARED_SECRET}

  # Same underlying value, two DIFFERENT variable names across services --
  # the cross-name case (EMBEDDING_API_KEY / EMBEDDINGS_API_TOKEN in the
  # real config).
  CROSS_NAMED_SECRET:
    secret: true
    env_var: TEST_CROSS_NAMED_SECRET
    required: false
    targets:
      - {service: alpha, var: ALPHA_TOKEN}
      - {service: gamma, var: GAMMA_TOKEN}

  SHARED_MODEL:
    secret: false
    value: fake-embed
    type: string
    required: false
    targets:
      - {service: alpha, var: EMBEDDING_MODEL}
      - {service: beta, var: EMBEDDING_MODEL}

  SHARED_DIMENSION:
    secret: false
    value: 1536
    type: int
    required: false
    targets:
      - {service: alpha, var: EMBEDDING_DIMENSION}
      - {service: beta, var: EMBEDDING_DIMENSION}

services:
  alpha:
    settings:
      ALPHA_ONLY_SECRET:
        secret: true
        env_var: TEST_ALPHA_ONLY_SECRET
        required: true
      ALPHA_PORT:
        secret: false
        value: 9001
        type: int
        required: false

  beta:
    settings:
      BETA_LIST:
        secret: false
        value: ["a", "b"]
        type: json_list
        required: false

  gamma:
    settings: {}

  retrieval:
    settings:
      RERANK_PROVIDER:
        secret: false
        value: none
        type: string
        required: false
      SEARCH_TOP_K:
        secret: false
        value: 20
        type: int
        required: false
      EMBEDDING_MODEL:
        secret: false
        value: fake-embed
        type: string
        required: false
      EMBEDDING_DIMENSION:
        secret: false
        value: 1536
        type: int
        required: false

  reranker:
    settings:
      RERANKER_MAX_DOCUMENTS:
        secret: false
        value: 50
        type: int
        required: false

  knowledge:
    settings:
      EMBEDDING_MODEL:
        secret: false
        value: fake-embed
        type: string
        required: false
      EMBEDDING_DIMENSION:
        secret: false
        value: 1536
        type: int
        required: false
"""

# The two signing keys are fixed and not part of weave.yaml: `render`
# reads them from these environment variables and always requires both.
SIGNING_KEYS = {var: secrets.token_urlsafe(48) for var in wc.SIGNING_KEY_VARS}
SIGNING_KEY_LINES = "".join(f"{var}={value}\n" for var, value in SIGNING_KEYS.items())

REQUIRED_SECRET_ENV = {
    "TEST_SHARED_SECRET": "shared-secret-value-" + "s" * 32,
    "TEST_ALPHA_ONLY_SECRET": "alpha-only-value-" + "a" * 32,
    **SIGNING_KEYS,
}


def _line(config_path: Path, name: str) -> int:
    """weave.yaml line of the entry `name` -- what diagnostics name instead
    of the name itself."""
    lines = config_path.read_text(encoding="utf-8").splitlines()
    return next(i for i, line in enumerate(lines, start=1) if line.strip() == f"{name}:")


@pytest.fixture()
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "weave.yaml"
    path.write_text(MINIMAL_YAML, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------

def test_render_writes_shared_value_once_and_mirrors_it(tmp_path, config_path):
    out = tmp_path / "out.env"
    rc = wc.render(config_path, out, environ=dict(REQUIRED_SECRET_ENV))
    assert rc == 0

    rendered = wc.parse_env_file(out)
    # Same variable name on both sides -> exactly one line in the file,
    # correctly holding the shared value.
    shared = REQUIRED_SECRET_ENV["TEST_SHARED_SECRET"]
    assert rendered["SHARED_SECRET"] == shared
    assert list(out.read_text().splitlines()).count(f"SHARED_SECRET={shared}") == 1


def test_render_creates_secret_file_with_restrictive_permissions(tmp_path, config_path):
    out = tmp_path / "out.env"
    rc = wc.render(config_path, out, environ=dict(REQUIRED_SECRET_ENV))
    assert rc == 0
    assert out.stat().st_mode & 0o777 == 0o600


def test_render_mirrors_cross_named_shared_secret_into_both_variables(tmp_path, config_path):
    out = tmp_path / "out.env"
    environ = dict(REQUIRED_SECRET_ENV, TEST_CROSS_NAMED_SECRET="cross-value")
    rc = wc.render(config_path, out, environ=environ)
    assert rc == 0

    rendered = wc.parse_env_file(out)
    assert rendered["ALPHA_TOKEN"] == "cross-value"
    assert rendered["GAMMA_TOKEN"] == "cross-value"


def test_render_mirrors_shared_non_secret_defaults_identically(tmp_path, config_path):
    out = tmp_path / "out.env"
    rc = wc.render(config_path, out, environ=dict(REQUIRED_SECRET_ENV))
    assert rc == 0

    rendered = wc.parse_env_file(out)
    assert rendered["EMBEDDING_MODEL"] == "fake-embed"
    assert rendered["EMBEDDING_DIMENSION"] == "1536"


def test_render_serializes_json_list(tmp_path, config_path):
    out = tmp_path / "out.env"
    rc = wc.render(config_path, out, environ=dict(REQUIRED_SECRET_ENV))
    assert rc == 0
    rendered = wc.parse_env_file(out)
    assert rendered["BETA_LIST"] == '["a","b"]'


def test_render_fails_and_lists_every_missing_required_secret(tmp_path, config_path):
    out = tmp_path / "out.env"
    rc = wc.render(config_path, out, environ={})
    assert rc == 1
    assert not out.exists()


def test_render_allows_env_override_of_non_secret_default(tmp_path, config_path):
    out = tmp_path / "out.env"
    environ = dict(REQUIRED_SECRET_ENV, ALPHA_PORT="9999")
    rc = wc.render(config_path, out, environ=environ)
    assert rc == 0
    rendered = wc.parse_env_file(out)
    assert rendered["ALPHA_PORT"] == "9999"


# ---------------------------------------------------------------------------
# check: shared drift
# ---------------------------------------------------------------------------

def test_check_flags_drifted_shared_secret(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text("SHARED_SECRET=one-value\n", encoding="utf-8")
    other_file = tmp_path / "beta.env"
    other_file.write_text("SHARED_SECRET=different-value\n", encoding="utf-8")

    findings = wc.check(config_path, env_file, {"beta": other_file})
    messages = [f.message for f in findings]
    where = f"{config_path}:{_line(config_path, 'SHARED_SECRET')})"
    assert any(where in m and "auseinander" in m and "SHARED_SECRET" not in m for m in messages)


def test_check_flags_drifted_cross_named_secret(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "ALPHA_TOKEN=value-a\nGAMMA_TOKEN=value-b\n", encoding="utf-8"
    )
    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    where = f"{config_path}:{_line(config_path, 'CROSS_NAMED_SECRET')})"
    assert any(where in m and "auseinander" in m and "TOKEN" not in m for m in messages)


def test_check_passes_when_shared_values_match(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "SHARED_SECRET=same-value\nALPHA_ONLY_SECRET=x\n", encoding="utf-8"
    )
    findings = wc.check(config_path, env_file)
    drift_messages = [f.message for f in findings if "auseinander" in f.message]
    assert drift_messages == []


# ---------------------------------------------------------------------------
# check: missing required values
# ---------------------------------------------------------------------------

def test_check_flags_missing_required_value(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text("SHARED_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\n", encoding="utf-8")  # ALPHA_ONLY_SECRET missing

    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    where = f"{config_path}:{_line(config_path, 'ALPHA_ONLY_SECRET')} "
    assert any(where in m and "Pflichtwert fehlt" in m and "ALPHA_ONLY" not in m for m in messages)


def test_check_passes_when_all_required_values_present(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "SHARED_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\nALPHA_ONLY_SECRET=yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy\n", encoding="utf-8"
    )
    findings = wc.check(config_path, env_file)
    required_messages = [f.message for f in findings if "Pflichtwert fehlt" in f.message]
    assert required_messages == []


# ---------------------------------------------------------------------------
# check: SEARCH_TOP_K vs RERANKER_MAX_DOCUMENTS
# ---------------------------------------------------------------------------

def test_check_flags_top_k_exceeding_max_documents_when_rerank_is_api(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "SHARED_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\nALPHA_ONLY_SECRET=yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy\n"
        "RERANK_PROVIDER=api\nSEARCH_TOP_K=100\nRERANKER_MAX_DOCUMENTS=50\n",
        encoding="utf-8",
    )
    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    assert any("SEARCH_TOP_K" in m and "RERANKER_MAX_DOCUMENTS" in m for m in messages)


def test_check_ignores_top_k_when_rerank_provider_is_not_api(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "SHARED_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\nALPHA_ONLY_SECRET=yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy\n"
        "RERANK_PROVIDER=none\nSEARCH_TOP_K=100\nRERANKER_MAX_DOCUMENTS=50\n",
        encoding="utf-8",
    )
    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    assert not any("RERANKER_MAX_DOCUMENTS" in m for m in messages)


def test_check_passes_when_top_k_within_max_documents(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "SHARED_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\nALPHA_ONLY_SECRET=yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy\n"
        "RERANK_PROVIDER=api\nSEARCH_TOP_K=20\nRERANKER_MAX_DOCUMENTS=50\n",
        encoding="utf-8",
    )
    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    assert not any("RERANKER_MAX_DOCUMENTS" in m for m in messages)


# ---------------------------------------------------------------------------
# check: EMBEDDING_DIMENSION vs known model
# ---------------------------------------------------------------------------

def test_check_flags_dimension_mismatch_for_known_model(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "SHARED_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\nALPHA_ONLY_SECRET=yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy\n"
        "EMBEDDING_MODEL=intfloat/multilingual-e5-small\nEMBEDDING_DIMENSION=1536\n",
        encoding="utf-8",
    )
    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    assert any(
        "EMBEDDING_DIMENSION" in m and "multilingual-e5-small" in m for m in messages
    )


def test_check_ignores_dimension_for_unknown_model(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "SHARED_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\nALPHA_ONLY_SECRET=yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy\n"
        "EMBEDDING_MODEL=fake-embed\nEMBEDDING_DIMENSION=42\n",
        encoding="utf-8",
    )
    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    assert not any("EMBEDDING_DIMENSION" in m for m in messages)


def test_check_passes_dimension_matching_known_model(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "SHARED_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\nALPHA_ONLY_SECRET=yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy\n"
        "EMBEDDING_MODEL=intfloat/multilingual-e5-small\nEMBEDDING_DIMENSION=384\n",
        encoding="utf-8",
    )
    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    assert not any("EMBEDDING_DIMENSION" in m for m in messages)


# ---------------------------------------------------------------------------
# check: CORS_ORIGINS vs FRONTEND_PORT
# ---------------------------------------------------------------------------

def _cors_env(tmp_path: Path, body: str) -> Path:
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "SHARED_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\nALPHA_ONLY_SECRET=yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy\n" + body, encoding="utf-8"
    )
    return env_file


def test_check_flags_cors_origins_missing_the_published_frontend_port(
    tmp_path, config_path
):
    env_file = _cors_env(
        tmp_path,
        'FRONTEND_PORT=3002\nCORS_ORIGINS=["http://localhost:3000"]\n',
    )
    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    assert any("CORS_ORIGINS" in m and "FRONTEND_PORT" in m for m in messages)


def test_check_passes_when_cors_origins_names_the_published_port(
    tmp_path, config_path
):
    env_file = _cors_env(
        tmp_path,
        'FRONTEND_PORT=3002\nCORS_ORIGINS=["http://localhost:3002"]\n',
    )
    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    assert not any("CORS_ORIGINS" in m for m in messages)


def test_check_ignores_cors_origins_behind_a_reverse_proxy(tmp_path, config_path):
    # A real hostname means the browser never sees FRONTEND_PORT -- the ports
    # legitimately differ, so the check must stay quiet.
    env_file = _cors_env(
        tmp_path,
        'FRONTEND_PORT=3000\nCORS_ORIGINS=["https://app.example.com"]\n',
    )
    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    assert not any("CORS_ORIGINS" in m for m in messages)


def test_check_flags_cors_origins_that_is_not_json(tmp_path, config_path):
    env_file = _cors_env(
        tmp_path, "FRONTEND_PORT=3000\nCORS_ORIGINS=http://localhost:3000\n"
    )
    findings = wc.check(config_path, env_file)
    messages = [f.message for f in findings]
    assert any("CORS_ORIGINS" in m and "JSON" in m for m in messages)


# ---------------------------------------------------------------------------
# check: the federated-login chain
# ---------------------------------------------------------------------------

COMPLETE_LOGIN_CHAIN = (
    "HANDOFF_CALLBACK_URL=http://localhost:8004/v1/auth/ingest/callback\n"
    "INGEST_LOGIN_URL=http://localhost:3002/login\n"
    "INGEST_API_URL=http://weave-ingest-backend:8000\n"
    "HANDOFF_SECRET=s3cret\n"
    "WEAVE_API_INGEST_LOGIN_ENABLED=true\n"
    "CHAT_APP_BASE_URL=http://localhost:3001\n"
    'OIDC_POST_LOGIN_ALLOWED_URLS=["http://localhost:3001/api/auth/sso/callback"]\n'
)


def _chain_env(tmp_path: Path, body: str) -> Path:
    env_file = tmp_path / "deploy.env"
    env_file.write_text("SHARED_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\nALPHA_ONLY_SECRET=yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy\n" + SIGNING_KEY_LINES + body, encoding="utf-8")
    return env_file


def test_check_passes_on_a_complete_login_chain(tmp_path, config_path):
    findings = wc.check(config_path, _chain_env(tmp_path, COMPLETE_LOGIN_CHAIN))

    assert [f.message for f in findings] == []


def test_check_says_nothing_when_the_login_chain_is_switched_off(tmp_path, config_path):
    findings = wc.check(config_path, _chain_env(tmp_path, ""))

    assert [f.message for f in findings] == []


def test_check_flags_a_missing_handoff_secret(tmp_path, config_path):
    body = COMPLETE_LOGIN_CHAIN.replace("HANDOFF_SECRET=s3cret\n", "")

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert any("WEAVE_HANDOFF_SECRET" in m and "503" in m for m in messages)


def test_check_flags_a_callback_url_without_a_login_url(tmp_path, config_path):
    body = COMPLETE_LOGIN_CHAIN.replace("INGEST_LOGIN_URL=http://localhost:3002/login\n", "")

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert any("INGEST_LOGIN_URL" in m for m in messages)


def test_check_flags_a_hidden_button(tmp_path, config_path):
    body = COMPLETE_LOGIN_CHAIN.replace("WEAVE_API_INGEST_LOGIN_ENABLED=true", "WEAVE_API_INGEST_LOGIN_ENABLED=")

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert any("WEAVE_API_INGEST_LOGIN_ENABLED" in m for m in messages)


def test_check_flags_a_chat_callback_missing_from_the_allowlist(tmp_path, config_path):
    # The nastiest half-configuration: the login WORKS and still leaves the
    # user on the gateway, because an unlisted return_to is ignored on
    # purpose rather than reported.
    body = COMPLETE_LOGIN_CHAIN.replace(
        'OIDC_POST_LOGIN_ALLOWED_URLS=["http://localhost:3001/api/auth/sso/callback"]',
        'OIDC_POST_LOGIN_ALLOWED_URLS=["http://elsewhere.example/cb"]',
    )

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert any("OIDC_POST_LOGIN_ALLOWED_URLS" in m and "sso/callback" in m for m in messages)


# ---------------------------------------------------------------------------
# check: the optional S3 Vectors index (ADR-0010)
# ---------------------------------------------------------------------------

S3VECTORS_BOTH_ON = (
    "KNOWLEDGE_VECTOR_BACKEND=s3vectors\n"
    "RETRIEVAL_VECTOR_BACKEND=s3vectors\n"
    "S3VECTORS_BUCKET=weave-vectors\n"
    "S3VECTORS_REGION=eu-central-1\n"
)


def test_check_says_nothing_about_s3vectors_by_default(tmp_path, config_path):
    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, ""))]

    assert not any("VECTOR" in m for m in messages)


def test_check_passes_when_both_services_use_s3vectors(tmp_path, config_path):
    findings = wc.check(config_path, _chain_env(tmp_path, S3VECTORS_BOTH_ON))

    assert [f.message for f in findings] == []


def test_check_passes_knowledge_first_during_the_switch(tmp_path, config_path):
    body = (
        "KNOWLEDGE_VECTOR_BACKEND=s3vectors\nS3VECTORS_BUCKET=weave-vectors\n"
        "S3VECTORS_REGION=eu-central-1\n"
    )

    findings = wc.check(config_path, _chain_env(tmp_path, body))

    assert [f.message for f in findings] == []


def test_check_flags_retrieval_on_s3vectors_without_knowledge(tmp_path, config_path):
    body = "RETRIEVAL_VECTOR_BACKEND=s3vectors\nS3VECTORS_BUCKET=weave-vectors\n"

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert any(
        "RETRIEVAL_VECTOR_BACKEND" in m and "KNOWLEDGE_VECTOR_BACKEND" in m
        for m in messages
    )


def test_check_flags_s3vectors_without_a_bucket(tmp_path, config_path):
    body = S3VECTORS_BOTH_ON.replace("S3VECTORS_BUCKET=weave-vectors", "S3VECTORS_BUCKET=")

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert sum("S3VECTORS_BUCKET" in m for m in messages) == 2


def test_check_flags_an_unknown_vector_backend(tmp_path, config_path):
    body = "KNOWLEDGE_VECTOR_BACKEND=s3vector\n"

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert any("knowledge" in m and "unbekannt" in m and "s3vector'" not in m for m in messages)


def test_check_flags_half_a_static_s3vectors_key_pair(tmp_path, config_path):
    body = S3VECTORS_BOTH_ON + "S3VECTORS_ACCESS_KEY_ID=AKIAEXAMPLE\n"

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert any("S3VECTORS_SECRET_ACCESS_KEY" in m for m in messages)


def test_check_flags_an_empty_s3vectors_region_in_the_compose_env(tmp_path, config_path):
    # botocore reads neither AWS_REGION nor the instance metadata, and the
    # compose file passes no AWS_DEFAULT_REGION: empty never works there.
    body = S3VECTORS_BOTH_ON.replace("S3VECTORS_REGION=eu-central-1\n", "")

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert sum("S3VECTORS_REGION" in m for m in messages) == 2


def test_check_leaves_the_region_alone_while_s3vectors_is_off(tmp_path, config_path):
    body = "S3VECTORS_REGION=\n"

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert not any("S3VECTORS_REGION" in m for m in messages)


@pytest.mark.parametrize("key", ["KNOWLEDGE_VECTOR_BACKEND", "RETRIEVAL_VECTOR_BACKEND"])
def test_check_accepts_a_blank_vector_backend(tmp_path, config_path, key):
    # Both services normalize '' to 'pgvector' themselves.
    body = f"{key}=\n"

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert not any("VECTOR" in m for m in messages)


@pytest.mark.parametrize(
    "line",
    ["S3VECTORS_OVERFETCH=0", "S3VECTORS_OVERFETCH=25", "S3VECTORS_OVERFETCH=four",
     "S3VECTORS_MAX_TOP_K=0"],
)
def test_check_flags_s3vectors_limits_out_of_range_even_on_pgvector(
    tmp_path, config_path, line
):
    # Retrieval validates both on every backend: the default pgvector
    # deployment would not start either.
    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, line + "\n"))]

    assert any(line.split("=")[0] in m for m in messages)


def test_check_flags_a_max_top_k_below_top_k_times_overfetch(tmp_path, config_path):
    body = (
        S3VECTORS_BOTH_ON
        + "SEARCH_TOP_K=20\nS3VECTORS_OVERFETCH=4\nS3VECTORS_MAX_TOP_K=50\n"
    )

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert any("S3VECTORS_MAX_TOP_K ist kleiner" in m for m in messages)


def test_check_ignores_max_top_k_recall_while_retrieval_is_on_pgvector(tmp_path, config_path):
    body = "SEARCH_TOP_K=20\nS3VECTORS_OVERFETCH=4\nS3VECTORS_MAX_TOP_K=50\n"

    messages = [f.message for f in wc.check(config_path, _chain_env(tmp_path, body))]

    assert not any("S3VECTORS" in m for m in messages)


def test_check_reads_vector_backend_from_per_service_env_files(tmp_path, config_path):
    # A bare per-service .env names the switch the way the service reads it.
    knowledge_env = tmp_path / "knowledge.env"
    knowledge_env.write_text("VECTOR_BACKEND=pgvector\n", encoding="utf-8")
    retrieval_env = tmp_path / "retrieval.env"
    retrieval_env.write_text(
        "VECTOR_BACKEND=s3vectors\nS3VECTORS_BUCKET=weave-vectors\n", encoding="utf-8"
    )

    messages = [
        f.message
        for f in wc.check(
            config_path,
            _chain_env(tmp_path, ""),
            {"knowledge": knowledge_env, "retrieval": retrieval_env},
        )
    ]

    assert any("RETRIEVAL_VECTOR_BACKEND" in m for m in messages)


def _real_yaml_environ() -> dict[str, str]:
    """Placeholder secrets for the real weave.yaml -- except the two signing
    keys, which `render` accepts only as two separate generated keys."""
    items = wc.load_items(REPO_ROOT / "weave.yaml")
    environ = {
        item.env_var: secrets.token_hex(32)
        for item in items
        if item.secret and item.required
    }
    environ.update({var: secrets.token_urlsafe(48) for var in wc.SIGNING_KEY_VARS})
    return environ


def test_real_weave_yaml_s3vectors_is_off_and_shared_by_default():
    items = {i.key: i for i in wc.load_items(REPO_ROOT / "weave.yaml")}

    assert items["KNOWLEDGE_VECTOR_BACKEND"].literal == "pgvector"
    assert items["RETRIEVAL_VECTOR_BACKEND"].literal == "pgvector"
    for key in (
        "S3VECTORS_BUCKET",
        "S3VECTORS_INDEX",
        "S3VECTORS_REGION",
        "S3VECTORS_ENDPOINT_URL",
        "S3VECTORS_ACCESS_KEY_ID",
        "S3VECTORS_SECRET_ACCESS_KEY",
    ):
        assert set(items[key].targets) == {("knowledge", key), ("retrieval", key)}
        assert items[key].required is False
    assert items["S3VECTORS_SECRET_ACCESS_KEY"].secret is True


def test_real_weave_yaml_renders_s3vectors_switch_and_checks_clean(tmp_path):
    out = tmp_path / "deploy.env"
    environ = _real_yaml_environ()
    environ.update(
        KNOWLEDGE_VECTOR_BACKEND="s3vectors",
        RETRIEVAL_VECTOR_BACKEND="s3vectors",
        S3VECTORS_BUCKET="weave-vectors",
        S3VECTORS_REGION="eu-central-1",
    )
    assert wc.render(REPO_ROOT / "weave.yaml", out, environ=environ) == 0

    rendered = wc.parse_env_file(out)
    assert rendered["S3VECTORS_BUCKET"] == "weave-vectors"
    assert rendered["S3VECTORS_SECRET_ACCESS_KEY"] == ""
    assert wc.check(REPO_ROOT / "weave.yaml", out) == []


# ---------------------------------------------------------------------------
# check: the .env drifting away from weave.yaml
# ---------------------------------------------------------------------------

def _rendered_env(tmp_path: Path, config_path: Path) -> Path:
    out = tmp_path / "rendered.env"
    assert wc.render(config_path, out, environ=REQUIRED_SECRET_ENV) == 0
    return out


def test_check_passes_on_a_freshly_rendered_env(tmp_path, config_path):
    findings = wc.check(config_path, _rendered_env(tmp_path, config_path))

    assert [f.message for f in findings] == []


def test_check_flags_a_value_added_to_the_env_by_hand(tmp_path, config_path):
    env_file = _rendered_env(tmp_path, config_path)
    env_file.write_text(env_file.read_text() + "SOMETHING_NEW=1\n", encoding="utf-8")
    lineno = len(env_file.read_text().splitlines())

    messages = [f.message for f in wc.check(config_path, env_file)]

    # By line, not by name: an undeclared name is file content.
    assert any("Von Hand" in m and f"Zeile {lineno}." in m and "SOMETHING_NEW" not in m for m in messages)


def test_check_flags_an_env_older_than_weave_yaml(tmp_path, config_path):
    env_file = _rendered_env(tmp_path, config_path)
    # weave.yaml grew a setting after this .env was rendered
    config_path.write_text(
        config_path.read_text() + """
  delta:
    settings:
      DELTA_LATER:
        secret: false
        value: 1
        type: int
        required: false
""",
        encoding="utf-8",
    )

    messages = [f.message for f in wc.check(config_path, env_file)]

    lineno = _line(config_path, "DELTA_LATER")
    assert any("aelter als" in m and f"Zeile {lineno}." in m and "DELTA_LATER" not in m for m in messages)


# ---------------------------------------------------------------------------
# check: never leaks a secret's actual value
# ---------------------------------------------------------------------------

def test_check_never_prints_a_secret_value(tmp_path, config_path):
    env_file = tmp_path / "deploy.env"
    env_file.write_text("SHARED_SECRET=super-secret-value-one\n", encoding="utf-8")
    other_file = tmp_path / "beta.env"
    other_file.write_text("SHARED_SECRET=super-secret-value-two\n", encoding="utf-8")

    findings = wc.check(config_path, env_file, {"beta": other_file})
    all_text = "\n".join(f.message for f in findings)

    assert "super-secret-value-one" not in all_text
    assert "super-secret-value-two" not in all_text
    # Fingerprints, not raw values, are what should show up instead.
    assert "fp:" in all_text


def test_check_never_prints_secret_value_via_cli(tmp_path, config_path, capsys):
    env_file = tmp_path / "deploy.env"
    # A public field may hold a key by mistake -- its drift is
    # shown by fingerprint as well.
    env_file.write_text(
        "SHARED_SECRET=terminal-leak-test-value\nEMBEDDING_MODEL=key-pasted-into-public-field\n",
        encoding="utf-8",
    )
    other_file = tmp_path / "beta.env"
    other_file.write_text("SHARED_SECRET=another-secret-value\nEMBEDDING_MODEL=fake-embed\n", encoding="utf-8")

    rc = wc.main([
        "--config", str(config_path),
        "check",
        "--env-file", str(env_file),
        "--service-env", f"beta={other_file}",
    ])
    out, err = capsys.readouterr()
    assert rc == 1
    # The drift is named by weave.yaml line, not by name ...
    assert f"{config_path}:{_line(config_path, 'SHARED_MODEL')})" in out
    assert "SHARED_MODEL" not in out + err
    # ... and with --service-env the signing keys are not checked.
    assert "Signaturschluessel nicht geprueft" in out + err
    for value in ("terminal-leak-test-value", "another-secret-value", "key-pasted-into-public-field"):
        assert value not in out + err


# ---------------------------------------------------------------------------
# sanity checks against the REAL repo weave.yaml
# ---------------------------------------------------------------------------

def test_real_weave_yaml_parses():
    items = wc.load_items(REPO_ROOT / "weave.yaml")
    assert len(items) > 80


def test_real_weave_yaml_required_secrets_match_betrieb_md_section_4():
    items = wc.load_items(REPO_ROOT / "weave.yaml")
    required_env_vars = {
        item.env_var for item in items if item.secret and item.required
    }
    # docs/betrieb.md section 4 lists the Pflichtwert rows; those sharing one
    # secret across services (CHAT_CONFIG_SERVICE_TOKEN on ingest AND
    # runtime) collapse to one env
    # var to export here. CORS_ORIGINS is not a secret and is checked
    # separately below; the WEAVE_INGEST_BASE_URL row is out of this file's
    # scope, see weave.yaml's own header comment. The database passwords
    # (POSTGRES_PASSWORD and the per-service role passwords) come on top: betrieb.md does
    # not list them under "Pflichtwerte", but the stack cannot come up
    # without them.
    #
    # A new entry here means a new row in betrieb.md section 4 (and the
    # handbook) -- that is what this test is for. The two signing keys
    # (WEAVE_DELEGATION_SECRET, WEAVE_N8N_WEBHOOK_SECRET) are Pflichtwerte
    # too, but fixed and outside weave.yaml: `render` requires them on
    # its own, see test_key_separation_config.py.
    assert required_env_vars == {
        "WEAVE_INGEST_SECRET_KEY",
        "WEAVE_REDIS_PASSWORD",
        "WEAVE_POSTGRES_PASSWORD",
        "WEAVE_KNOWLEDGE_INGEST_API_TOKEN",
        "WEAVE_KNOWLEDGE_WEBHOOK_SECRET",
        "RETRIEVAL_API_TOKEN",
        "RUNTIME_API_TOKEN",
        # One token per caller x target service.
        "WEAVE_API_INGEST_TOKEN",
        "WEAVE_RETRIEVAL_INGEST_TOKEN",
        "WEAVE_KNOWLEDGE_ADMIN_TOKEN",
        "WEAVE_INGEST_RUNTIME_TOKEN",
        "WEAVE_RUNTIME_RETRIEVAL_TOKEN",
        "WEAVE_TOOLS_RETRIEVAL_TOKEN",
        "INTROSPECTION_SERVICE_TOKEN",
        "TOOLS_API_TOKEN",
        "WEAVE_RETRIEVAL_DB_PASSWORD",
        # One database role per service, none of them the
        # superuser -- infrastructure secrets like WEAVE_POSTGRES_PASSWORD.
        "WEAVE_INGEST_DB_PASSWORD",
        "WEAVE_KNOWLEDGE_DB_PASSWORD",
        "WEAVE_API_DB_PASSWORD",
        # ADR-0007: Ingest holds the chat-provider configuration, Runtime
        # reads it per turn through this shared bearer.
        "CHAT_CONFIG_SERVICE_TOKEN",
        # Tools resolves technical-identity tokens through
        # Ingest's introspection route, gated by this shared bearer.
        "TOOLS_INTROSPECTION_TOKEN",
        # weave-api refuses to start without its own >= 32-character key.
        "WEAVE_API_SECRET_KEY",
    }


def test_real_weave_yaml_cors_origins_is_required_non_secret():
    items = wc.load_items(REPO_ROOT / "weave.yaml")
    cors = next(i for i in items if i.key == "CORS_ORIGINS")
    assert cors.required is True
    assert cors.secret is False


def test_real_weave_yaml_renders_and_then_checks_clean(tmp_path):
    out = tmp_path / "deploy.env"
    environ = _real_yaml_environ()
    rc = wc.render(REPO_ROOT / "weave.yaml", out, environ=environ)
    assert rc == 0

    findings = wc.check(REPO_ROOT / "weave.yaml", out)
    assert findings == []


# ---------------------------------------------------------------------------
# helm-values
# ---------------------------------------------------------------------------

def _helm_doc(tmp_path: Path, config_path: Path) -> dict:
    """Run helm-values against a config and parse the file back as YAML."""
    out = tmp_path / "values.generated.yaml"
    rc = wc.helm_values(config_path, out)
    assert rc == 0
    return yaml.safe_load(out.read_text(encoding="utf-8"))


def test_helm_values_groups_non_secrets_by_service(tmp_path, config_path):
    doc = _helm_doc(tmp_path, config_path)
    assert doc["config"]["alpha"]["ALPHA_PORT"] == "9001"
    assert doc["config"]["alpha"]["EMBEDDING_MODEL"] == "fake-embed"
    assert doc["config"]["beta"]["EMBEDDING_MODEL"] == "fake-embed"


def test_helm_values_lists_only_secret_names(tmp_path, config_path):
    doc = _helm_doc(tmp_path, config_path)
    assert doc["secrets"]["alpha"] == ["ALPHA_ONLY_SECRET", "ALPHA_TOKEN", "SHARED_SECRET"]
    assert doc["secrets"]["beta"] == ["SHARED_SECRET"]
    assert doc["secrets"]["gamma"] == ["GAMMA_TOKEN"]


def test_helm_values_never_writes_a_secret_value_or_placeholder(
    tmp_path, config_path, monkeypatch
):
    # Every required secret exported, exactly as a `render` would need them --
    # helm-values must ignore them all the same.
    environ = dict(REQUIRED_SECRET_ENV, TEST_CROSS_NAMED_SECRET="cross-value")
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    out = tmp_path / "values.generated.yaml"
    assert wc.helm_values(config_path, out) == 0
    text = out.read_text(encoding="utf-8")
    for name, value in environ.items():
        assert value not in text, f"{name} leaked into {out.name}"

    doc = yaml.safe_load(text)
    # A secret appears as a bare name in a list, never as a key with a value
    # -- not even an empty string or a "changeme" placeholder.
    for names in doc["secrets"].values():
        assert isinstance(names, list)
        for entry in names:
            assert isinstance(entry, str)
    # ... and nowhere in the config half either.
    for settings in doc["config"].values():
        assert "SHARED_SECRET" not in settings
        assert "ALPHA_ONLY_SECRET" not in settings


def test_helm_values_ignores_environment_overrides(tmp_path, config_path, monkeypatch):
    # `render` honours an exported ALPHA_PORT; a generated chart values file
    # must describe the platform, not the machine that generated it.
    monkeypatch.setenv("ALPHA_PORT", "9999")
    doc = _helm_doc(tmp_path, config_path)
    assert doc["config"]["alpha"]["ALPHA_PORT"] == "9001"


def test_helm_values_serializes_like_the_env_render(tmp_path, config_path):
    env_out = tmp_path / "out.env"
    assert wc.render(config_path, env_out, environ=dict(REQUIRED_SECRET_ENV)) == 0
    rendered = wc.parse_env_file(env_out)

    doc = _helm_doc(tmp_path, config_path)
    # json_list stays compact JSON, ints stay unpadded digits -- byte-for-byte
    # what the .env carries, so a container sees the same string either way.
    assert doc["config"]["beta"]["BETA_LIST"] == rendered["BETA_LIST"] == '["a","b"]'
    assert doc["config"]["alpha"]["EMBEDDING_DIMENSION"] == rendered["EMBEDDING_DIMENSION"]


def test_helm_values_lists_shared_non_secrets_for_the_chart_check(tmp_path, config_path):
    # The chart's weave.requireSharedConfig compares these per-service keys;
    # a shared secret never appears (its value is not in the chart values).
    doc = _helm_doc(tmp_path, config_path)
    # Keyed by the weave.yaml entry, listing every <service>.<VAR> it feeds.
    assert doc["sharedConfig"]["SHARED_MODEL"] == ["alpha.EMBEDDING_MODEL", "beta.EMBEDDING_MODEL"]
    assert doc["sharedConfig"]["SHARED_DIMENSION"] == ["alpha.EMBEDDING_DIMENSION", "beta.EMBEDDING_DIMENSION"]
    targets = [target for entry in doc["sharedConfig"].values() for target in entry]
    assert not any(target.endswith(".SHARED_SECRET") for target in targets)
    assert all(len(entry) > 1 for entry in doc["sharedConfig"].values())


def test_real_weave_yaml_shares_the_public_api_url_between_api_and_chat(tmp_path):
    # 0.7.37: set only for chat, the two derived different session cookie names.
    doc = _helm_doc(tmp_path, REPO_ROOT / "weave.yaml")
    assert doc["sharedConfig"]["WEAVE_API_PUBLIC_BASE_URL"] == [
        "api.WEAVE_API_PUBLIC_BASE_URL", "chat.WEAVE_API_PUBLIC_BASE_URL",
    ]


def test_helm_values_gives_a_secret_only_service_an_empty_config_block(tmp_path, config_path):
    # gamma has no settings of its own, only a shared secret target. The block
    # still exists so a template can index config.<service> without a nil check.
    doc = _helm_doc(tmp_path, config_path)
    assert doc["config"]["gamma"] == {}


def test_helm_values_header_names_the_regenerating_command(tmp_path, config_path):
    out = tmp_path / "values.generated.yaml"
    assert wc.helm_values(config_path, out) == 0
    text = out.read_text(encoding="utf-8")
    assert text.startswith(wc.HELM_VALUES_HEADER)
    assert "weave_config.py helm-values" in text
    assert "DO NOT EDIT BY HAND" in text


def test_helm_values_cli_writes_the_requested_file(tmp_path, config_path):
    out = tmp_path / "nested" / "values.generated.yaml"
    rc = wc.main(["--config", str(config_path), "helm-values", "--out", str(out)])
    assert rc == 0
    assert out.exists()


def test_real_weave_yaml_helm_values_covers_every_service(tmp_path):
    doc = _helm_doc(tmp_path, REPO_ROOT / "weave.yaml")
    items = wc.load_items(REPO_ROOT / "weave.yaml")
    services = {service for item in items for service, _var in item.targets}
    assert set(doc["config"]) == services
    assert set(doc["secrets"]) == services


def test_real_weave_yaml_helm_values_matches_the_env_render(tmp_path):
    """The chart and the compose stack must see identical non-secret values --
    that is the whole point of both reading weave.yaml."""
    env_out = tmp_path / "deploy.env"
    environ = _real_yaml_environ()
    assert wc.render(REPO_ROOT / "weave.yaml", env_out, environ=environ) == 0
    rendered = wc.parse_env_file(env_out)

    doc = _helm_doc(tmp_path, REPO_ROOT / "weave.yaml")
    for service, settings in doc["config"].items():
        for var, value in settings.items():
            assert value == rendered[var], f"{service}.{var} drifted from the .env"


def test_real_weave_yaml_helm_values_leaks_no_required_secret(tmp_path):
    out = tmp_path / "values.generated.yaml"
    assert wc.helm_values(REPO_ROOT / "weave.yaml", out) == 0
    text = out.read_text(encoding="utf-8")
    items = wc.load_items(REPO_ROOT / "weave.yaml")
    secret_vars = {var for item in items if item.secret for _s, var in item.targets}
    doc = yaml.safe_load(text)
    for settings in doc["config"].values():
        assert not (set(settings) & secret_vars)


# ---------------------------------------------------------------------------
# Signing key separation: distribution in the real configuration
# (validation of the effective configuration: test_key_separation_config.py)
# ---------------------------------------------------------------------------

def test_real_weave_yaml_and_generated_helm_lists_name_no_signing_key(tmp_path):
    # The keys are fixed, not generic configuration -- weave.yaml names
    # neither of them, and so the generated chart name lists cannot hand
    # one to a further service.
    text = (REPO_ROOT / "weave.yaml").read_text(encoding="utf-8")
    items = wc.load_items(REPO_ROOT / "weave.yaml")
    named = {item.key for item in items} | {item.env_var for item in items if item.env_var}
    named |= {var for item in items for _s, var in item.targets}
    assert not named & set(wc.SIGNING_KEY_VARS)
    assert not any(line.lstrip().startswith(tuple(f"{v}:" for v in wc.SIGNING_KEY_VARS)) for line in text.splitlines())

    for doc in (
        _helm_doc(tmp_path, REPO_ROOT / "weave.yaml"),
        yaml.safe_load((REPO_ROOT / "deploy/charts/weave/values.generated.yaml").read_text(encoding="utf-8")),
    ):
        for names in doc["secrets"].values():
            assert not set(names) & set(wc.SIGNING_KEY_VARS)
        for settings in doc["config"].values():
            assert not set(settings) & set(wc.SIGNING_KEY_VARS)


def test_compose_passes_the_webhook_key_only_to_runtime():
    compose = yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.weave.yml").read_text(encoding="utf-8"))
    holders = {
        name for name, svc in compose["services"].items()
        if "WEAVE_N8N_WEBHOOK_SECRET" in (svc.get("environment") or {})
    }
    assert holders == {"weave-runtime"}
    tools_env = compose["services"]["weave-tools-backend"]["environment"]
    mcp_env = compose["services"]["weave-tools-mcp"]["environment"]
    assert "WEAVE_DELEGATION_SECRET" in tools_env and "WEAVE_DELEGATION_SECRET" in mcp_env


@pytest.mark.parametrize("compose_service, service, var, default", [
    ("weave-runtime", "runtime", "RETRIEVAL_QUERY_REWRITE_DEFAULT", "true"),
    ("weave-runtime", "runtime", "CHAT_SUGGESTIONS_TIMEOUT_SECONDS", "12"),
    ("weave-api", "api", "CHAT_MAX_CONCURRENT", "64"),
    ("weave-runtime", "runtime", "RUNTIME_CHAT_MAX_CONCURRENT", "256"),
    ("weave-retrieval", "retrieval", "SEARCH_MAX_CONCURRENT", "40"),
])
def test_setting_reaches_compose_and_the_chart(tmp_path, compose_service, service, var, default):
    compose = yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.weave.yml").read_text(encoding="utf-8"))
    environment = compose["services"][compose_service]["environment"]
    assert environment.get(var) == f"${{{var}:-{default}}}"
    assert _helm_doc(tmp_path, REPO_ROOT / "weave.yaml")["config"][service].get(var) == default


def test_compose_hands_each_service_token_only_to_its_caller_and_target():
    """Each deploy/.env key of the service-token matrix reaches
    exactly the caller and the target of its pair, always required (`:?`).
    The ingest worker gets none of them."""
    compose = yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.weave.yml").read_text(encoding="utf-8"))
    expected = {
        "CHAT_CONFIG_SERVICE_TOKEN": {"weave-ingest-backend", "weave-runtime"},
        "KNOWLEDGE_INGEST_API_TOKEN": {"weave-ingest-backend"},
        "WEAVE_KNOWLEDGE_INGEST_API_TOKEN": {"weave-knowledge", "weave-knowledge-worker", "weave-knowledge-worker-background"},
        "API_INGEST_TOKEN": {"weave-ingest-backend"},
        "INGEST_SERVICE_TOKEN": {"weave-api"},
        "RETRIEVAL_INGEST_TOKEN": {"weave-ingest-backend"},
        "INGEST_API_TOKEN": {"weave-retrieval"},
        "KNOWLEDGE_ADMIN_TOKEN": {"weave-ingest-backend", "weave-knowledge"},
        "RUNTIME_API_TOKEN": {"weave-runtime", "weave-api"},
        "INGEST_RUNTIME_TOKEN": {"weave-ingest-backend", "weave-runtime"},
        "RETRIEVAL_API_TOKEN": {"weave-retrieval", "weave-api"},
        "RUNTIME_RETRIEVAL_TOKEN": {"weave-retrieval"},
        "WEAVE_RUNTIME_RETRIEVAL_TOKEN": {"weave-runtime"},
        "TOOLS_RETRIEVAL_TOKEN": {"weave-retrieval"},
        "WEAVE_TOOLS_RETRIEVAL_TOKEN": {"weave-tools-backend", "weave-tools-mcp"},
    }
    holders: dict[str, set[str]] = {key: set() for key in expected}
    for name, service in compose["services"].items():
        for value in (service.get("environment") or {}).values():
            for key in expected:
                if f"${{{key}:" in str(value) or f"${{{key}}}" in str(value):
                    assert f"${{{key}:?" in str(value), (name, key)
                    holders[key].add(name)
    assert holders == expected


# ---------------------------------------------------------------------------
# Render validates overrides, refuses values compose would rewrite,
# names every override; check flags weak or placeholder secrets
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("var", "value"), [("BETA_LIST", "[http://x]"), ("BETA_LIST", "{}"), ("ALPHA_PORT", "invalid")])
def test_render_validates_typed_overrides(tmp_path, config_path, var, value):
    out = tmp_path / "deploy.env"
    assert wc.render(config_path, out, environ={**REQUIRED_SECRET_ENV, var: value}) == 2
    assert not out.exists()


def test_render_names_the_overridden_settings_by_line(tmp_path, config_path, capsys):
    out = tmp_path / "deploy.env"
    assert wc.render(config_path, out, environ={**REQUIRED_SECRET_ENV, "ALPHA_PORT": "9100"}) == 0
    stdout = capsys.readouterr().out
    assert "Override" in stdout and f"{config_path}:" in stdout and "9100" not in stdout


@pytest.mark.parametrize("value", ["pre$fix" + "a" * 32, "a" * 32 + " #comment", '"' + "a" * 32])
def test_render_refuses_a_secret_compose_would_rewrite(tmp_path, config_path, capsys, value):
    out = tmp_path / "deploy.env"
    assert wc.render(config_path, out, environ={**REQUIRED_SECRET_ENV, "TEST_SHARED_SECRET": value}) == 1
    assert not out.exists()
    assert value not in capsys.readouterr().err


@pytest.mark.parametrize("value, reason", [
    ("short", "kuerzer als"),
    ("generate-me-with-openssl-rand-hex-32-xxxxxxxx", "Platzhalter"),
])
def test_check_flags_a_weak_or_placeholder_secret_without_printing_it(tmp_path, config_path, value, reason):
    env_file = _chain_env(tmp_path, "")
    env_file.write_text(env_file.read_text().replace("SHARED_SECRET=" + "x" * 32, f"SHARED_SECRET={value}"))
    messages = [f.message for f in wc.check(config_path, env_file)]
    assert any(reason in m for m in messages)
    assert all(value not in m for m in messages)


def test_check_takes_otlp_headers_as_issued_by_the_collector_not_generated(tmp_path):
    config_path = tmp_path / "weave.yaml"
    config_path.write_text(MINIMAL_YAML.replace("services:\n", """  OTEL_EXPORTER_OTLP_HEADERS:
    secret: true
    env_var: TEST_OTLP_HEADERS
    required: false
    targets:
      - {service: alpha, var: OTEL_EXPORTER_OTLP_HEADERS}
      - {service: beta, var: OTEL_EXPORTER_OTLP_HEADERS}

services:\n""", 1), encoding="utf-8")
    env_file = _chain_env(tmp_path, "OTEL_EXPORTER_OTLP_HEADERS=authorization=Basic%20abc\n")
    assert [f.message for f in wc.check(config_path, env_file)] == []
    env_file.write_text(env_file.read_text().replace("Basic%20abc", "changeme"))
    assert any("Platzhalter" in f.message for f in wc.check(config_path, env_file))


def test_render_refuses_one_value_for_two_secrets_without_printing_it(tmp_path, config_path, capsys):
    """No secret value serves two trust purposes -- render names the
    two weave.yaml positions and a fingerprint, never the value or a name."""
    out = tmp_path / "deploy.env"
    value = REQUIRED_SECRET_ENV["TEST_SHARED_SECRET"]
    environ = {**REQUIRED_SECRET_ENV, "TEST_ALPHA_ONLY_SECRET": value}
    assert wc.render(config_path, out, environ=environ) == 1
    assert not out.exists()
    err = capsys.readouterr().err
    assert f"{config_path}:{_line(config_path, 'SHARED_SECRET')}" in err
    assert f"{config_path}:{_line(config_path, 'ALPHA_ONLY_SECRET')}" in err
    assert "fp:" in err and value not in err and "ALPHA_ONLY_SECRET" not in err


def test_check_flags_one_value_for_two_secrets_without_printing_it(tmp_path, config_path):
    value = "x" * 32
    env_file = _chain_env(tmp_path, "")
    env_file.write_text(env_file.read_text().replace("ALPHA_ONLY_SECRET=" + "y" * 32, f"ALPHA_ONLY_SECRET={value}"))
    messages = [f.message for f in wc.check(config_path, env_file)]
    reuse = [m for m in messages if "je Vertrauenszweck ein eigener" in m]
    assert len(reuse) == 1
    assert f"{config_path}:{_line(config_path, 'SHARED_SECRET')}" in reuse[0]
    assert f"{config_path}:{_line(config_path, 'ALPHA_ONLY_SECRET')}" in reuse[0]
    assert all(value not in m and "ALPHA_ONLY_SECRET" not in m for m in messages)


def test_third_party_secrets_may_share_a_value_among_themselves():
    items = [
        wc.Item(key=key, secret=True, required=False, value_type="string", targets=[("x", key)], line=line)
        for line, key in enumerate(("EMBEDDING_API_KEY", "RERANK_API_KEY", "RUNTIME_API_TOKEN"), start=1)
    ]
    assert wc.reused_secret_values([(items[0], "provider-key"), (items[1], "provider-key")]) == []
    reused = wc.reused_secret_values([(items[0], "provider-key"), (items[2], "provider-key")])
    assert [lines for lines, _fp in reused] == [[1, 3]]


@pytest.mark.parametrize(("value", "kind"), [("truthy", "bool"), ("nan", "float")])
def test_invalid_scalar_diagnostic_omits_the_value(value, kind):
    with pytest.raises(ValueError) as error:
        wc.serialize(value, kind)
    assert value not in str(error.value)


def test_check_rejects_insecure_tools_oauth_urls(tmp_path, config_path):
    env_file = _chain_env(tmp_path, "MCP_OAUTH_ISSUER=http://id.example\nMCP_OAUTH_RESOURCE_URL=https://tools.example/wrong\n")
    messages = [f.message for f in wc.check(config_path, env_file)]
    assert all(any(f"tools.{var}" in m for m in messages) for var in ("MCP_OAUTH_ISSUER", "MCP_OAUTH_RESOURCE_URL"))
