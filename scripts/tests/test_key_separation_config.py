"""The two
keys are fixed -- fixed names, one fixed source, fixed recipients -- and
every invalid key configuration is refused, by the configuration tool and by
the Helm chart, without printing a value or a freely entered name.

Structure (one section per rule of the key architecture):

  R-Name   reserved names and fixed sources (weave.yaml, chart positions)
  R-Wert   valid, separate values (value table, render, check, chart)
  R-Form   the one key file form every reader reads alike
  R-Excl   no key value under another name (no unintended distribution)
  R-Dist   fixed recipients in the rendered manifests and in Compose
  R-Diag   safe diagnostics (output harness over the diagnostic positions)
  R-Stop   hard cutover without rendering old values

Every value below is synthetic. No test reads a real deployment secret.
"""

from __future__ import annotations

import base64
import re
import secrets
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import weave_config as wc

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CHART = REPO_ROOT / "deploy" / "charts" / "weave"
REAL_CONFIG = REPO_ROOT / "weave.yaml"
DELEG = wc.DELEGATION_SECRET_VAR
HOOK = wc.WEBHOOK_SECRET_VAR

# A weave.yaml without any signing key entry -- the only kind there is now.
# One secret and one public entry, so render and check have something else
# to write next to the two fixed key lines.
PLAIN_YAML = """
services:
  tools:
    settings:
      TOOLS_BASE_URL:
        secret: true
        env_var: TOOLS_BASE_URL
      PUBLIC_URL:
        secret: false
        value: http://tools:8000
"""


def _key() -> str:
    return secrets.token_urlsafe(48)


def _keys() -> dict[str, str]:
    return {DELEG: _key(), HOOK: _key()}


@pytest.fixture()
def config(tmp_path: Path) -> Path:
    path = tmp_path / "weave.yaml"
    path.write_text(PLAIN_YAML, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def no_key_exports(monkeypatch):
    # The CLI compares the process environment; a developer's own exports
    # must not change any result here.
    for name in (DELEG, HOOK, "RETRIEVAL_API_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def _env(tmp_path: Path, text: str, name: str = ".env") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _lines(keys: dict[str, str]) -> str:
    return "".join(f"{var}={value}\n" for var, value in keys.items())


def _cli(config: Path, *args: str) -> int:
    return wc.main(["--config", str(config), "check", *args])


def _real_environ() -> dict[str, str]:
    items = wc.load_items(REAL_CONFIG)
    environ = {item.env_var: secrets.token_hex(32) for item in items if item.secret and item.required}
    environ.update(_keys())
    return environ


# ===========================================================================
# R-Name: reserved names, fixed sources -- no dynamic redirection
# ===========================================================================

def _entry(name: str) -> str:
    return f"        {name}:\n          secret: true\n          env_var: SOME_INPUT\n"


@pytest.mark.parametrize("text", [
    # Every place where weave.yaml could name, feed or receive a key.
    pytest.param(f"shared:\n  {DELEG}:\n    secret: true\n    env_var: X_IN\n"
                 "    targets:\n      - {service: tools, var: X_OUT}\n", id="shared-entry-name"),
    pytest.param(f"services:\n  runtime:\n    settings:\n      {HOOK}:\n        secret: true\n"
                 "        env_var: X_IN\n", id="service-setting-name"),
    pytest.param("shared:\n  X:\n    secret: true\n    env_var: X_IN\n"
                 f"    targets:\n      - {{service: api, var: {DELEG}}}\n", id="target-var"),
    # An entry reading a key's input variable
    # would write the key under its own name.
    pytest.param("services:\n  api:\n    settings:\n      N8N_SIGNING_KEY:\n        secret: true\n"
                 f"        env_var: {DELEG}\n        required: true\n", id="env-var-source"),
    # Case variants never get past the name grammar.
    pytest.param("services:\n  tools:\n    settings:\n      weave_n8n_webhook_secret:\n"
                 "        secret: false\n        value: x\n", id="lowercase-variant"),
    pytest.param("services:\n  tools:\n    settings:\n      WEAVE_N8N_WEBHOO\u212a_SECRET:\n"
                 "        secret: false\n        value: x\n", id="kelvin-sign-variant"),
])
def test_weave_yaml_cannot_name_feed_or_redirect_a_key(tmp_path, text, capsys):
    path = _env(tmp_path, text, "weave.yaml")
    with pytest.raises(wc.ConfigError):
        wc.load_items(path)
    out = tmp_path / "out.env"
    values = tmp_path / "values.generated.yaml"
    assert wc.render(path, out, environ={**_keys(), "X_IN": _key(), "SOME_INPUT": _key()}) == 2
    assert wc.helm_values(path, values) == 2
    assert _cli(path, "--env-file", str(_env(tmp_path, _lines(_keys())))) == 2
    assert not out.exists() and not values.exists()


def test_render_takes_each_key_from_its_fixed_variable_only(tmp_path, config):
    # Fixed source: environ[NAME], nothing else -- not a weave.yaml entry,
    # not another variable, never generated.
    keys = _keys()
    out = tmp_path / "out.env"
    assert wc.render(config, out, environ={**keys, "TOOLS_BASE_URL": "http://x"}) == 0
    assert wc.read_key_lines(out) == (keys, [])
    for missing in (DELEG, HOOK):
        partial = {k: v for k, v in keys.items() if k != missing}
        target = tmp_path / f"missing-{missing}.env"
        assert wc.render(config, target, environ={**partial, "TOOLS_BASE_URL": "http://x"}) == 1
        assert not target.exists()


def test_render_publishes_exactly_the_given_keys_run_after_run(tmp_path, config):
    # No rotation, derivation, history or side file: render writes the
    # environment's values byte for byte and replaces older ones entirely.
    out = tmp_path / "out.env"
    old = _keys()
    assert wc.render(config, out, environ={**old, "TOOLS_BASE_URL": "u"}) == 0
    first = out.read_bytes()
    assert wc.render(config, out, environ={**old, "TOOLS_BASE_URL": "u"}) == 0
    assert out.read_bytes() == first
    new = _keys()
    assert wc.render(config, out, environ={**new, "TOOLS_BASE_URL": "u"}) == 0
    assert all(value not in out.read_text() for value in old.values())
    assert wc.read_key_lines(out)[0] == new
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.env", "weave.yaml"]
    assert out.stat().st_mode & 0o777 == 0o600


# ===========================================================================
# R-Wert: valid, separate values
# ===========================================================================

BAD_VALUES = [
    pytest.param("", id="empty"),
    pytest.param("   ", id="whitespace"),
    pytest.param("x" * 31, id="too-short"),
    pytest.param("ci-placeholder", id="ci-placeholder"),
    pytest.param("changeme-" + "a" * 40, id="changeme"),
    pytest.param("placeholder-" + "a" * 40, id="placeholder"),
    pytest.param("a" * 40 + " #comment", id="inline-comment"),
    pytest.param("'" + "a" * 40 + "'", id="quoted"),
    pytest.param("a" * 40 + "$HOME", id="interpolation"),
    pytest.param("a" * 40 + "\\n", id="backslash"),
    pytest.param("a" * 40 + "\n", id="newline"),
]


@pytest.mark.parametrize("bad", BAD_VALUES)
def test_value_rule_refuses_anything_but_a_generated_key(bad):
    problem = wc.key_value_problem(DELEG, bad)
    assert problem and (not bad.strip() or bad not in problem)
    assert wc.key_value_problem(DELEG, _key()) is None


@pytest.mark.parametrize("derive", [
    pytest.param(lambda k: k, id="equal"),
    pytest.param(lambda k: k + "x", id="suffix"),
    pytest.param(lambda k: "x" + k + "y", id="contains"),
    pytest.param(lambda k: k[1:], id="contained"),
])
def test_pair_rule_refuses_equal_or_nested_keys(derive):
    # Whoever holds a webhook key that contains the
    # delegation key holds the delegation key.
    delegation = _key()
    problems = wc.key_pair_problems({DELEG: delegation, HOOK: derive(delegation)})
    assert any("identisch" in p for p in problems) and all(delegation not in p for p in problems)


@pytest.mark.parametrize("var", [DELEG, HOOK])
@pytest.mark.parametrize("bad", ["x" * 31, "a" * 40 + " #c", "SAME"])
def test_render_refuses_an_invalid_pair_and_writes_nothing(tmp_path, config, var, bad, capsys):
    keys = _keys()
    keys[var] = keys[DELEG if var == HOOK else HOOK] if bad == "SAME" else bad
    out = tmp_path / "out.env"
    assert wc.render(config, out, environ={**keys, "TOOLS_BASE_URL": "u"}) == 1
    assert not out.exists()
    err = capsys.readouterr().err
    assert "Signaturschluessel" in err and all(value not in err for value in keys.values())


@pytest.mark.parametrize("bad", ["x" * 31, "changeme-" + "a" * 40, "", "SAME"])
def test_key_file_check_refuses_an_invalid_pair(tmp_path, bad):
    keys = _keys()
    keys[DELEG] = keys[HOOK] if bad == "SAME" else bad
    findings = wc.key_file_findings(_env(tmp_path, _lines(keys)))
    assert findings and all(value not in "".join(findings) for value in keys.values() if value)


def test_key_file_check_passes_a_valid_file_and_requires_both_keys(tmp_path, config):
    keys = _keys()
    env = _env(tmp_path, f"TOOLS_BASE_URL={'u' * 32}\n{_lines(keys)}")
    assert wc.key_file_findings(env) == []
    assert [f.message for f in wc.check(config, env)] == []
    for missing in (DELEG, HOOK):
        partial = _env(tmp_path, f"{missing.lower()}_X=1\n" + _lines({k: v for k, v in keys.items() if k != missing}))
        assert any(f"{missing} fehlt" in m for m in wc.key_file_findings(partial))
    assert any("nicht lesbar" in m for m in wc.key_file_findings(tmp_path / "absent.env"))


def test_key_file_check_compares_what_the_shell_exports(tmp_path, monkeypatch, capsys):
    # docker compose prefers an exported value over the file -- also an
    # empty one.
    keys = _keys()
    env = _env(tmp_path, _lines(keys))
    for exported in (_key(), ""):
        assert any("exportiert" in m for m in wc.key_file_findings(env, {DELEG: exported}))
    assert wc.key_file_findings(env, dict(keys)) == []
    monkeypatch.setenv(HOOK, _key())
    assert _cli(REAL_CONFIG, "--keys-only", "--env-file", str(env)) == 1
    assert "exportiert" in capsys.readouterr().out


# ===========================================================================
# R-Form: the one key file form compose, python-dotenv and kubectl read alike
# ===========================================================================

FORM_CASES = [
    # Compose reads `v #c` as `v`, a line reader as `v #c`.
    pytest.param("{D}={v} # old-shared-value", "nicht eindeutig", id="inline-comment"),
    pytest.param("{D}='{v}'", "nicht ueberpruefbar", id="quoted"),
    pytest.param("{D} = {v}", "nicht ueberpruefbar", id="spaces"),
    pytest.param("  {D}={v}", "nicht ueberpruefbar", id="indented"),
    pytest.param("export {D}={v}", "nicht ueberpruefbar", id="export"),
    pytest.param("{D}: {v}", "nicht ueberpruefbar", id="colon"),
    pytest.param("{D}", "nicht ueberpruefbar", id="bare-name"),
    # python-dotenv reads 'NAME'=v as a definition of NAME.
    pytest.param("'{D}'={v}", "nicht ueberpruefbar", id="quoted-name"),
    pytest.param("OTHER=1 {D}={v}", "nicht eindeutig", id="name-inside-another-line"),
    # python-dotenv expands ${NAME} -- a copy of the key under
    # another name without its value appearing in the file.
    pytest.param("COPY=${{{D}}}\n{D}={v}", "nicht eindeutig", id="expansion"),
    # Internal cross-check D2: a Unicode case variant (U+017F long s) that
    # matches case-insensitively but lower-cases to no constant.
    pytest.param("{D}={v}\nFOO=WEAVE_DELEGATION_\u017fECRET", "abweichender Schreibweise", id="unicode-case-variant"),
    # pydantic-settings reads the lower-case name as the key.
    pytest.param("{D}={v}\nweave_delegation_secret={v}", "mehrfach definiert", id="case-variant"),
    pytest.param("{D}={v}\n{D}={v}", "mehrfach definiert", id="duplicate"),
    # python-dotenv treats \\' as an escape inside single quotes, compose not.
    pytest.param("NOTES='a\\'\n{D}={v}", "nicht ueberpruefbar", id="backslash-escape"),
    # A key line inside a quoted multi-line value is text.
    pytest.param('NOTES="first\n{D}={v}\nlast"', "nicht ueberpruefbar", id="key-line-in-multiline-value"),
    # \r and U+2028 split a line for python-dotenv, not for compose.
    pytest.param("RETRIEVAL_API_TOKEN=v\r{D}={v}", "Zeilenumbrueche", id="carriage-return"),
    pytest.param("RETRIEVAL_API_TOKEN=v\u2028{D}={v}", "Zeilenumbrueche", id="u2028"),
]


@pytest.mark.parametrize(("extra", "expected"), FORM_CASES)
def test_key_file_check_refuses_every_line_some_reader_reads_differently(tmp_path, extra, expected):
    # The delegation key appears only in the case's own line(s); the webhook
    # key line is valid.
    keys = {DELEG: _key(), HOOK: _key()}
    line = extra.format(D=DELEG, v=keys[DELEG])
    findings = wc.key_file_findings(_env(tmp_path, f"{line}\n{HOOK}={keys[HOOK]}\n"))
    assert any(expected in m for m in findings), findings
    assert all(value not in "".join(findings) for value in keys.values())


def test_key_file_check_refuses_a_bom_and_non_utf8(tmp_path):
    keys = _keys()
    bom = tmp_path / "bom.env"
    bom.write_bytes(("\ufeff" + _lines(keys)).encode("utf-8"))
    assert wc.key_file_findings(bom)
    latin = tmp_path / "latin.env"
    latin.write_bytes((_lines(keys) + "NOTES=\xff\n").encode("latin-1"))
    assert any("UTF-8" in m for m in wc.key_file_findings(latin))


def test_plain_lines_with_any_other_content_are_accepted():
    # Negative control: comments, empty lines and unquoted values with
    # spaces, '#' or '=' are the supported form and no finding.
    text = "# comment\n\nNOTES=a b c\nURL=http://x/?y=1#z\nEMPTY=\n"
    assert wc.key_lines_from_text(text, "x") == ({}, [])


@pytest.mark.parametrize("value", [
    pytest.param("http://x\n{D}=" + "a" * 40, id="multiline-with-key-line"),
    pytest.param("'quoted", id="leading-quote"),
    pytest.param("http://x\rOTHER=1", id="carriage-return"),
    pytest.param("prefix-${{D}}", id="expansion-of-a-key"),
])
def test_render_refuses_a_value_that_breaks_the_form_and_keeps_the_last_file(tmp_path, config, value, capsys):
    # Render wrote a file its own check refused. The serialized
    # bytes are re-read before the atomic replace; a refused render leaves
    # the last valid file byte for byte.
    out = tmp_path / "deploy.env"
    keys = _keys()
    assert wc.render(config, out, environ={**keys, "TOOLS_BASE_URL": "http://tools:8000"}) == 0
    before = out.read_bytes()
    assert wc.render(config, out, environ={**keys, "TOOLS_BASE_URL": value.replace("{D}", DELEG)}) == 1
    assert out.read_bytes() == before
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".deploy.env.")]
    err = capsys.readouterr().err
    assert all(v not in err for v in keys.values())


# ===========================================================================
# R-Excl: no key value under any other name
# ===========================================================================

@pytest.mark.parametrize("key", [DELEG, HOOK])
@pytest.mark.parametrize("host", [
    pytest.param("{k}", id="exact-copy"),
    # Whatever the format of the host value -- this one is no valid key.
    pytest.param('["https://x.invalid/?t={k}", "a b"]', id="inside-non-key-value"),
])
def test_render_refuses_a_key_value_under_another_name(tmp_path, config, key, host, capsys):
    keys = _keys()
    out = tmp_path / "out.env"
    for extra in ({"TOOLS_BASE_URL": host.format(k=keys[key])},
                  {"TOOLS_BASE_URL": "u", "PUBLIC_URL": host.format(k=keys[key])}):  # public override
        assert wc.render(config, out, environ={**keys, **extra}) == 1
        assert not out.exists()
        err = capsys.readouterr().err
        assert "unter anderem Namen" in err and keys[key] not in err


@pytest.mark.parametrize("key", [DELEG, HOOK])
def test_render_refuses_a_key_value_in_another_export(tmp_path, config, key, capsys):
    # Internal cross-check D4: docker compose would interpolate that export
    # under its own name -- render refuses like check does.
    keys = _keys()
    out = tmp_path / "out.env"
    assert wc.render(config, out, environ={**keys, "TOOLS_BASE_URL": "u", "RUNTIME_BOTS_BASE_URL": f"x{keys[key]}"}) == 1
    assert not out.exists()
    err = capsys.readouterr().err
    assert "weitere Variable" in err and keys[key] not in err


@pytest.mark.parametrize("key", [DELEG, HOOK])
@pytest.mark.parametrize("where", ["file", "file-non-key-value", "shell-export"])
def test_check_refuses_a_key_value_under_another_name(tmp_path, monkeypatch, capsys, key, where):
    environ = _real_environ()
    env = tmp_path / "deploy.env"
    assert wc.render(REAL_CONFIG, env, environ=environ) == 0
    old = f"RETRIEVAL_API_TOKEN={environ['RETRIEVAL_API_TOKEN']}\n"
    if where == "shell-export":
        monkeypatch.setenv("RETRIEVAL_API_TOKEN", environ[key])
    else:
        host = environ[key] if where == "file" else f"[x {environ[key]}]"
        env.write_text(env.read_text().replace(old, f"RETRIEVAL_API_TOKEN={host}\n", 1))
    for extra in ([], ["--keys-only"]):
        assert _cli(REAL_CONFIG, *extra, "--env-file", str(env)) == 1
        out, err = capsys.readouterr()
        assert "Schluesselwert" in out or f"Wert von {key}" in out
        assert environ[key] not in out + err


# ===========================================================================
# CLI scope: one source file; single-service files are developer mode
# ===========================================================================

def test_keys_only_checks_a_secret_source_without_weave_yaml(tmp_path, capsys):
    # The existingSecret source holds just the two keys; --keys-only needs no
    # weave.yaml at all and names what it did not check.
    absent = tmp_path / "no-weave.yaml"
    good = _env(tmp_path, _lines(_keys()), f"{DELEG}.env")  # a key name in the path is no finding
    assert _cli(absent, "--keys-only", "--env-file", str(good)) == 0
    out = capsys.readouterr().out
    assert "nur Signaturschluessel" in out and "Nicht geprueft" in out and "existingSecret" in out
    shared = _key()
    bad = _env(tmp_path, f"{DELEG}={shared}\n{HOOK}={shared}\n", "bad.env")
    assert _cli(absent, "--keys-only", "--env-file", str(bad)) == 1
    assert shared not in capsys.readouterr().out


def test_rendered_real_config_passes_the_full_and_the_keys_only_check(tmp_path, capsys):
    out = tmp_path / "deploy.env"
    assert wc.render(REAL_CONFIG, out, environ=_real_environ()) == 0
    assert _cli(REAL_CONFIG, "--env-file", str(out)) == 0
    assert _cli(REAL_CONFIG, "--keys-only", "--env-file", str(out)) == 0


def test_service_env_is_developer_mode_and_never_claims_a_signing_key_release(tmp_path, capsys):
    # No multi-file signing key logic. With --service-env the signing keys are
    # not checked, the output says so, and --keys-only refuses the mix.
    environ = _real_environ()
    env = tmp_path / "deploy.env"
    assert wc.render(REAL_CONFIG, env, environ=environ) == 0
    tools = _env(tmp_path, f"{HOOK}={environ[HOOK]}\n", "tools.env")
    _cli(REAL_CONFIG, "--env-file", str(env), "--service-env", f"tools={tools}")
    out = capsys.readouterr().out
    assert "Signaturschluessel nicht geprueft" in out and "Entwicklerbetrieb" in out
    assert "Signaturschluessel:" not in out and environ[HOOK] not in out
    assert _cli(REAL_CONFIG, "--keys-only", "--env-file", str(env), "--service-env", f"tools={tools}") == 2
    for name in ("migrate-delegation-keys",):
        with pytest.raises(SystemExit):
            wc.main([name])


# ===========================================================================
# R-Diag: no diagnostic prints a value or a freely entered name
# ===========================================================================

@pytest.mark.parametrize("template", [
    # weave.yaml positions: every name the tool rejects and its parser errors.
    pytest.param("services:\n  tools:\n    settings:\n      {c}:\n        value: x\n", id="setting-name"),
    pytest.param("services:\n  {c}:\n    settings: {{}}\n", id="service-name"),
    pytest.param("shared:\n  X:\n    value: 1\n    targets:\n      - {{service: {c}, var: Y}}\n", id="target-service"),
    pytest.param("shared:\n  X:\n    value: 1\n    targets:\n      - {{service: api, var: {c}}}\n", id="target-var"),
    pytest.param("services:\n  tools:\n    settings:\n      X:\n        secret: true\n        env_var: {c}\n",
                 id="env-var"),
    pytest.param("services:\n  tools:\n    settings:\n      X: {c}\n", id="entry-not-a-mapping"),
    pytest.param("services:\n  tools: [{c}\n", id="yaml-syntax-error"),
    pytest.param("services:\n  tools:\n    settings:\n      X: {{value: 1}}\n      \"{c}\": [\n", id="yaml-error-quoted"),
    pytest.param("services: {c}\n", id="block-not-a-mapping"),
    # Internal cross-check D1: constructor errors outside yaml.YAMLError.
    pytest.param("shared: {{FOO: {{value: !!int {c}, targets: [{{service: api, var: FOO}}]}}}}\n", id="tagged-int"),
    pytest.param("shared: {{FOO: {{value: !!float {c}, targets: [{{service: api, var: FOO}}]}}}}\n", id="tagged-float"),
    # `!!bool` raises KeyError(<scalar lower-cased>).
    pytest.param("shared: {{FOO: {{value: !!bool {c}, targets: [{{service: api, var: FOO}}]}}}}\n", id="tagged-bool"),
])
def test_config_tool_diagnostics_never_echo_weave_yaml_input(tmp_path, template, capsys):
    # The canary is a valid key value with a lower-case prefix: grammar and
    # type checks fail on it, so every message that could quote it fires.
    canary = "k" + _key()
    path = _env(tmp_path, template.format(c=canary), "weave.yaml")
    env = _env(tmp_path, _lines(_keys()))
    assert wc.main(["--config", str(path), "render", "--out", str(tmp_path / "o.env")]) != 0
    assert wc.main(["--config", str(path), "helm-values", "--out", str(tmp_path / "v.yaml")]) != 0
    assert _cli(path, "--env-file", str(env)) != 0
    out, err = capsys.readouterr()
    assert "Zeile" in out + err or "YAML" in out + err
    assert canary not in out + err and canary.lower() not in out + err


@pytest.mark.parametrize("command", ["render", "helm-values", "check"])
def test_cli_boundary_prints_no_unexpected_error_detail(tmp_path, monkeypatch, capsys, command):
    # Output boundary in main(): an unforeseen exception whose text
    # quotes input ends with a fixed message and exit 2, never a traceback.
    canary = "k" + _key()

    def boom(*_args, **_kwargs):
        raise RuntimeError(canary)

    monkeypatch.setattr(wc, "load_items", boom)
    args = {"render": ["--out", str(tmp_path / "o.env")], "helm-values": ["--out", str(tmp_path / "v.yaml")],
            "check": ["--env-file", str(_env(tmp_path, _lines(_keys())))]}[command]
    assert wc.main(["--config", str(REAL_CONFIG), command, *args]) == 2
    out, err = capsys.readouterr()
    assert "RuntimeError" in err and canary not in out + err


def test_service_env_argument_errors_never_echo_the_argument(tmp_path, capsys):
    canary = _key()
    with pytest.raises(SystemExit) as exc:
        _cli(REAL_CONFIG, "--env-file", str(_env(tmp_path, "")), "--service-env", canary)
    out, err = capsys.readouterr()
    assert canary not in f"{exc.value}{out}{err}"


@pytest.mark.parametrize("key", [DELEG, HOOK])
@pytest.mark.parametrize("field", ["CORS_ORIGINS", "every-field"])
def test_check_never_prints_a_key_found_in_another_field(tmp_path, capsys, key, field):
    # The CORS_ORIGINS finding printed the raw value. "every-field"
    # puts the key into every other variable at once, so each diagnostic that
    # could quote a value fires (JSON, number, backend, login chain, limits,
    # drift of the shared public values).
    environ = _real_environ()
    env = tmp_path / "deploy.env"
    assert wc.render(REAL_CONFIG, env, environ=environ) == 0
    lines = []
    for lineno, line in enumerate(env.read_text().splitlines()):
        name = line.partition("=")[0]
        if "=" in line and not line.startswith("#") and name not in wc.SIGNING_KEY_VARS and field in (name, "every-field"):
            line = f"{name}={environ[key]}.{lineno}"
        lines.append(line)
    env.write_text("\n".join(lines) + "\n")
    capsys.readouterr()
    for extra in ([], ["--keys-only"]):
        assert _cli(REAL_CONFIG, *extra, "--env-file", str(env)) == 1
        out, err = capsys.readouterr()
        assert f"Wert von {key}" in out and environ[key] not in out + err
        if not extra:
            assert "CORS_ORIGINS ist kein gueltiges JSON-Array" in out
            assert field == "CORS_ORIGINS" or "laeuft auseinander" in out


# ===========================================================================
# Compose: fixed recipients, no defaults (R-Dist)
# ===========================================================================

def test_compose_hands_each_key_only_to_its_recipients_without_defaults():
    text = (REPO_ROOT / "deploy" / "docker-compose.weave.yml").read_text(encoding="utf-8")
    compose = yaml.safe_load(text)
    holders: dict[str, set[str]] = {}
    for name, service in compose["services"].items():
        env = service.get("environment") or {}
        assert not service.get("env_file"), f"{name}: env_file would hand over all of deploy/.env"
        for var, value in (env.items() if isinstance(env, dict) else []):
            if var.upper() in wc.SIGNING_KEY_VARS:
                assert value == f"${{{var}:?{value.split(':?', 1)[1]}", (name, var)  # required, no default
                holders.setdefault(var, set()).add(name)
            else:
                assert not any(f"${{{k}" in str(value) for k in wc.SIGNING_KEY_VARS), (name, var)
    assert holders == {
        DELEG: {"weave-runtime", "weave-tools-backend", "weave-tools-mcp"},
        HOOK: {"weave-runtime"},
    }


# ===========================================================================
# Helm
# ===========================================================================

needs_helm = pytest.mark.skipif(not shutil.which("helm"), reason="helm not installed")

EXPECTED_DISTRIBUTION = {
    "t-weave-runtime/runtime": [DELEG, HOOK],
    "t-weave-tools-backend/tools-backend": [DELEG],
    "t-weave-tools-mcp/tools-mcp": [DELEG],
}
GENERATED = yaml.safe_load((CHART / "values.generated.yaml").read_text(encoding="utf-8"))


def _helm(tmp_path: Path, values: dict, *args: str) -> subprocess.CompletedProcess:
    values_file = tmp_path / "values.yaml"
    values_file.write_text(yaml.safe_dump(values), encoding="utf-8")
    return subprocess.run(
        ["helm", "template", "t", str(CHART), "-f", str(values_file), *args],
        capture_output=True, text=True, check=False,
    )


def _mode_values(mode: str, keys: dict) -> dict:
    if mode == "create":
        return {"secrets": {"create": True, "values": dict(keys)}}
    return {"secrets": {"existingSecret": "weave-platform-secrets"}}


def _set(values: dict, path: tuple, value) -> dict:
    node = values
    for part in path[:-1]:
        node = node.setdefault(part, {})
    node[path[-1]] = value
    return values


def _kubelet_expand(text: str, defined: dict[str, str]) -> str:
    """LOCAL MODEL of the kubelet's $(VAR) expansion in env values and
    command/args (port of Kubernetes third_party/forked/golang/expansion,
    Expand/tryReadVariableName): "$$" -> "$", "$(NAME)" -> the value of a
    variable defined EARLIER in the same container, anything else literal.
    Not a live kubelet: a real cluster run stays a release gate."""
    out, cursor, checkpoint = [], 0, 0
    while cursor < len(text):
        if text[cursor] == "$" and cursor + 1 < len(text):
            out.append(text[checkpoint:cursor])
            rest = text[cursor + 1:]
            advance = 1
            if rest[0] == "$":
                out.append("$")
            elif rest[0] == "(" and ")" in rest:
                name = rest[1:rest.index(")")]
                out.append(defined.get(name, f"$({name})"))
                advance = rest.index(")") + 1
            else:
                out.append("$" + rest[0])
            cursor += advance
            checkpoint = cursor + 1
        cursor += 1
    return "".join(out) + text[checkpoint:]


def _signing_key_exposure(manifest_text: str, key_values=()) -> dict[str, list[str]]:
    """container -> sorted signing keys it receives, one entry per env
    item (duplicates stay visible). Fails on any literal, case variant,
    renamed or optional signing key reference, on envFrom, on a key value in
    plain text outside the chart's own Secret, and -- with the modelled
    kubelet expansion (_kubelet_expand) -- on any other env value or
    command/args entry that would RESOLVE to a signing key.
    Each secretKeyRef resolves to a marker, so this holds in both secret
    modes without key bytes."""
    exposure: dict[str, list[str]] = {}
    for doc in yaml.safe_load_all(manifest_text):
        if not doc:
            continue
        if key_values and doc.get("kind") != "Secret":
            dumped = yaml.safe_dump(doc)
            assert not any(v in dumped for v in key_values), f"{doc['kind']} {doc['metadata']['name']}: key in plain text"
        spec = doc.get("spec") or {}
        pod = (spec.get("template") or spec.get("jobTemplate", {}).get("spec", {}).get("template") or {}).get("spec")
        if not pod:
            continue
        for container in pod.get("containers", []) + pod.get("initContainers", []):
            name = f"{doc['metadata']['name']}/{container['name']}"
            assert not container.get("envFrom"), f"{name}: envFrom"
            defined: dict[str, str] = {}
            for env in container.get("env", []):
                ref = (env.get("valueFrom") or {}).get("secretKeyRef")
                names = {env["name"].upper(), (ref or {}).get("key", "").upper()}
                resolved = f"<secret:{ref['key']}>" if ref else _kubelet_expand(str(env.get("value", "")), defined)
                if not ref:
                    assert "<secret:WEAVE_" not in resolved, f"{name}: {env['name']} resolves to a signing key"
                defined[env["name"]] = resolved
                if not names & set(wc.SIGNING_KEY_VARS):
                    continue
                assert ref, f"{name}: {env['name']} without secretKeyRef"
                assert env["name"] == ref["key"] and ref["key"] in wc.SIGNING_KEY_VARS, f"{name}: renamed/case variant"
                assert not ref.get("optional"), f"{name}: optional signing key reference"
                exposure.setdefault(name, []).append(ref["key"])
            for arg in (container.get("command") or []) + (container.get("args") or []):
                assert "<secret:WEAVE_" not in _kubelet_expand(str(arg), defined), f"{name}: command/args"
    return {k: sorted(v) for k, v in exposure.items()}


# --- R-Dist: exact, fixed distribution in both secret modes -----------------

@needs_helm
@pytest.mark.parametrize("mode", ["create", "existingSecret"])
@pytest.mark.parametrize("variant", ["plain", "optional", "restated-lists"])
def test_helm_rendered_distribution_is_exact(tmp_path, mode, variant):
    # The generic override paths keep working (optional references, a wrapper
    # restating the generated lists) and cannot move a key: weave.signingKeyEnv is
    # the only source of signing key references.
    keys = _keys()
    values = _mode_values(mode, keys)
    if variant == "optional":
        values["secrets"]["optional"] = True
    elif variant == "restated-lists":
        values["secrets"].update(runtime=GENERATED["secrets"]["runtime"], tools=GENERATED["secrets"]["tools"])
    result = _helm(tmp_path, values)
    assert result.returncode == 0, result.stderr[-800:]
    assert _signing_key_exposure(result.stdout, key_values=tuple(keys.values())) == EXPECTED_DISTRIBUTION
    if variant == "optional":  # other references stay optional; signing key ones never are
        assert "optional: true" in result.stdout


@needs_helm
@pytest.mark.parametrize("mode", ["create", "existingSecret"])
@pytest.mark.parametrize("path", [
    ("internalUrls", "toolsBackend"),  # runtime TOOLS_BASE_URL, sent to n8n in every webhook body
    ("internalUrls", "retrieval"),     # runtime and tools REST/MCP
    ("config", "runtime", "LOG_LEVEL"),
    ("config", "tools", "LOG_LEVEL"),
    ("config", "runtime", "ZZ_LIST", "list"),  # non-string values are quoted as text too
])
def test_helm_operator_values_never_resolve_to_a_key(tmp_path, mode, path):
    # Kubernetes resolves $(VAR) in an env value from an
    # earlier variable of the same container, so a generic field could carry
    # a key under another name although no manifest text contains it.
    # Operator values are literal ("$" -> "$$"); the chart's own $(VAR)
    # URLs keep working. Resolution is modelled locally (_kubelet_expand).
    keys = _keys()
    reference = "http://x/" + "".join(f"$({k})${k}$$({k})" for k in wc.SIGNING_KEY_VARS)
    if path[-1] == "list":
        path, reference = path[:-1], [reference]
    values = _set(_mode_values(mode, keys), path, reference)
    result = _helm(tmp_path, values)
    assert result.returncode == 0, result.stderr[-800:]
    plain = tuple(keys.values()) if mode == "create" else ()
    assert _signing_key_exposure(result.stdout, key_values=plain) == EXPECTED_DISTRIBUTION
    assert "$$(WEAVE_" in result.stdout  # the operator text arrives, literally
    # The chart's own reference still resolves (escaping is not global).
    assert ":$(API_DB_PASSWORD)@" in result.stdout


@needs_helm
def test_helm_lint_passes_with_generated_keys(tmp_path):
    values_file = tmp_path / "values.yaml"
    values_file.write_text(yaml.safe_dump(_mode_values("create", _keys())), encoding="utf-8")
    result = subprocess.run(
        ["helm", "lint", str(CHART), "-f", str(values_file)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout[-800:]


# --- R-Name: the names are reserved at every generic chart position ---------

def SECRETS_LIST(svc: str, name: str) -> tuple:
    return ("secrets", svc), GENERATED["secrets"].get(svc, []) + [name]


RESERVED_POSITIONS = [
    # secrets.<service> lists and their variants.
    pytest.param(*SECRETS_LIST("tools", HOOK), id="tools-list-webhook"),
    pytest.param(*SECRETS_LIST("tools", HOOK.lower()), id="tools-list-webhook-lowercase"),
    pytest.param(*SECRETS_LIST("tools", DELEG), id="tools-list-delegation-duplicate"),
    pytest.param(*SECRETS_LIST("retrieval", DELEG), id="retrieval-list-delegation"),
    pytest.param(*SECRETS_LIST("chat", DELEG), id="chat-list-delegation"),
    pytest.param(("secrets", "n8n"), [HOOK], id="unknown-service-list"),
    # config.<service>: a key as plain-text environment.
    pytest.param(("config", "tools", HOOK), "VALUE", id="tools-config-webhook"),
    pytest.param(("config", "runtime", DELEG), "VALUE", id="runtime-config-delegation"),
    pytest.param(("config", "tools", HOOK.lower()), "VALUE", id="tools-config-webhook-lowercase"),
    pytest.param(("config", "n8n", HOOK), "VALUE", id="unknown-service-config"),
    # Names that only become a key after trimming, lower-casing or a
    # line break must not get past the name grammar.
    pytest.param(*SECRETS_LIST("tools", HOOK + " "), id="list-trailing-space"),
    pytest.param(*SECRETS_LIST("chat", " " + DELEG), id="list-leading-space"),
    pytest.param(*SECRETS_LIST("tools", HOOK.replace("K", "\u212a")), id="list-kelvin-sign"),
    pytest.param(*SECRETS_LIST("tools", f"X\n- name: {HOOK}\n  value: injected"), id="list-newline-injection"),
    pytest.param(("config", "tools", HOOK + "\t"), "VALUE", id="config-trailing-tab"),
    pytest.param(("config", "tools", f"X\n- name: {HOOK}\n  valueFrom:\n    secretKeyRef:\n      name: s\n      key: {HOOK}"),
                 "VALUE", id="config-newline-injection"),
    # secretKeyRef keys that come from values outside secrets.<service>.
    *[pytest.param(path, var, id=f"{'.'.join(path[-3:])}-{tag}") for path in [
        ("dbBootstrap", "superuser", "passwordSecret", "key"),
        ("postgresql", "cnpg", "backup", "s3CredentialsSecret", "accessKeyIdKey"),
        ("postgresql", "cnpg", "backup", "s3CredentialsSecret", "secretAccessKeyKey"),
        ("postgresql", "cnpg", "barmanCloudPlugin", "s3CredentialsSecret", "accessKeyIdKey"),
        ("postgresql", "cnpg", "barmanCloudPlugin", "s3CredentialsSecret", "secretAccessKeyKey"),
    ] for var, tag in ((HOOK, "webhook"), (DELEG.lower(), "lowercase")) if tag == "webhook" or path[0] == "dbBootstrap"],
]


@needs_helm
@pytest.mark.parametrize("mode", ["create", "existingSecret"])
@pytest.mark.parametrize(("path", "value"), RESERVED_POSITIONS)
def test_helm_refuses_a_reserved_name_at_every_generic_position(tmp_path, mode, path, value):
    keys = _keys()
    values = _set(_mode_values(mode, keys), path, keys[HOOK] if value == "VALUE" else value)
    if mode == "create" and path[0] == "secrets":  # every listed name exists in the created Secret
        for name in value:
            values["secrets"]["values"].setdefault(name, keys.get(name, _key()))
    result = _helm(tmp_path, values)
    assert result.returncode != 0, f"rendered: {_signing_key_exposure(result.stdout)}"
    assert all(v not in result.stderr for v in keys.values())


# --- R-Wert: the chart-managed Secret ---------------------------------------

@needs_helm
@pytest.mark.parametrize(("delegation", "webhook"), [
    pytest.param(None, "VALID", id="yaml-null"),
    pytest.param(123456789012345678901234567890123456, "VALID", id="integer"),
    pytest.param(["a" * 40], "VALID", id="list"),
    pytest.param("", "VALID", id="empty"),
    pytest.param("x" * 31, "VALID", id="too-short"),
    pytest.param("changeme-" + "a" * 40, "VALID", id="placeholder"),
    pytest.param("a" * 40 + " #c", "VALID", id="inline-comment"),
    pytest.param("MISSING", "VALID", id="delegation-missing"),
    pytest.param("VALID", "MISSING", id="webhook-missing"),
    pytest.param("SAME", "SAME", id="equal"),
    pytest.param("SAME", "SAME+x", id="webhook-contains-delegation"),
])
def test_helm_refuses_invalid_key_values(tmp_path, delegation, webhook):
    shared = _key()
    resolve = {"VALID": _key(), "SAME": shared, "SAME+x": shared + "x"}
    values = {
        var: resolve.get(value, value) if isinstance(value, str) else value
        for var, value in ((DELEG, delegation), (HOOK, webhook)) if value != "MISSING"
    }
    result = _helm(tmp_path, _mode_values("create", values))
    assert result.returncode != 0
    assert "Signaturschluessel" in result.stderr and shared not in result.stderr


@needs_helm
def test_helm_stores_two_generated_keys_unchanged(tmp_path):
    keys = _keys()
    result = _helm(tmp_path, _mode_values("create", keys))
    assert result.returncode == 0, result.stderr[-800:]
    secret = next(d for d in yaml.safe_load_all(result.stdout) if d and d["kind"] == "Secret")
    assert {k: base64.b64decode(secret["data"][k]).decode() for k in keys} == keys


@needs_helm
@pytest.mark.parametrize(("switches", "needed"), [
    pytest.param({"runtime": False, "toolsBackend": False}, set(), id="both-off"),
    pytest.param({"runtime": False, "toolsBackend": True}, {DELEG}, id="tools-only"),
    pytest.param({"runtime": True, "toolsBackend": False}, {DELEG, HOOK}, id="runtime-only"),
])
def test_helm_requires_exactly_the_keys_of_the_enabled_recipients(tmp_path, switches, needed):
    # A function switch, not a stop exception: a key is mandatory as soon as
    # a service that reads it is enabled.
    base = {"secrets": {"create": True, "values": {"POSTGRES_PASSWORD": "x"}}}
    base.update({svc: {"enabled": on} for svc, on in switches.items()})
    assert _helm(tmp_path, base).returncode == (1 if needed else 0)
    for var in needed:
        partial = {k: v for k, v in _keys().items() if k != var}
        values = dict(base, secrets={"create": True, "values": {"POSTGRES_PASSWORD": "x", **partial}})
        result = _helm(tmp_path, values)
        assert result.returncode != 0 and f"secrets.values.{var} fehlt" in result.stderr


@needs_helm
def test_helm_refuses_an_old_invalid_key_even_with_every_recipient_off(tmp_path):
    # No stop exception any more. The stop scales with kubectl and
    # renders nothing (R-Stop below) -- so a values file carrying an old,
    # invalid key is refused in every configuration, and the value is not
    # printed.
    legacy = "legacy-short-key"
    values = {
        "secrets": {"create": True, "values": {DELEG: legacy}},
        "runtime": {"enabled": False}, "toolsBackend": {"enabled": False},
    }
    result = _helm(tmp_path, values)
    assert result.returncode != 0 and "Signaturschluessel" in result.stderr and legacy not in result.stderr


# --- R-Excl: no key value under another name in the chart values ------------

@needs_helm
@pytest.mark.parametrize(("key", "where"), [
    pytest.param(DELEG, "secret-alias", id="delegation-as-RETRIEVAL_API_TOKEN"),
    pytest.param(HOOK, "secret-alias", id="webhook-as-RETRIEVAL_API_TOKEN"),
    pytest.param(HOOK, "config-value", id="webhook-inside-a-config-url"),
    # No format filter -- the host value is no valid key itself.
    pytest.param(DELEG, "config-non-key-value", id="delegation-inside-a-value-with-spaces"),
    pytest.param(HOOK, "secret-alias-stopped", id="webhook-alias-with-recipients-off"),
    pytest.param(None, "secret-alias", id="independent-value-renders"),
])
def test_helm_refuses_a_key_value_under_another_name(tmp_path, key, where):
    keys = _keys()
    values = _mode_values("create", keys)
    value = keys[key] if key else _key()
    if where.startswith("secret-alias"):
        values["secrets"]["values"]["RETRIEVAL_API_TOKEN"] = value
        if where.endswith("stopped"):
            values.update(runtime={"enabled": False}, toolsBackend={"enabled": False})
    elif where == "config-value":
        values["config"] = {"api": {"SOME_URL": f"https://example.invalid/?t={value}"}}
    else:
        values["config"] = {"chat": {"NOTES": f"old key was {value} (rotated)"}}
    result = _helm(tmp_path, values)
    if key is None:
        assert result.returncode == 0, result.stderr[-800:]
        assert _signing_key_exposure(result.stdout) == EXPECTED_DISTRIBUTION
        return
    assert result.returncode != 0 and result.stdout == ""
    assert f"Der Wert von secrets.values.{key} steht ausserdem" in result.stderr
    assert all(v not in result.stderr for v in keys.values())


# --- R-Diag: chart failure texts never echo operator input ------------------

CANARY = "c" + secrets.token_hex(24)

CHART_DIAG_POSITIONS = [
    # The values that used to be interpolated into fail texts.
    pytest.param(("redis", "mode"), CANARY, id="redis.mode"),
    pytest.param(("postgresql", "mode"), CANARY, id="postgresql.mode"),
    pytest.param(("secrets", "values", CANARY), _key(), id="unknown-secrets-values-name"),
    pytest.param(("secrets", CANARY.upper()[:20].lower()), [DELEG], id="unknown-service-name"),
    pytest.param(("config", "tools", f"bad name {CANARY}"), "x", id="invalid-config-name"),
    pytest.param(("secrets", "tools"), [f"bad name {CANARY}"], id="invalid-list-name"),
    pytest.param(("autoscaling", "runtime"), {"enabled": True, "minReplicas": 7, "maxReplicas": 3}, id="hpa-min-max"),
    # Internal cross-check D3: a scalar secrets.values was echoed by `range`.
    pytest.param(("secrets", "values"), CANARY, id="secrets-values-not-a-map"),
]


@needs_helm
@pytest.mark.parametrize(("path", "value"), CHART_DIAG_POSITIONS)
def test_helm_failure_texts_never_echo_values_or_free_names(tmp_path, path, value):
    keys = _keys()
    values = _set(_mode_values("create", keys), path, value)
    if path[:2] == ("secrets", "tools"):
        values["secrets"]["values"].update({n: _key() for n in value})
    result = _helm(tmp_path, values)
    assert result.returncode != 0
    leaked = [CANARY, CANARY.upper()[:20].lower(), *keys.values()]
    if path[0] == "autoscaling":
        leaked = [*keys.values()]
        message = result.stderr.split("): ", 1)[-1]
        assert "minReplicas" in message and "7" not in message and "3" not in message
    assert all(v not in result.stderr for v in leaked), result.stderr[-600:]


# --- R-Stop: the stop renders nothing; persistent data stays ------

def test_documented_stop_scales_without_rendering_old_values():
    # Step 2 of the cutover stops the whole application with kubectl --
    # no Helm render, upgrade or rollback with the old values -- pauses KEDA
    # and keeps Postgres and Redis. (Static evidence; its effect in a live
    # cluster is a separate release gate.)
    text = (REPO_ROOT / "docs" / "betrieb.md").read_text(encoding="utf-8")
    section = text[text.index("### 9.0"):text.index("### 9.1")]
    stop = section[section.index("2. **Die ganze Anwendung stoppen"):section.index("3. **Zwei neue")]
    assert "kubectl -n \"$NS\" scale deploy -l \"$APP\" --replicas=0" in stop
    assert "component notin (postgres,redis," in stop
    assert "autoscaling.keda.sh/paused-replicas=0" in stop
    assert "--for=delete" in stop and "get pvc" in stop
    commands = [line for line in stop.splitlines() if line.strip().startswith(("helm ", "kubectl"))]
    assert not [c for c in commands if c.strip().startswith(("helm upgrade", "helm template", "helm rollback", "helm install"))]


def _cutover_section() -> str:
    text = (REPO_ROOT / "docs" / "betrieb.md").read_text(encoding="utf-8")
    return text[text.index("### 9.0"):text.index("### 9.1")]


def _bash_block(part: str, until: str | None = None) -> str:
    # The first ```bash block of a runbook step, dedented; cut at `until`.
    body = part.split("```bash\n", 1)[1].split("```", 1)[0]
    lines = [line[3:] if line.startswith("   ") else line for line in body.splitlines()]
    script = "\n".join(lines)
    return script.split(until, 1)[0] if until else script


_FAKE_DOCKER = """#!/bin/bash
printf '%s|%s|%s\\n' "$PWD" "${COMPOSE_FILE-unset}" "$*" >> "$FAKE_LOG"
if [ -n "$FAKE_FAIL" ] && [[ "$*" =~ $FAKE_FAIL ]]; then exit 1; fi
if [[ "$*" == *"config --services"* ]]; then cat "$FAKE_SERVICES"; fi
if [[ "$*" == *"oneoff=True"* ]]; then printf '%s\n' $FAKE_ONEOFF; fi
if [[ "$*" == *"service=redis"* ]]; then echo redis1; fi
case "$*" in
  "ps -q --filter label=com.docker.compose.project=weave-ziel --filter label=com.docker.compose.service=weave-runtime") echo runtime1 ;;
  "ps -q --filter label=com.docker.compose.project=weave-ziel --filter label=com.docker.compose.service=weave-tools-backend") echo tools1 ;;
  "ps -q --filter label=com.docker.compose.project=weave-ziel --filter label=com.docker.compose.service=weave-tools-mcp") echo mcp1 ;;
esac
if [[ "$1 $2" == "exec -i" ]]; then
  cat > "$FAKE_STDIN"; printf 'aof_enabled:1\r\nloading:0\r\naof_last_write_status:ok\r\ndb0:keys=3,expires=0\r\n'
fi
exit 0
"""


_CF = "/srv/weave/deploy/docker-compose.weave.yml,/srv/weave/deploy/docker-compose.override.yml"


def _run_runbook(tmp_path, script: str, fail: str = "", mktemp_fails: bool = False, oneoff: str = "",
                 cwd: Path = REPO_ROOT) -> list[tuple[str, str, str]]:
    # Runs a runbook block under bash with a stand-in `docker` that only logs.
    # Returns (cwd, COMPOSE_FILE, argv) per docker call.
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "docker").write_text(_FAKE_DOCKER, encoding="utf-8")
    (bindir / "docker").chmod(0o755)
    if mktemp_fails:
        (bindir / "mktemp").write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
        (bindir / "mktemp").chmod(0o755)
    services = yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.weave.yml").read_text(encoding="utf-8"))
    (tmp_path / "services").write_text("\n".join(services["services"]) + "\n", encoding="utf-8")
    log = tmp_path / "docker.log"
    log.write_text("", encoding="utf-8")
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "PROJ": "weave-ziel", "PF": "label=com.docker.compose.project=weave-ziel", "CF": _CF,
        "COMPOSE_FILE": str(REPO_ROOT / "deploy" / "docker-compose.weave.yml"),  # exported by the operator
        "FAKE_LOG": str(log), "FAKE_FAIL": fail, "FAKE_SERVICES": str(tmp_path / "services"),
        "FAKE_ONEOFF": oneoff, "FAKE_STDIN": str(tmp_path / "stdin"),
    }
    subprocess.run(["bash", "-c", script], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    return [tuple(line.split("|", 2)) for line in log.read_text(encoding="utf-8").splitlines()]


def test_documented_compose_stop_is_one_project_down_without_classification(tmp_path):
    # A failed `docker inspect`
    # sent Postgres/Redis into the "remove" branch. The stop is now one
    # `docker compose -p <project> down` of the whole project -- no per-
    # container inspection, so no read error can select a container. Runs
    # the documented block with a docker stand-in, normally and with a
    # failing `down`.
    stop = _cutover_section()
    stop = stop[stop.index("2. **Die ganze Anwendung stoppen"):stop.index("Helm: **die ganze Anwendung")]
    script = _bash_block(stop)
    assert "inspect" not in script
    oneoff_ps = ("ps -aq --filter label=com.docker.compose.project=weave-ziel "
                 "--filter label=com.docker.compose.oneoff=True")
    for fail in ("", "compose .* down"):
        calls = _run_runbook(tmp_path, script, fail)
        argv = [c[2] for c in calls]
        destructive = [a for a in argv if not a.startswith(("ps ", "volume ls "))]
        # Exactly one destructive call: down of the named project, volumes kept.
        assert destructive == ["compose -p weave-ziel down -t 120"], argv
        cwd, compose_file, _ = next(c for c in calls if c[2] in destructive)
        assert compose_file == "unset" and Path(cwd) != REPO_ROOT and not any(Path(cwd).iterdir())
        assert not [a for a in argv if " -v" in a or "volume rm" in a or "--volumes" in a or "prune" in a]
        # Inventory and volume checks run against the same project label only.
        assert [a for a in argv if a.startswith("ps ")] == [oneoff_ps,
            "ps -a --filter label=com.docker.compose.project=weave-ziel --format "
            "{{.Label \"com.docker.compose.service\"}} {{.Names}}"]
        assert "volume ls --filter label=com.docker.compose.project=weave-ziel" in argv
    # `down` skips one-off containers of the
    # project (`docker compose run`). They are stopped and removed first,
    # selected by project and one-off label only; volumes stay.
    argv = [c[2] for c in _run_runbook(tmp_path, script, oneoff="run1 run2")]
    destructive = [a for a in argv if not a.startswith(("ps ", "volume ls "))]
    assert destructive == ["stop -t 120 run1", "rm run1", "stop -t 120 run2", "rm run2",
                           "compose -p weave-ziel down -t 120"], argv
    # A one-off that cannot be stopped: nothing is removed and `down` does not run.
    argv = [c[2] for c in _run_runbook(tmp_path, script, "^stop ", oneoff="run1")]
    assert [a for a in argv if not a.startswith(("ps ", "volume ls "))] == ["stop -t 120 run1"], argv
    # mktemp fails: no `down` in some other directory.
    calls = _run_runbook(tmp_path, script, mktemp_fails=True)
    assert not [c for c in calls if " down" in c[2]], calls
    out = subprocess.run(["bash", "-c", script], cwd=REPO_ROOT, capture_output=True, text=True, env={
        "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "TMPDIR": str(tmp_path), "PROJ": "weave-ziel",
        "PF": "label=com.docker.compose.project=weave-ziel", "FAKE_LOG": str(tmp_path / "x.log"),
        "FAKE_FAIL": "compose .* down", "FAKE_SERVICES": str(tmp_path / "services")})
    assert "FEHLER: down -- nicht weiter" in out.stdout
    assert "keine Zeile, sonst nicht weiter" in script
    # Without a project name nothing runs at all.
    calls = _run_runbook(tmp_path, "unset PROJ PF\n" + script)
    assert calls == []


def test_documented_compose_start_brings_up_only_the_fixed_standard_services(tmp_path):
    # Step 5 took every service of base file and
    # overrides, so a client the operator had blocked in step 1 came back
    # before the acceptance. Step 5 now starts the data stores (and checks
    # Redis) first, then exactly the fixed standard application services of
    # the base file -- no service list derived from `config --services`.
    section = _cutover_section()
    start = section[section.index("5. **Alle betroffenen Dienste"):section.index("6. **Verteilung")]
    assert "config --services" not in start and "xargs" not in start.split("# Helm:")[0]
    rds = _bash_block(section[section.index("**Voraussetzung Redis-Persistenz"):], until="RDS   #")  # definition only
    stores = _bash_block(start)
    apps = _bash_block(start[start.index("**genau die Standard-Anwendungsdienste**"):], until="# Helm:")
    compose = yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.weave.yml").read_text(encoding="utf-8"))
    services = set(compose["services"])
    callers = {"weave-api", "weave-ingest-backend"}
    base = "compose -p weave-ziel --env-file deploy/.env"
    # Override with an extra internal client: the start never names it.
    (tmp_path / "services").write_text("\n".join([*services, "betriebsclient"]) + "\n", encoding="utf-8")
    calls = _run_runbook(tmp_path, rds + "\n" + stores)
    assert all(c[1] == _CF for c in calls if c[2].startswith("compose ")), calls
    argv = [c[2] for c in calls]
    assert [a for a in argv if " up " in a] == [f"{base} up -d --wait --no-deps postgres redis"]
    assert argv[-1] == "exec -i redis1 redis-cli"  # Redis contents checked before any application starts
    # Data stores fail to come up: no Redis check output to accept.
    argv = [c[2] for c in _run_runbook(tmp_path, rds + "\n" + stores, "up -d --wait")]
    assert not [a for a in argv if a.startswith("exec ")]
    gate = " ".join(start.split())
    assert "jede vor dem Schnitt notierte `dbN`-Zeile" in gate and "Kein Anwendungsdienst startet" in gate
    calls = _run_runbook(tmp_path, apps)
    assert all(c[1] == _CF for c in calls if c[2].startswith("compose ")), calls
    ups = [c[2] for c in calls if " up " in c[2]]
    assert len(ups) == 1 and ups[0].startswith(f"{base} up -d --force-recreate --no-deps ")
    started = ups[0].split("--force-recreate --no-deps ", 1)[1].split()
    # 13 since P3-21 (weave-ingest-worker-io).
    assert set(started) == services - {"postgres", "redis"} - callers and len(started) == 13
    assert "betriebsclient" not in started and "weave-retrieval" in started
    # Every docker call of steps 2-8 is bound to the target project.
    for step in ("2. **Die ganze", "5. **Alle betroffenen", "6. **Verteilung", "7. **Token"):
        part = section[section.index(step):]
        block = _bash_block(part, until="# Helm")
        if step.startswith("7."):
            # Run each command with fake container IDs returned ONLY by the
            # target project's service filters. Both sides of each pipe matter.
            calls = _run_runbook(tmp_path, "KEYCHECK=probe\n" + block)
            selectors = [args for _, _, args in calls if args.startswith("ps ")]
            prefix = "ps -q --filter label=com.docker.compose.project=weave-ziel --filter label=com.docker.compose.service="
            assert selectors == [prefix + service for service in ("weave-runtime", "weave-tools-backend", "weave-tools-mcp")]
            assert sorted(args for _, _, args in calls if not args.startswith("ps ")) == sorted([
                "exec runtime1 python -c probe mint", "exec -i tools1 python -c probe rest",
                "exec runtime1 python -c probe mint", "exec -i mcp1 python -c probe mcp",
            ])
            continue
        for line in block.splitlines():
            if line.strip().startswith("docker ") or "docker compose" in line:
                # "$c": a container of a `for c in $(docker ps --filter "${PF:?}" ...)` loop
                bound = '"$c"' in line and 'for c in $(docker ps -aq --filter "${PF:?}"' in block
                assert "PROJ:?" in line or "PF:?" in line or "$(" in line or bound, line
    # Step 8 restarts the two callers with the same recorded config files.
    reopen = " ".join(section[section.index("8. **Erst nach"):].split())
    assert 'COMPOSE_FILE="${CF:?}" docker compose -p "${PROJ:?}" --env-file deploy/.env up -d --no-deps' in reopen


def test_documented_redis_aof_is_a_precondition_checked_without_exposing_the_password(tmp_path):
    # An RDB-only Redis volume starts empty under
    # the AOF configuration. The cutover does not begin unless the running
    # Redis reports AOF (existing AV-02 procedure otherwise); the same check
    # runs after the data stores start. The password goes via stdin only.
    section = _cutover_section()
    pre = section[section.index("**Voraussetzung Redis-Persistenz"):section.index("1. **Verkehr sperren")]
    flat = " ".join(pre.split())
    assert "beginnt der Schnitt **nicht**" in flat and "AV-02" in flat and "deploy/README.md" in flat
    for line in ("aof_enabled:1", "aof_rewrite_in_progress:0", "aof_last_bgrewrite_status:ok", "aof_last_write_status:ok"):
        assert line in flat
    assert pre.index("**Voraussetzung Redis-Persistenz") < section.index("1. **Verkehr sperren") \
        < section.index("2. **Die ganze Anwendung stoppen")
    rds = _bash_block(pre, until="# Helm")
    cwd = tmp_path / "checkout"
    (cwd / "deploy").mkdir(parents=True)
    (cwd / "deploy" / ".env").write_text("REDIS_PASSWORD=redis-pw-sentinel-123\n", encoding="utf-8")
    calls = _run_runbook(tmp_path, rds, cwd=cwd)
    argv = [c[2] for c in calls]
    assert argv[-1] == "exec -i redis1 redis-cli", argv
    assert not [a for a in argv if "redis-pw-sentinel" in a]
    assert (tmp_path / "stdin").read_text() == "AUTH redis-pw-sentinel-123\nINFO persistence\nINFO keyspace\n"
    out = subprocess.run(["bash", "-c", rds], cwd=cwd, capture_output=True, text=True, env={
        "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "PF": "label=com.docker.compose.project=weave-ziel",
        "FAKE_LOG": str(tmp_path / "x.log"), "FAKE_STDIN": str(tmp_path / "stdin")}).stdout
    assert out == "aof_enabled:1\naof_last_write_status:ok\ndb0:keys=3,expires=0\n"


def test_documented_failed_acceptance_has_no_code_rollback():
    # Shell exports of WEAVE_*_TAG could
    # replace the rollback digests set in weave.yaml. The first key-separation cutover
    # has no code rollback at all, so no step selects an earlier image: a
    # failed acceptance keeps the application stopped and traffic blocked,
    # keeps both new keys unless disclosure is suspected, and restarts only
    # the corrected version from step 2 with full checks. Same for Helm.
    section = _cutover_section()
    failed = section[section.index("**Fehlgeschlagene Abnahme"):section.index("> Stand: Teil 1")]
    failed = " ".join(failed.split())
    assert "keinen Rollback auf eine frühere Version, weder automatisch noch von Hand" in failed
    assert "(Compose und Helm)" in failed and "Jede frühere Version hat einen verwundbaren Verifizierer" in failed
    assert "Der reguläre Verkehr bleibt gesperrt" in failed
    assert "Die Anwendung bleibt gestoppt" in failed
    assert "Beide neuen Schlüssel bleiben gültig, solange kein Verdacht" in failed
    assert "korrigierten Version ab Schritt 2 erneut" in failed and "Schritt 6 und 7 vollständig" in failed
    assert "Version von vor der Schlüsseltrennung oder eine frühere Version gestartet" in failed
    # No image selection for a previous version anywhere in the cutover.
    for marker in ("image.tag", "@sha256:", "Rollback-Ziel"):
        assert marker not in section, marker
    assert not re.search(r"WEAVE_[A-Z_]*TAG", section)
    commands = [line.strip() for line in section.splitlines() if line.strip().startswith(("helm ", "docker "))]
    assert not [c for c in commands if c.startswith("helm rollback")]


@needs_helm
def test_helm_keeps_the_bot_pvc_when_runtime_is_off(tmp_path):
    # The bot roster's PVC is decoupled from runtime.enabled, so no
    # values change around a stop or a release deletes persistent data.
    values = {
        "secrets": {"create": True, "values": {"POSTGRES_PASSWORD": "x"}},
        "runtime": {"enabled": False, "botsPersistence": {"enabled": True}},
        "toolsBackend": {"enabled": False},
    }
    result = _helm(tmp_path, values)
    assert result.returncode == 0, result.stderr[-800:]
    components = {
        (d["kind"], d["metadata"].get("labels", {}).get("app.kubernetes.io/component"))
        for d in yaml.safe_load_all(result.stdout) if d
    }
    assert {c for c in components if c[1] in ("runtime", "tools-backend", "tools-mcp")} == {
        ("PersistentVolumeClaim", "runtime")
    }
    assert _signing_key_exposure(result.stdout) == {}
