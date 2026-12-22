#!/usr/bin/env python3
"""Render and validate the Weave platform's declarative configuration.

Reads weave.yaml (see that file's own header for the full schema) and
supports three subcommands:

    weave_config.py render
        Writes deploy/.env for the docker-compose stack, plus the two fixed
        signing keys read from WEAVE_DELEGATION_SECRET and
        WEAVE_N8N_WEBHOOK_SECRET (never from weave.yaml). Every value marked
        `secret: true` in weave.yaml is read from an OS environment variable
        at render time -- never written into weave.yaml itself. Every value
        shared across services is computed exactly once and mirrored into
        every distinct variable name that needs it.

    weave_config.py check
        Validates an existing rendered configuration (deploy/.env by
        default) for the contradictions docs/betrieb.md section 4-7
        describes: shared values that have drifted, required values that
        are missing, SEARCH_TOP_K exceeding RERANKER_MAX_DOCUMENTS, an
        EMBEDDING_DIMENSION that does not match a known embedding model, a
        CORS_ORIGINS that names a different port than the one the Ingest
        frontend is actually published on, a half-configured federated
        login (the four settings across three services that have to agree
        before anyone can sign in to the chat with their Ingest account),
        an S3 Vectors index (ADR-0010) that Retrieval queries while
        Knowledge does not write it, or that lacks its bucket, its region
        (Compose) or half of a static key pair, Retrieval's S3 Vectors
        limits out of range (validated on every backend), and a deploy/.env
        that no longer matches weave.yaml -- values added by hand, or values
        declared since the last render.
        It also checks the two fixed signing keys in that one file
        (`--keys-only`: only those, without weave.yaml; with --service-env:
        not at all -- developer operation, docs/betrieb.md 9.0).
        Exits non-zero on any finding. Output rule: no
        message of any subcommand prints a value or a freely entered name --
        only fixed text, code constants, paths, line numbers and short
        fingerprints -- so the output is safe to paste into a chat or a
        ticket, even when a key sits in the wrong field.

    weave_config.py helm-values
        Writes deploy/charts/weave/values.generated.yaml -- the same
        declarations, shaped for the Helm chart instead of an .env file.
        The chart is the SECOND consumer of weave.yaml, not a second
        configuration: `config.<service>` holds every non-secret setting,
        serialized exactly as `render` writes it, and `secrets.<service>`
        holds only the NAMES of that service's secrets. A secret's value is
        never written here -- not even as a placeholder; in a cluster it
        comes from a Secret the chart only references by name.

Only the standard library plus PyYAML -- no dependency on any of the nine
services this configures.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "weave.yaml"
DEFAULT_ENV_FILE = REPO_ROOT / "deploy" / ".env"

# Embedding models with a publicly documented, fixed vector width. Used only
# by `check`'s EMBEDDING_DIMENSION validation -- a model absent from this map
# (including the 'fake-embed' default, whose dimension is arbitrary by
# design) is simply not checked, never flagged as wrong.
KNOWN_EMBEDDING_DIMENSIONS: dict[str, int] = {
    "intfloat/multilingual-e5-small": 384,
    "intfloat/multilingual-e5-base": 768,
    "intfloat/multilingual-e5-large": 1024,
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
    "text-embedding-ada-002": 1536,
}


# Hosts for which `check` treats a CORS origin as "this machine" -- see the
# CORS_ORIGINS/FRONTEND_PORT check below.
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")

# Signing key separation (contracts/n8n-flow.md, docs/betrieb.md 9.0). Both
# keys are FIXED, not part of weave.yaml:
# fixed names, read by `render` from exactly these environment variables,
# written as two fixed lines into deploy/.env, handed by the Compose file
# (`:?`) and the chart (fixed secretKeyRef) to fixed recipients only --
# weave-runtime both, weave-tools(-mcp) the delegation key, n8n and its
# runners the webhook key outside this tool. weave.yaml must not name them.
DELEGATION_SECRET_VAR = "WEAVE_DELEGATION_SECRET"
WEBHOOK_SECRET_VAR = "WEAVE_N8N_WEBHOOK_SECRET"
SIGNING_KEY_VARS = (DELEGATION_SECRET_VAR, WEBHOOK_SECRET_VAR)

# Accepted VECTOR_BACKEND values -- the same tuple Weave-Knowledge and
# Weave-Retrieval validate at startup (app/core/config.py, ADR-0010).
VECTOR_BACKENDS = ("pgvector", "s3vectors")


def _split_origin(origin: str) -> tuple[str, str]:
    """Split an origin into (host, port); port is '' when none is given."""
    netloc = origin.split("://", 1)[-1].split("/", 1)[0]
    host, sep, port = netloc.rpartition(":")
    if not sep or (host.startswith("[") and not host.endswith("]")):
        return netloc, ""
    return host, port


class ConfigError(Exception):
    """Raised for a problem in weave.yaml itself (not a check finding). The
    message is fixed text plus a line number of weave.yaml -- never a name
    or value from the file (any of them may be a key pasted into the wrong
    place)."""


# Names in weave.yaml (the grammar decides whether a
# name is valid, it is no proof that a string holds no secret -- so names
# are never printed either). In this grammar every spelling of a signing key
# name that a consumer might read as the key is the constant itself.
_VAR_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]*")
_SERVICE_NAME_RE = re.compile(r"[a-z][a-z0-9-]*")


@dataclass
class Item:
    """One resolvable setting: either a shared value (with `targets`) or a
    single service's own setting (`targets` has exactly one entry, filled in
    by the caller from the service/key it was read from)."""

    key: str
    secret: bool
    required: bool
    value_type: str
    targets: list[tuple[str, str]]  # (service, rendered_var_name)
    literal: Any = None  # only for secret: false
    env_var: str | None = None  # only for secret: true
    comment: str = ""
    manual_targets: list[str] = field(default_factory=list)
    line: int = 0  # line of the entry in weave.yaml -- what diagnostics name

    @property
    def is_shared(self) -> bool:
        return len(self.targets) > 1 or len({t[1] for t in self.targets}) > 1


def _check_name(name: Any, pattern: re.Pattern[str], line: int) -> None:
    if not (isinstance(name, str) and pattern.fullmatch(name)):
        allowed = "A-Z, 0-9, _" if pattern is _VAR_NAME_RE else "a-z, 0-9, -"
        raise ConfigError(f"Zeile {line}: ungueltiger Name (erlaubt: {allowed}, Buchstabe am Anfang)")
    if name in SIGNING_KEY_VARS:
        raise ConfigError(
            f"Zeile {line}: {name} ist reserviert -- die Signaturschluessel sind fest und stehen nicht in "
            f"weave.yaml (docs/betrieb.md 9.0)"
        )


def _parse_item(key: str, raw: Any, default_target: tuple[str, str] | None, line: int) -> Item:
    _check_name(key, _VAR_NAME_RE, line)
    if not isinstance(raw, dict):
        raise ConfigError(f"Zeile {line}: Eintrag ist keine Abbildung")
    secret = bool(raw.get("secret", False))
    required = bool(raw.get("required", False))
    value_type = raw.get("type", "string")
    comment = raw.get("comment", "") or ""
    manual_targets = raw.get("manual_targets", []) or []

    if "targets" in raw:
        try:
            targets = [(t["service"], t["var"]) for t in raw["targets"]]
        except (KeyError, TypeError):
            raise ConfigError(f"Zeile {line}: targets braucht je Ziel 'service' und 'var'") from None
    elif default_target is not None:
        targets = [default_target]
    else:
        raise ConfigError(f"Zeile {line}: weder 'targets' noch ein Standardziel")
    for service, var in targets:
        _check_name(service, _SERVICE_NAME_RE, line)
        _check_name(var, _VAR_NAME_RE, line)

    if secret:
        env_var = raw.get("env_var")
        if not env_var:
            raise ConfigError(f"Zeile {line}: ein Geheimnis braucht 'env_var'")
        _check_name(env_var, _VAR_NAME_RE, line)
        return Item(
            key=key, secret=True, required=required, value_type=value_type,
            targets=targets, env_var=env_var, comment=comment,
            manual_targets=manual_targets, line=line,
        )

    if "value" not in raw:
        raise ConfigError(f"Zeile {line}: ein nicht geheimer Eintrag braucht 'value'")
    return Item(
        key=key, secret=False, required=required, value_type=value_type,
        targets=targets, literal=raw["value"], comment=comment,
        manual_targets=manual_targets, line=line,
    )


def _key_lines(node: Any, path: tuple = (), out: dict | None = None) -> dict[tuple, int]:
    """Line (1-based) of every mapping key in the composed YAML tree, by key
    path -- the positions diagnostics name instead of the names."""
    out = {} if out is None else out
    if isinstance(node, yaml.MappingNode):
        for key_node, value_node in node.value:
            sub = path + (key_node.value if isinstance(key_node, yaml.ScalarNode) else None,)
            out[sub] = key_node.start_mark.line + 1
            _key_lines(value_node, sub, out)
    return out


def load_items(config_path: Path) -> list[Item]:
    """Parse weave.yaml into a flat list of Items (shared + per-service)."""
    try:
        text = config_path.read_text(encoding="utf-8")
        lines = _key_lines(yaml.compose(text, Loader=yaml.SafeLoader))
        doc = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        # The parser's own message quotes the offending input: line only.
        mark = getattr(exc, "problem_mark", None)
        raise ConfigError(f"kein gueltiges YAML (Zeile {mark.line + 1})" if mark else "kein gueltiges YAML") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"nicht lesbar ({type(exc).__name__})") from None
    except Exception as exc:
        # The constructor raises outside yaml.YAMLError for a tagged scalar
        # it cannot convert (ValueError for `!!int abc`, KeyError for
        # `!!bool abc`, ...), quoting the scalar:
        # whatever it raises, type only.
        raise ConfigError(f"kein gueltiges YAML (Wert passt nicht zu seinem Tag: {type(exc).__name__})") from None

    def line(*path: Any) -> int:
        return lines.get(path, 0)

    if not isinstance(doc, dict):
        raise ConfigError("Zeile 1: die Datei ist keine Abbildung")
    def mapping(value: Any, *path: Any) -> dict:
        if not isinstance(value or {}, dict):
            raise ConfigError(f"Zeile {line(*path)}: Block ist keine Abbildung")
        return value or {}

    items: list[Item] = []
    for key, raw in mapping(doc.get("shared"), "shared").items():
        items.append(_parse_item(key, raw, None, line("shared", key)))

    for service, block in mapping(doc.get("services"), "services").items():
        _check_name(service, _SERVICE_NAME_RE, line("services", service))
        settings = mapping(block, "services", service).get("settings")
        for key, raw in mapping(settings, "services", service, "settings").items():
            items.append(_parse_item(key, raw, (service, key), line("services", service, "settings", key)))

    return items


def serialize(value: Any, value_type: str) -> str:
    """Turn a resolved Python value into the exact string an .env file (and
    therefore docker compose's variable substitution) should carry."""
    if value_type == "json_list":
        if isinstance(value, str):
            # A raw override string, e.g. from os.environ. Validate it: a
            # shell that sourced a previous .env strips the quotes, turning
            # ["http://x"] into [http://x] -- which is not JSON, and which
            # pydantic-settings rejects at container start with a stack
            # trace that names the field but not the cause. Failing here
            # says what actually happened.
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f'Override ist kein gueltiges JSON. '
                    f'Eine Liste muss als JSON-Array mit Anfuehrungszeichen '
                    f'geschrieben werden, z.B. \'["http://localhost:3000"]\'. '
                    f'(Tipp: beim Uebernehmen aus einer .env entfernt die '
                    f'Shell die Anfuehrungszeichen.)'
                ) from exc
            if not isinstance(parsed, list):
                raise ValueError("Override muss ein JSON-Array sein.")
            return value
        return json.dumps(value, separators=(",", ":"))
    if value_type == "bool":
        if isinstance(value, str):
            if value.lower() not in {"true", "false", "1", "0", "yes", "no", "on", "off", "y", "n", "t", "f"}:
                raise ValueError("Ungueltiger boolescher Wert.")
            return value
        return "true" if value else "false"
    if value_type == "int" and not re.fullmatch(r"[+-]?[0-9]+", str(value)):
        raise ValueError("Eine Ganzzahl wird erwartet.")
    if value_type == "float":
        try:
            finite = math.isfinite(float(value))
        except (TypeError, ValueError):
            finite = False
        if not finite:
            raise ValueError("Eine endliche Zahl wird erwartet.")
    return str(value)


# Per run: fingerprints compare values within one output, but a pasted
# output is no unsalted hash to brute-force a short value from.
_FINGERPRINT_KEY = secrets.token_bytes(32)


def fingerprint(value: str) -> str:
    if not value:
        return "(leer)"
    return "fp:" + hmac.new(_FINGERPRINT_KEY, value.encode("utf-8"), hashlib.sha256).hexdigest()[:12]


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------

def resolve_for_render(item: Item, environ: Mapping[str, str]) -> tuple[str, bool]:
    """Resolve one Item's value for `render`.

    Returns (serialized_value, required_secret_missing).
    """
    if item.secret:
        raw = environ.get(item.env_var, "")
        return raw, not raw and item.required

    # Non-secret: the literal default from weave.yaml, unless an operator
    # exported an environment variable matching the RENDERED variable name
    # (the first target's var name) to override it for this machine.
    override_name = item.targets[0][1]
    if override_name in environ:
        return serialize(environ[override_name], item.value_type), False
    return serialize(item.literal, item.value_type), False


# docker compose reads deploy/.env with interpolation: an unquoted value
# with `$` is expanded, ` #` starts a comment, and a leading quote changes
# how the rest is read. Such a value is refused, never written altered.
_UNSAFE_ENV_VALUE_RE = re.compile(r"[$\0]|\s#|^[\"'`]")


def _write_atomic(path: Path, text: str) -> None:
    """Replace `path` with `text` only once all of it is written: a failed
    write leaves the previous file byte for byte."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent, text=True)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as temp_file:
            temp_file.write(text)
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def render(config_path: Path, out_path: Path, environ: Mapping[str, str] | None = None) -> int:
    environ = os.environ if environ is None else environ
    try:
        items = load_items(config_path)
    except ConfigError as exc:
        print(f"Fehler in {config_path}: {exc}", file=sys.stderr)
        return 2

    rendered: dict[str, str] = {}
    item_values: list[tuple[Item, str]] = []
    missing: set[int] = set()
    collisions: set[int] = set()
    unsafe: set[int] = set()
    overridden: set[int] = set()

    for item in items:
        try:
            value, item_missing = resolve_for_render(item, environ)
        except ValueError as exc:
            print(f"Fehler in {config_path}:{item.line}: {exc}", file=sys.stderr)
            return 2
        if not item.secret and item.targets[0][1] in environ:
            overridden.add(item.line)
        if item_missing:
            missing.add(item.line)
        item_values.append((item, value))
        if _UNSAFE_ENV_VALUE_RE.search(value):
            unsafe.add(item.line)
        for _service, var in item.targets:
            if var in rendered and rendered[var] != value:
                collisions.add(item.line)
            rendered[var] = value

    # Both keys from their fixed environment variables, as they are --
    # render never generates, rotates or keeps a key.
    keys = {var: environ.get(var, "") for var in SIGNING_KEY_VARS}
    if missing or not all(keys.values()):
        print("Fehlende Pflicht-Geheimnisse -- vor dem Rendern in der Umgebung setzen:", file=sys.stderr)
        for var in SIGNING_KEY_VARS:
            if not keys[var]:
                print(f"  export {var}=...", file=sys.stderr)
        for line in sorted(missing):
            print(f"  {config_path}:{line}: die env_var dieses Eintrags", file=sys.stderr)
        return 1

    if collisions:
        print("Widerspruechliche Werte in weave.yaml selbst (gleiches Ziel, anderer Wert):", file=sys.stderr)
        for line in sorted(collisions):
            print(f"  {config_path}:{line}", file=sys.stderr)
        return 2

    if unsafe:
        print(
            "Nicht geschrieben -- Wert mit '$', NUL, ' #' oder fuehrendem Anfuehrungszeichen "
            "(docker compose wuerde ihn anders lesen):",
            file=sys.stderr,
        )
        for line in sorted(unsafe):
            print(f"  {config_path}:{line}", file=sys.stderr)
        return 1  # same exit as the re-read refusal below: the value breaks the form

    reused = reused_secret_values(item_values)
    if reused:
        print(
            "Nicht geschrieben -- derselbe Wert fuer verschiedene Geheimnisse (je "
            "Vertrauenszweck ein eigener Wert, z.B. `openssl rand -hex 32` je env_var):",
            file=sys.stderr,
        )
        for lines, fp in reused:
            print(f"  {', '.join(f'{config_path}:{line}' for line in lines)} = {fp}", file=sys.stderr)
        return 1

    lines = [
        RENDER_HEADER,
        "# DO NOT EDIT BY HAND -- edit weave.yaml and re-render instead.",
        "# DO NOT COMMIT -- this file carries real secrets (see .gitignore).",
        "",
    ]
    lines += [f"{var}={rendered[var]}" for var in sorted(rendered)]
    lines += [
        "",
        "# Signaturschluessel (docs/betrieb.md 9.0): fest, nicht aus weave.yaml. weave-runtime liest",
        "# beide, weave-tools und weave-tools-mcp nur den Delegationsschluessel.",
        *(f"{var}={keys[var]}" for var in SIGNING_KEY_VARS),
        "",
    ]
    text = "\n".join(lines)

    # Only generated, separate keys, in the one form every consumer reads
    # alike, and no key value under any other name.
    key_problems = key_pair_problems(keys)
    # One variable, one line: a value with a line break would turn into
    # definitions of its own for every reader of the file.
    key_problems += [
        f"{out_path}:{lineno}: der Wert enthaelt einen Zeilenumbruch -- in einer .env nicht darstellbar"
        for lineno, line in enumerate(lines, start=1)
        if any(brk in line for brk in ("\n", *_FOREIGN_LINE_BREAKS))
    ]
    if not key_problems:
        # Whatever the format of the other values (only once both keys are
        # valid -- an invalid key is refused anyway).
        key_problems = key_value_elsewhere(text, {var: {value} for var, value in keys.items()}, out_path)
        # The shell render runs in is what docker compose interpolates as
        # well: another export carrying a key value would reach a service
        # under its own name (same rule as check).
        carriers = sum(
            1 for name, value in environ.items()
            if name not in SIGNING_KEY_VARS and any(keys[var] in value for var in SIGNING_KEY_VARS)
        )
        if carriers:
            key_problems.append(
                f"Die Umgebung exportiert {carriers} weitere Variable(n) mit einem Schluesselwert -- docker compose "
                f"reichte ihn unter deren Namen weiter. Finden: `env | grep -F -e \"${DELEGATION_SECRET_VAR}\" "
                f"-e \"${WEBHOOK_SECRET_VAR}\"`, dann `unset`."
            )
    if not key_problems:
        # Check the bytes about to be published, not the values
        # in memory -- another value starting with a quote would change what
        # every reader takes from the key lines.
        written, key_problems = key_lines_from_text(text, out_path)
        if not key_problems and written != keys:
            key_problems = [f"{out_path}: die geschriebenen Schluesselzeilen ergaeben andere Werte"]
    if key_problems:
        print("Nicht geschrieben -- die .env waere ungueltig (Signaturschluessel, docs/betrieb.md 9.0):", file=sys.stderr)
        for problem in key_problems:
            print(f"  {problem}", file=sys.stderr)
        return 1

    _write_atomic(out_path, text)

    print(f"Geschrieben: {out_path} ({len(rendered) + len(keys)} Variablen).")
    if overridden:
        print("\nAus der Umgebung statt aus weave.yaml uebernommen (Override):")
        for line in sorted(overridden):
            print(f"  {config_path}:{line}")
    manual = sorted({item.line for item in items if item.manual_targets})
    if manual:
        print("\nManuelle Nacharbeit noetig (nicht per .env abbildbar), siehe manual_targets in:")
        for line in manual:
            print(f"  {config_path}:{line}")
    return 0


# ---------------------------------------------------------------------------
# Signing key separation: the keys in the one file they come from
# ---------------------------------------------------------------------------
#
# Hard cutover (docs/betrieb.md 9.0): the
# operator generates both keys by hand and replaces every old value. This
# tool neither generates, rotates nor remembers keys -- it only refuses a
# configuration that is invalid NOW. Supported production paths:
# deploy/.env for Compose, the chart values (checked by the
# chart), and the complete source file of an existingSecret. Services run
# on their own with their own .env files are developer operation.
#
# Output rule: every message is fixed text plus code
# constants, the path given on the command line, line numbers and
# fingerprints. A value or a name read from a file or the environment is
# never printed.

# The only form in which a key may appear: docker compose (.env / --env-file),
# python-dotenv (pydantic-settings in Runtime and Tools), `kubectl create
# secret --from-env-file` and a POSIX shell all read such a value
# identically. Whitespace, quotes, '#', '$', '\' and the like make at least
# one of them read a different value.
_KEY_VALUE_RE = re.compile(r"[A-Za-z0-9_\-+/=.:,@%]+")
# `secrets.token_urlsafe(48)` gives 64 characters; anything shorter than this
# is a hand-made value, not a generated key.
MIN_KEY_LENGTH = 32
# Secrets issued by a third party: no length rule of ours (check 7a).
EXTERNAL_SECRETS = frozenset({
    "EMBEDDING_API_KEY", "RERANK_API_KEY", "S3VECTORS_SECRET_ACCESS_KEY", "S3_SECRET_ACCESS_KEY",
    "LLM_API_KEY", "OIDC_CLIENT_SECRET", "BOOTSTRAP_ADMIN_PASSWORD", "OTEL_EXPORTER_OTLP_HEADERS",
})
# Placeholders of the .env.example files besides the key markers below.
_SECRET_PLACEHOLDER_MARKERS = ("generate-me", "replace-me", "insecure")
_PLACEHOLDER_MARKERS = ("changeme", "change-me", "change_me", "placeholder", "example")
_KEY_LINE_HINT = (
    "erlaubt ist nur `NAME=wert` am Zeilenanfang, einmal je Datei, in Grossbuchstaben, ohne "
    "Leerzeichen, Anfuehrungszeichen, '#', '$' oder '\\'"
)
# Any spelling of a key name anywhere in a line: pydantic-settings matches
# setting names case-insensitively and python-dotenv also accepts a quoted
# name ('NAME'=v); docker compose does neither.
_KEY_MENTION_RE = re.compile(
    rf"(?<![A-Za-z0-9_])({DELEGATION_SECRET_VAR}|{WEBHOOK_SECRET_VAR})(?![A-Za-z0-9_])", re.IGNORECASE
)
# Matched spelling -> constant. Lower-cased like pydantic-settings: upper()
# would miss variants such as U+212A KELVIN SIGN, which lower-cases to "k".
_KEY_BY_LOWER = {var.lower(): var for var in SIGNING_KEY_VARS}
# Line breaks python-dotenv (\r) or str.splitlines() honour and docker
# compose and kubectl do not: they would let one reader see a definition
# the other does not.
_FOREIGN_LINE_BREAKS = ("\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
# The supported form of a file the keys are read from: every
# line -- split on '\n' only -- is empty, a comment with '#' in column 0, or
# `NAME=value` with NAME at column 0 and a value that does not start with a
# quote or whitespace. In this form a value can never continue on the next
# line, so docker compose, python-dotenv and `kubectl create secret
# --from-env-file` all read every line as a binding of its own. Anything else
# is not interpreted but refused as not verifiable -- this tool does not try
# to be a second dotenv parser.
_PLAIN_LINE_RE = re.compile(r"(?:#.*|[A-Za-z_][A-Za-z0-9_]*=(?:[^\"'\s].*)?)?")
_PLAIN_FORM_HINT = (
    "unterstuetzt ist nur: leere Zeile, Kommentar mit '#' in Spalte 1, oder NAME=wert ab Spalte 1, "
    "der Wert ohne fuehrendes Anfuehrungszeichen oder Leerzeichen und einzeilig"
)


def reused_secret_values(values: list[tuple[Item, str]]) -> list[tuple[list[int], str]]:
    """One value, one trust purpose. Groups the non-empty values of
    secret entries and returns, per value used by two or more DIFFERENT
    entries, (their weave.yaml lines, fingerprint). Values only third
    parties issue (EXTERNAL_SECRETS, e.g. one provider key for embedding
    and reranking) may coincide among themselves. Never names the value."""
    groups: dict[str, dict[int, Item]] = {}
    for item, value in values:
        if item.secret and value:
            groups.setdefault(value, {})[item.line] = item
    return [
        (sorted(by_line), fingerprint(value))
        for value, by_line in groups.items()
        if len(by_line) > 1 and any(item.key not in EXTERNAL_SECRETS for item in by_line.values())
    ]


def key_value_problem(var: str, value: str) -> str | None:
    """Why `value` is no acceptable key for `var`; None if it is. Never
    names the value."""
    if not value.strip():
        return f"{var} ist leer"
    if not _KEY_VALUE_RE.fullmatch(value):
        return (
            f"{var} enthaelt Zeichen, die nicht jede Konfigurationsquelle gleich liest "
            f"(Leerzeichen, Anfuehrungszeichen, '#', '$', '\\', ...)"
        )
    if len(value) < MIN_KEY_LENGTH:
        return f"{var} ist kuerzer als {MIN_KEY_LENGTH} Zeichen -- kein erzeugter Schluessel"
    if any(marker in value.lower() for marker in _PLACEHOLDER_MARKERS):
        return f"{var} ist ein Platzhalter, kein erzeugter Schluessel"
    return None


def key_pair_problems(values: Mapping[str, str]) -> list[str]:
    """Problems of the signing keys in `values` (var -> value; absent vars are
    skipped): each must be a generated key, and the two must differ."""
    problems = [
        problem
        for var in SIGNING_KEY_VARS
        if var in values and (problem := key_value_problem(var, values[var]))
    ]
    if all(var in values for var in SIGNING_KEY_VARS) and keys_overlap(
        values[DELEGATION_SECRET_VAR], values[WEBHOOK_SECRET_VAR]
    ):
        problems.append(
            f"{WEBHOOK_SECRET_VAR} ist identisch mit {DELEGATION_SECRET_VAR} oder enthaelt ihn (bzw. umgekehrt) -- "
            f"jeder n8n-Flow koennte Delegationstoken ausstellen"
        )
    return problems


def keys_overlap(delegation: str, webhook: str) -> bool:
    """True if one key is (or contains) the other: whoever holds the webhook
    key would then hold the delegation key as well."""
    d, w = delegation.strip(), webhook.strip()
    return bool(d and w) and (d in w or w in d)


def _env_lines(text: str) -> list[str]:
    """Lines as docker compose and kubectl split them: on '\\n' only. Python's
    str.splitlines() also breaks on \\v, \\f, U+0085, U+2028 ... and would read
    a different value than the deployment does."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def key_value_elsewhere(text: str, keys: Mapping[str, set[str]], label: Path | str) -> list[str]:
    """Every line of `text` that carries a value of a signing key (var ->
    values) without being that key's own line: whoever reads
    that variable would hold the key, whatever its name or input source.
    Raw text, not parsed values, and whatever the format of the value: a
    copy reaches its reader verbatim."""
    return [
        f"{label}:{lineno}: enthaelt den Wert von {var} unter anderem Namen -- jeder Leser dieser Zeile erhielte "
        f"den Schluessel (erlaubt nur als {var}=...)"
        for lineno, line in enumerate(_env_lines(text), start=1)
        for var, values in sorted(keys.items())
        if not line.startswith(f"{var}=") and any(value and value in line for value in values)
    ]


def key_lines_from_text(text: str, label: Path | str) -> tuple[dict[str, str], list[str]]:
    """The signing keys defined in `text` (var -> value; a var not defined is
    absent), plus every reason they cannot be trusted: the whole file must be
    in the plain-line form above, and each line naming a key must be its one
    canonical definition `NAME=value` (no case variant, no second definition,
    no key name inside another value). The caller must not trust the values
    while the list is non-empty; then they are empty too."""
    if any(brk in text for brk in _FOREIGN_LINE_BREAKS):
        return {}, [
            f"{label}: enthaelt Zeilenumbrueche ausser \\n (\\r, \\v, \\f, U+2028, ...) -- nicht ueberpruefbar, "
            f"python-dotenv liest sie anders als compose"
        ]
    lines = _env_lines(text)
    unverifiable = [lineno for lineno, raw in enumerate(lines, start=1) if not _PLAIN_LINE_RE.fullmatch(raw)]
    if unverifiable:
        shown = ", ".join(str(n) for n in unverifiable[:10]) + (" ..." if len(unverifiable) > 10 else "")
        return {}, [
            f"{label}: Zeile {shown} nicht ueberpruefbar -- {_PLAIN_FORM_HINT}. Welchen Wert ein Leser fuer "
            f"{DELEGATION_SECRET_VAR}/{WEBHOOK_SECRET_VAR} aus der Datei nimmt, liesse sich sonst nicht sicher bestimmen"
        ]
    values: dict[str, str] = {}
    problems: list[str] = []
    seen: set[str] = set()
    for lineno, raw in enumerate(lines, start=1):
        match = None if raw.startswith("#") else _KEY_MENTION_RE.search(raw)
        if not match:
            continue
        name = _KEY_BY_LOWER.get(match.group(1).lower())
        if name is None:
            # A Unicode case variant (U+017F, U+0130 ...) that matches
            # case-insensitively but lower-cases to no constant: refused
            # by position, the spelling is content.
            problems.append(f"{label}:{lineno}: nennt einen Signaturschluessel-Namen in abweichender Schreibweise ({_KEY_LINE_HINT})")
            continue
        where = f"{label}:{lineno}: {name}"
        value = raw[len(name) + 1:]
        if name in seen:
            problems.append(f"{where} ist mehrfach definiert ({_KEY_LINE_HINT})")
        elif not raw.startswith(f"{name}=") or (value and not _KEY_VALUE_RE.fullmatch(value)):
            problems.append(f"{where}: Zeile nicht eindeutig ({_KEY_LINE_HINT})")
        else:
            values[name] = value
        seen.add(name)
    return ({}, problems) if problems else (values, problems)


def read_key_lines(env_path: Path) -> tuple[dict[str, str], list[str]]:
    """`key_lines_from_text` for the file at `env_path`, read bytewise (no
    newline translation: a \\r stays visible). A file that is missing or not
    UTF-8 is not verifiable."""
    try:
        text = env_path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {}, [f"{env_path}: nicht lesbar als UTF-8-Textdatei ({type(exc).__name__}) -- nicht ueberpruefbar"]
    return key_lines_from_text(text, env_path)


def key_file_findings(path: Path, environ: Mapping[str, str] | None = None) -> list[str]:
    """Signing key check of the one file both keys come from -- deploy/.env, or the
    complete source file of an existingSecret: supported file form, both
    keys present, generated and separate, no key value on any other line.
    With `environ` (the CLI passes the process environment), also what
    docker compose would take from this shell instead: a different export
    of a key, or another export carrying a key value."""
    environ = environ or {}
    values, problems = read_key_lines(path)
    if not problems:
        problems += [f"{path}: {var} fehlt" for var in SIGNING_KEY_VARS if var not in values]
        problems += [f"{path}: {problem}" for problem in key_pair_problems(values)]
    problems += [
        f"Die Umgebung exportiert {var} mit einem anderen Wert als {path} -- docker compose zieht ihn der "
        f"Datei vor. `unset {var}` bzw. CI-Variable ersetzen."
        for var in SIGNING_KEY_VARS
        if var in environ and var in values and environ[var] != values[var]
    ]
    if not problems:
        # Exclusivity, whatever the format of any other value. (Only once
        # both keys are valid -- an invalid key is refused anyway, and a
        # short one would match half the file.)
        text = path.read_bytes().decode("utf-8")
        problems += key_value_elsewhere(text, {var: {values[var]} for var in SIGNING_KEY_VARS}, path)
        carriers = sum(
            1 for name, value in environ.items()
            if name not in SIGNING_KEY_VARS and any(values[var] in value for var in SIGNING_KEY_VARS)
        )
        if carriers:
            problems.append(
                f"Die Umgebung exportiert {carriers} weitere Variable(n) mit einem Schluesselwert -- docker compose "
                f"reichte ihn unter deren Namen weiter. Finden: `env | grep -F -e \"${DELEGATION_SECRET_VAR}\" "
                f"-e \"${WEBHOOK_SECRET_VAR}\"`, dann `unset`."
            )
    return [f"Signaturschluessel: {problem}" for problem in problems]


# ---------------------------------------------------------------------------
# helm-values
# ---------------------------------------------------------------------------

DEFAULT_HELM_VALUES_FILE = (
    REPO_ROOT / "deploy" / "charts" / "weave" / "values.generated.yaml"
)

HELM_VALUES_HEADER = (
    "# Generated by scripts/weave_config.py helm-values from weave.yaml."
)

HELM_VALUES_PREAMBLE = """\
# DO NOT EDIT BY HAND -- edit weave.yaml and re-generate:
#
#     python scripts/weave_config.py helm-values \\
#         --out deploy/charts/weave/values.generated.yaml
#
# This is the SECOND consumer of weave.yaml, next to `render` (which writes
# deploy/.env for the compose stack). Both read the same declarations, so a
# setting exists in exactly one place: weave.yaml. Nothing below belongs in
# the chart's hand-maintained values.yaml.
#
# `config.<service>` carries every NON-secret setting, already serialized
# exactly as `render` would write it into the .env (json_list stays compact
# JSON, numbers and booleans stay strings) -- the chart quotes them straight
# into a container's env.
#
# `secrets.<service>` carries only the NAMES of that service's secret
# settings. No value, and no placeholder either: what a name resolves to is
# decided in the cluster, by the Secret named in secrets.existingSecret or
# built from secrets.values (see the chart's values.yaml).
#
# `sharedConfig` names the non-secret settings weave.yaml declares ONCE for
# several services (`targets`), as `<service>.<VAR>` per target. The chart
# refuses to render when an override gives them different values for
# enabled services -- e.g. WEAVE_API_PUBLIC_BASE_URL set for chat but not
# for api, which makes the two disagree on the session cookie's name.
#
# The values here are weave.yaml's own defaults. Unlike `render`, this
# command deliberately ignores environment variables that happen to match a
# rendered variable name: a generated chart values file must describe the
# platform, not the machine it was generated on.
#
# Pass this file alongside the chart's own values, e.g.
#
#     helm install weave deploy/charts/weave \\
#         -f deploy/charts/weave/values.generated.yaml
"""


def build_shared_config(items: list[Item]) -> dict[str, list[str]]:
    """{weave.yaml key: ["<service>.<VAR>", ...]} for every non-secret setting
    with more than one target -- what the chart's weave.requireSharedConfig
    compares. Secrets are left out: their values never reach the chart's
    values, and a shared secret resolves from one Secret key anyway."""
    return {
        item.key: sorted(f"{service}.{var}" for service, var in item.targets)
        for item in items
        if not item.secret and item.is_shared
    }


def build_helm_values(items: list[Item]) -> tuple[dict[str, dict[str, str]], dict[str, list[str]]]:
    """Split the parsed items into (config, secrets) as the chart wants them.

    config: {service: {VAR: serialized value}} -- non-secrets only.
    secrets: {service: [VAR, ...]} -- names only, sorted, no duplicates.

    A service that only ever appears as a secret target (redis) still gets an
    empty config block, so a template can index .Values.config.<service>
    without a nil check.
    """
    config: dict[str, dict[str, str]] = {}
    secrets: dict[str, set[str]] = {}

    for item in items:
        for service, var in item.targets:
            config.setdefault(service, {})
            secrets.setdefault(service, set())
            if item.secret:
                secrets[service].add(var)
            else:
                config[service][var] = serialize(item.literal, item.value_type)

    return config, {service: sorted(names) for service, names in secrets.items()}


def _yaml_scalar(value: str) -> str:
    """A double-quoted YAML scalar. JSON string syntax is a strict subset of
    YAML's double-quoted style, so json.dumps gets the escaping right for the
    values that actually occur here -- json_list values carry `"` themselves,
    which is exactly the case a naive f'"{value}"' would break."""
    return json.dumps(value)


def helm_values(config_path: Path, out_path: Path) -> int:
    try:
        items = load_items(config_path)
    except ConfigError as exc:
        print(f"Fehler in {config_path}: {exc}", file=sys.stderr)
        return 2

    config, secrets = build_helm_values(items)

    lines = [HELM_VALUES_HEADER, HELM_VALUES_PREAMBLE.rstrip("\n"), "", "config:"]
    for service in sorted(config):
        settings = config[service]
        if not settings:
            lines.append(f"  {service}: {{}}")
            continue
        lines.append(f"  {service}:")
        for var in sorted(settings):
            lines.append(f"    {var}: {_yaml_scalar(settings[var])}")

    lines.append("")
    lines.append("secrets:")
    for service in sorted(secrets):
        names = secrets[service]
        if not names:
            lines.append(f"  {service}: []")
            continue
        lines.append(f"  {service}:")
        for var in names:
            lines.append(f"    - {var}")
    lines.append("")
    lines.append("sharedConfig:")
    shared = build_shared_config(items)
    if not shared:
        lines[-1] = "sharedConfig: {}"
    for key in sorted(shared):
        lines.append(f"  {key}:")
        for target in shared[key]:
            lines.append(f"    - {target}")
    lines.append("")

    _write_atomic(out_path, "\n".join(lines))

    n_config = sum(len(v) for v in config.values())
    n_secrets = sum(len(v) for v in secrets.values())
    print(
        f"Geschrieben: {out_path} "
        f"({n_config} Konfigurationswerte, {n_secrets} Geheimnis-Namen, "
        f"{len(config)} Dienste)."
    )
    return 0

# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------

RENDER_HEADER = "# Generated by scripts/weave_config.py render from weave.yaml."


def _was_rendered(path: Path) -> bool:
    try:
        with path.open(encoding="utf-8") as f:
            return f.readline().rstrip("\n") == RENDER_HEADER
    except OSError:
        return False


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


@dataclass
class Finding:
    message: str
    # Signing key separation finding (deploy/.env).
    signing_key: bool = False


def check(
    config_path: Path,
    default_env_file: Path,
    service_env_overrides: dict[str, Path] | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[Finding]:
    """`environ`: the shell `check` runs in, compared for the signing keys
    (the CLI passes os.environ; None compares nothing). The signing keys are
    checked in `default_env_file` (deploy/.env) -- not with
    `service_env_overrides`: services run with their own .env files are
    developer operation.

    Output rule: no finding prints a
    value or a name read from weave.yaml, a checked file or the environment
    -- any of them may be a key in the wrong place. Findings name code
    constants, causes, fixed limits, the paths given on the command line,
    line numbers and fingerprints only."""
    service_env_overrides = service_env_overrides or {}
    items = load_items(config_path)

    file_cache: dict[Path, dict[str, str]] = {}

    def values_for(path: Path) -> dict[str, str]:
        if path not in file_cache:
            file_cache[path] = parse_env_file(path)
        return file_cache[path]

    def env_line(path: Path, var: str) -> str:
        """`path:line` of `var` in an env file -- the position, not the name."""
        if path.exists():
            for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if not raw.strip().startswith("#") and raw.strip().partition("=")[0].strip() == var:
                    return f"{path}:{lineno}"
        return f"{path} (nicht gesetzt)"

    def lookup(service: str, var: str) -> str | None:
        path = service_env_overrides.get(service, default_env_file)
        return values_for(path).get(var)

    def source_label(service: str, var: str) -> str:
        path = service_env_overrides.get(service, default_env_file)
        return f"{service}.{var} ({path})"

    findings: list[Finding] = []

    # --- 1) shared values that have drifted -------------------------------
    for item in items:
        if not item.is_shared:
            continue
        resolved: list[tuple[str, str, str | None]] = [
            (service, var, lookup(service, var)) for service, var in item.targets
        ]
        distinct = {v for _s, _var, v in resolved if v is not None}
        if len(distinct) > 1:
            # Fingerprints only, public entries too: any field may hold a
            # key by mistake (rule: check()'s docstring).
            shown = [
                f"{env_line(service_env_overrides.get(s, default_env_file), v)} = {fingerprint(val or '')}"
                for s, v, val in resolved
            ]
            findings.append(Finding(
                f"Geteilter Wert ({config_path}:{item.line}) laeuft auseinander:\n    "
                + "\n    ".join(shown)
            ))

    # --- 2) required values missing ----------------------------------------
    for item in items:
        if not item.required:
            continue
        for service, var in item.targets:
            val = lookup(service, var)
            if not val:
                path = service_env_overrides.get(service, default_env_file)
                findings.append(Finding(
                    f"Pflichtwert fehlt: {config_path}:{item.line} ist in {path} nicht gesetzt."
                ))

    # --- 3) SEARCH_TOP_K vs RERANKER_MAX_DOCUMENTS --------------------------
    rerank_provider = lookup("retrieval", "RERANK_PROVIDER")
    if rerank_provider == "api":
        top_k_raw = lookup("retrieval", "SEARCH_TOP_K")
        max_docs_raw = lookup("reranker", "RERANKER_MAX_DOCUMENTS")
        if top_k_raw and max_docs_raw:
            try:
                top_k = int(top_k_raw)
                max_docs = int(max_docs_raw)
            except ValueError:
                findings.append(Finding(
                    "SEARCH_TOP_K oder RERANKER_MAX_DOCUMENTS ist keine Zahl -- "
                    "kann nicht geprueft werden."
                ))
            else:
                if top_k > max_docs:
                    findings.append(Finding(
                        f"retrieval.SEARCH_TOP_K ist groesser als "
                        f"reranker.RERANKER_MAX_DOCUMENTS bei "
                        f"RERANK_PROVIDER=api: der Reranker antwortet mit 413, "
                        f"jede Suche faellt still auf die unrerankte Reihenfolge "
                        f"zurueck (docs/betrieb.md Abschnitt 7)."
                    ))

    # --- 4) EMBEDDING_DIMENSION vs known model ------------------------------
    for service in ("knowledge", "retrieval"):
        model = lookup(service, "EMBEDDING_MODEL")
        dimension_raw = lookup(service, "EMBEDDING_DIMENSION")
        if not model or not dimension_raw:
            continue
        expected = KNOWN_EMBEDDING_DIMENSIONS.get(model)
        if expected is None:
            continue
        try:
            actual = int(dimension_raw)
        except ValueError:
            findings.append(Finding(
                f"{service}.EMBEDDING_DIMENSION ist keine Zahl."
            ))
            continue
        if actual != expected:
            findings.append(Finding(
                f"{service}.EMBEDDING_DIMENSION passt nicht zum "
                f"konfigurierten Modell {model!r} (erwartet: {expected}). "
                f"Eine falsche Dimension braucht eine Migration und einen "
                f"vollstaendigen Reindex (docs/betrieb.md Abschnitt 7.4/7.5), "
                f"kein reiner Env-Var-Flip."
            ))

    # --- 5) CORS_ORIGINS vs the port the frontend is published on -----------
    # CORS_ORIGINS is Ingest's CSRF origin check as well, so it has to name
    # the exact origin the browser loaded the frontend from -- and that
    # origin's port is FRONTEND_PORT, which operators routinely override on
    # a machine where 3000 is already taken, without thinking of CORS.
    # Only checked for an all-localhost origin list: as soon as one origin
    # names a real host, the frontend sits behind a reverse proxy and
    # FRONTEND_PORT says nothing about the port the browser sees.
    frontend_port = lookup("ingest", "FRONTEND_PORT")
    origins_raw = lookup("ingest", "CORS_ORIGINS")
    if frontend_port and origins_raw:
        try:
            origins = json.loads(origins_raw)
        except json.JSONDecodeError:
            origins = None
            findings.append(Finding(
                "ingest.CORS_ORIGINS ist kein gueltiges JSON-Array "
                "-- pydantic-settings verweigert den Start."
            ))
        if isinstance(origins, list) and origins:
            parsed = [_split_origin(str(o)) for o in origins]
            all_local = all(host in LOCAL_HOSTS for host, _port in parsed)
            hits_port = any(port == str(frontend_port) for _host, port in parsed)
            if all_local and not hits_port:
                findings.append(Finding(
                    f"ingest.CORS_ORIGINS nennt nicht den Port, "
                    f"auf dem das Frontend veroeffentlicht wird "
                    f"(ingest.FRONTEND_PORT). Der Browser "
                    f"bekommt dann auf jede Anfrage 'Disallowed CORS origin' "
                    f"(Preflight 400, danach ein 401 ohne CORS-Header); "
                    f"Einrichtung und Login sind unmoeglich "
                    f"(docs/betrieb.md Abschnitt 6)."
                ))

    # --- 6) the federated-login chain -------------------------------------
    # Four settings across three services have to agree before a person can
    # sign in to the chat with their Weave-Ingest account. Every way of
    # getting it half-right fails quietly: a 404 on click, a 503 on the
    # exchange, or -- the nastiest -- a login that succeeds and then drops
    # the user on the gateway instead of back in the chat.
    handoff_callback = lookup("ingest", "HANDOFF_CALLBACK_URL")
    ingest_login_url = lookup("api", "INGEST_LOGIN_URL")
    ingest_api_url = lookup("api", "INGEST_API_URL")
    handoff_secret = lookup("ingest", "HANDOFF_SECRET")
    if handoff_callback or ingest_login_url:
        if not handoff_callback:
            findings.append(Finding(
                "api.INGEST_LOGIN_URL ist gesetzt, ingest.HANDOFF_CALLBACK_URL aber "
                "nicht: Weave-Ingest weiss dann nicht, wohin es den Anmeldecode "
                "zurueckgeben soll, und antwortet auf den ganzen Handoff mit 404."
            ))
        if not ingest_login_url:
            findings.append(Finding(
                "ingest.HANDOFF_CALLBACK_URL ist gesetzt, api.INGEST_LOGIN_URL aber "
                "nicht: die Anmeldung ueber Weave-Ingest wird nie gestartet, der "
                "Knopf im Chat fuehrt ins 404."
            ))
        if not ingest_api_url:
            findings.append(Finding(
                "api.INGEST_API_URL ist leer: Weave-API kann den Anmeldecode nicht "
                "einloesen, die Anmeldung endet mit 404."
            ))
        if not handoff_secret:
            findings.append(Finding(
                "WEAVE_HANDOFF_SECRET ist nicht gesetzt, obwohl der Login-Handoff "
                "konfiguriert ist: Weave-Ingest lehnt jede Einloesung mit 503 ab "
                "(fail-closed -- ein leeres Secret waere ein offenes "
                "Identitaets-Orakel)."
            ))
        if (lookup("chat", "WEAVE_API_INGEST_LOGIN_ENABLED") or "").strip().lower() not in ("true", "1"):
            findings.append(Finding(
                "chat.WEAVE_API_INGEST_LOGIN_ENABLED steht nicht auf 'true': der "
                "Knopf 'Mit Weave anmelden' erscheint nicht, obwohl die Anmeldung "
                "dahinter funktioniert."
            ))

        app_base = (lookup("chat", "CHAT_APP_BASE_URL") or "").rstrip("/")
        allowed_raw = lookup("api", "OIDC_POST_LOGIN_ALLOWED_URLS")
        if app_base and allowed_raw:
            expected_callback = f"{app_base}/api/auth/sso/callback"
            try:
                allowed = json.loads(allowed_raw)
            except json.JSONDecodeError:
                findings.append(Finding(
                    "api.OIDC_POST_LOGIN_ALLOWED_URLS ist kein gueltiges JSON-Array."
                ))
            else:
                if isinstance(allowed, list) and expected_callback not in allowed:
                    findings.append(Finding(
                        f"api.OIDC_POST_LOGIN_ALLOWED_URLS enthaelt chat.CHAT_APP_BASE_URL + "
                        f"'/api/auth/sso/callback' nicht. Die Anmeldung gelingt dann und laesst den Nutzer "
                        f"trotzdem auf dem Gateway statt zurueck im Chat -- ohne "
                        f"Fehlermeldung, weil ein nicht erlaubtes return_to "
                        f"absichtlich still ignoriert wird."
                    ))

    # --- 7) the optional S3 Vectors index (ADR-0010) -----------------------
    # Each service has its own on/off key (KNOWLEDGE_VECTOR_BACKEND,
    # RETRIEVAL_VECTOR_BACKEND -- both read as VECTOR_BACKEND inside the
    # container, so that is also the name in a per-service .env given via
    # --service-env). The one combination that fails QUIETLY is Retrieval
    # on s3vectors while Knowledge is not: nobody writes the index, an empty
    # or stale index is no error for QueryVectors, the pgvector fallback
    # never kicks in and vector hits just go missing behind the fulltext
    # leg. The other two findings would only surface at container start.
    # Unset or blank means 'pgvector' in both services (their settings
    # normalize '' to the default), so only an unknown value is flagged.
    def vector_backend(service: str, key: str) -> str:
        var = "VECTOR_BACKEND" if service in service_env_overrides else key
        raw = lookup(service, var)
        if raw is None:
            return "pgvector"
        return raw.strip().lower() or "pgvector"

    backends = {
        "knowledge": vector_backend("knowledge", "KNOWLEDGE_VECTOR_BACKEND"),
        "retrieval": vector_backend("retrieval", "RETRIEVAL_VECTOR_BACKEND"),
    }
    for service, backend in backends.items():
        if backend not in VECTOR_BACKENDS:
            findings.append(Finding(
                f"{service}: VECTOR_BACKEND ist unbekannt (erlaubt: "
                f"{', '.join(VECTOR_BACKENDS)}) -- der Dienst verweigert den Start."
            ))
    if backends["retrieval"] == "s3vectors" and backends["knowledge"] != "s3vectors":
        findings.append(Finding(
            "retrieval.RETRIEVAL_VECTOR_BACKEND ist 's3vectors', "
            "knowledge.KNOWLEDGE_VECTOR_BACKEND aber nicht: niemand schreibt den "
            "S3-Vectors-Index, die Vektorsuche liefert still immer weniger Treffer "
            "(kein Fehler, also auch kein pgvector-Fallback). Erst Knowledge "
            "umstellen, `python -m app.cli s3vectors init` und `sync`, dann "
            "Retrieval (docs/adr/0010-s3-vectors-index.md)."
        ))
    for service, backend in backends.items():
        if backend != "s3vectors":
            continue
        if not (lookup(service, "S3VECTORS_BUCKET") or "").strip():
            findings.append(Finding(
                f"{source_label(service, 'S3VECTORS_BUCKET')} ist leer, obwohl "
                f"{service} VECTOR_BACKEND=s3vectors nutzt -- der Dienst "
                f"verweigert den Start."
            ))
        # botocore resolves an empty region from AWS_DEFAULT_REGION or the
        # config profile only -- not AWS_REGION, not the instance metadata.
        # deploy/.env is the Compose stack's, and docker-compose.weave.yml
        # passes neither into the containers: empty never works there. (A
        # per-service .env may run where AWS_DEFAULT_REGION or a profile
        # exists, and EKS/IRSA injects AWS_DEFAULT_REGION -- not flagged.)
        if (
            service not in service_env_overrides
            and not (lookup(service, "S3VECTORS_REGION") or "").strip()
        ):
            findings.append(Finding(
                f"{source_label(service, 'S3VECTORS_REGION')} ist leer, obwohl "
                f"{service} VECTOR_BACKEND=s3vectors nutzt -- der Compose-Stack "
                f"reicht kein AWS_DEFAULT_REGION in den Container, jeder S3-Vectors-"
                f"Aufruf scheitert mit NoRegionError (Knowledge loggt nur eine "
                f"Warnung, Retrieval faellt auf pgvector zurueck)."
            ))
        key_id = bool((lookup(service, "S3VECTORS_ACCESS_KEY_ID") or "").strip())
        secret = bool((lookup(service, "S3VECTORS_SECRET_ACCESS_KEY") or "").strip())
        if key_id != secret:
            findings.append(Finding(
                f"{service}: S3VECTORS_ACCESS_KEY_ID und "
                f"S3VECTORS_SECRET_ACCESS_KEY nur halb gesetzt -- entweder beide "
                f"oder keinen (Standard-AWS-Credential-Chain)."
            ))

    # Retrieval validates these two on EVERY backend, pgvector included
    # (pydantic Field bounds in services/retrieval/backend/app/core/
    # config.py): a value out of range stops the default deployment, too.
    overfetch = max_top_k = None
    for var, low, high in (
        ("S3VECTORS_OVERFETCH", 1, 20),
        ("S3VECTORS_MAX_TOP_K", 1, None),
    ):
        raw = (lookup("retrieval", var) or "").strip()
        if not raw:
            continue
        try:
            number = int(raw)
        except ValueError:
            number = None
        if number is None or number < low or (high is not None and number > high):
            allowed = f"{low}..{high}" if high is not None else f">= {low}"
            findings.append(Finding(
                f"{source_label('retrieval', var)} liegt nicht in "
                f"{allowed} -- Weave-Retrieval verweigert den Start, auch mit "
                f"VECTOR_BACKEND=pgvector."
            ))
        elif var == "S3VECTORS_OVERFETCH":
            overfetch = number
        else:
            max_top_k = number
    if backends["retrieval"] == "s3vectors" and overfetch and max_top_k:
        try:
            search_top_k = int((lookup("retrieval", "SEARCH_TOP_K") or "").strip())
        except ValueError:
            search_top_k = None
        if search_top_k and max_top_k < search_top_k * overfetch:
            findings.append(Finding(
                f"retrieval.S3VECTORS_MAX_TOP_K ist kleiner als "
                f"SEARCH_TOP_K * S3VECTORS_OVERFETCH "
                f"-- jede Abfrage wird gekappt, und jeder Treffer, den die "
                f"Postgres-Nachpruefung verwirft, kostet Recall gegenueber pgvector."
            ))

    # Mirror Tools' startup URL contract so a clean check can be deployed.
    for var in ("MCP_OAUTH_ISSUER", "MCP_OAUTH_RESOURCE_URL"):
        raw = lookup("tools", var)
        if not raw:
            continue
        try:
            url = urlsplit(raw)
            local_resource = var == "MCP_OAUTH_RESOURCE_URL" and url.hostname in ("localhost", "127.0.0.1", "::1")
            valid = (url.hostname and not (url.username or url.password or url.query or url.fragment)
                     and (url.scheme == "https" or (local_resource and url.scheme == "http"))
                     and (var != "MCP_OAUTH_RESOURCE_URL" or url.path.endswith("/mcp")))
        except ValueError:
            valid = False
        if not valid:
            findings.append(Finding(f"tools.{var} ist keine gueltige OAuth-URL."))

    # --- 7a) secret strength -------------------------------------------
    # Every secret Weave generates itself: >= MIN_KEY_LENGTH characters and
    # no documented placeholder. Credentials issued by third parties (their
    # format is theirs) are only checked for placeholders.
    for item in items:
        if not item.secret:
            continue
        for service, var in item.targets:
            value = (lookup(service, var) or "").strip()
            if not value:
                continue
            path = service_env_overrides.get(service, default_env_file)
            if any(marker in value.lower() for marker in _PLACEHOLDER_MARKERS + _SECRET_PLACEHOLDER_MARKERS):
                findings.append(Finding(f"{env_line(path, var)}: Platzhalter statt Geheimnis ({config_path}:{item.line})."))
            elif var in {"SECRET_KEY", "WEAVE_API_SECRET_KEY"} and len(set(value)) < 8:
                findings.append(Finding(f"{env_line(path, var)}: weniger als 8 verschiedene Zeichen ({config_path}:{item.line})."))
            elif item.key not in EXTERNAL_SECRETS and len(value) < MIN_KEY_LENGTH:
                findings.append(Finding(
                    f"{env_line(path, var)}: kuerzer als {MIN_KEY_LENGTH} Zeichen -- kein erzeugtes "
                    f"Geheimnis ({config_path}:{item.line}); erzeugen mit `openssl rand -hex 32`."
                ))

    # --- 7b) Signing key separation ----------------------------------------
    if not service_env_overrides:
        findings.extend(Finding(message, signing_key=True) for message in key_file_findings(default_env_file, environ))

    # --- 7c) one value per trust purpose ----------------------------
    # Two different secret entries with the same value: whoever holds one
    # token gets every route of the other. Positions and fingerprints only.
    reuse_values = [
        (item, (lookup(service, var) or "").strip())
        for item in items if item.secret
        for service, var in item.targets
    ]
    for lines, fp in reused_secret_values(reuse_values):
        findings.append(Finding(
            "Derselbe Wert fuer verschiedene Geheimnisse (je Vertrauenszweck ein eigener "
            f"Wert): {', '.join(f'{config_path}:{line}' for line in lines)} = {fp}"
        ))

    # --- 8) is the .env still what weave.yaml would render? -----------------
    # deploy/.env is generated. Anything in it that weave.yaml does not
    # declare got there by hand -- and anything weave.yaml declares that is
    # missing from it means weave.yaml moved on and nobody re-rendered. Both
    # are exactly the drift this file exists to prevent: the stack keeps
    # running on compose defaults, so nothing complains, and the next person
    # to `render` gets a different .env than the one in production.
    # Only for a file `render` wrote (it starts with the header below): a
    # hand-assembled .env -- a test fixture, a one-off experiment -- has no
    # claim to completeness and would drown in noise here.
    declared: set[str] = {var for item in items for _service, var in item.targets}
    if not service_env_overrides and _was_rendered(default_env_file):
        present = set(values_for(default_env_file))
        undeclared = present - declared - set(SIGNING_KEY_VARS)
        if undeclared:
            # Line numbers, not names: an undeclared name is file content too
            # -- a key pasted onto a line of its own would be one.
            lines = [
                str(lineno)
                for lineno, raw in enumerate(default_env_file.read_text(encoding="utf-8").splitlines(), start=1)
                if not raw.strip().startswith("#") and raw.strip().partition("=")[0].strip() in undeclared
            ]
            findings.append(Finding(
                "Von Hand in die .env geschrieben (weave.yaml kennt sie nicht): Zeile "
                + ", ".join(lines)
                + ". Entweder in weave.yaml deklarieren oder aus der .env entfernen "
                "-- der naechste `render` wuerde sie stillschweigend verlieren."
            ))
        stale = sorted({
            item.line for item in items if not item.required
            for _service, var in item.targets if var not in present
        })
        if stale:
            findings.append(Finding(
                "In weave.yaml deklariert, aber nicht in der .env (sie ist aelter als "
                f"weave.yaml): {config_path} Zeile " + ", ".join(map(str, stale))
                + ". Der Stack laeuft derweil auf den Compose-Voreinstellungen -- "
                "`render` einmal neu ausfuehren."
            ))

    return findings


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_service_env_args(pairs: list[str]) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for pair in pairs:
        if "=" not in pair:
            raise SystemExit("--service-env erwartet DIENST=PFAD")
        service, _, path_str = pair.partition("=")
        result[service.strip()] = Path(path_str.strip())
    return result


def main(argv: list[str] | None = None) -> int:
    # Output boundary: a traceback may quote input, so none is printed --
    # an unexpected error ends with a fixed text, its type and exit code 2.
    try:
        return _main(argv)
    except Exception as exc:
        print(f"Abbruch: unerwarteter Fehler ({type(exc).__name__}); Details werden nicht ausgegeben.",
              file=sys.stderr)
        return 2


def _main(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(
        description="Render/validate the Weave platform's weave.yaml configuration."
    )
    parser.add_argument(
        "--config", type=Path, default=DEFAULT_CONFIG_PATH,
        help=f"Pfad zu weave.yaml (Default: {DEFAULT_CONFIG_PATH})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    render_p = sub.add_parser("render", help="deploy/.env aus weave.yaml erzeugen")
    render_p.add_argument(
        "--out", type=Path, default=DEFAULT_ENV_FILE,
        help=f"Zieldatei (Default: {DEFAULT_ENV_FILE})",
    )

    helm_p = sub.add_parser(
        "helm-values",
        help="values.generated.yaml fuer das Helm-Chart aus weave.yaml erzeugen",
    )
    helm_p.add_argument(
        "--out", type=Path, default=DEFAULT_HELM_VALUES_FILE,
        help=f"Zieldatei (Default: {DEFAULT_HELM_VALUES_FILE})",
    )

    check_p = sub.add_parser("check", help="eine bestehende Konfiguration pruefen")
    check_p.add_argument(
        "--env-file", type=Path, default=DEFAULT_ENV_FILE,
        help=f"Zu pruefende .env-Datei (Default: {DEFAULT_ENV_FILE})",
    )
    check_p.add_argument(
        "--service-env", action="append", default=[],
        metavar="DIENST=PFAD",
        help=(
            "Fuer einen einzelnen Dienst eine ANDERE .env-Datei lesen als "
            "--env-file (z.B. beim Betrieb ohne docker compose, wo jeder "
            "Dienst sein eigenes .env hat). Mehrfach angebbar."
        ),
    )
    check_p.add_argument(
        "--keys-only", action="store_true",
        help=(
            f"Nur {DELEGATION_SECRET_VAR}/{WEBHOOK_SECRET_VAR} in genau der Datei --env-file pruefen "
            "(Signaturschluessel): deploy/.env oder die vollstaendige Quelldatei eines existingSecret -- mit allen "
            "Eintraegen, dann fallen auch Kopien eines Schluessels unter anderem Namen auf. weave.yaml "
            "und alle uebrigen Pruefungen entfallen; die Ausgabe nennt den geprueften Umfang."
        ),
    )

    args = parser.parse_args(argv)

    if args.command == "render":
        return render(args.config, args.out)

    if args.command == "helm-values":
        return helm_values(args.config, args.out)

    if args.command == "check":
        overrides = _parse_service_env_args(args.service_env)
        if args.keys_only:
            if overrides:
                print("--keys-only prueft genau eine Datei (--env-file); --service-env ist Entwicklerbetrieb "
                      "(docs/betrieb.md 9.0).", file=sys.stderr)
                return 2
            findings = [Finding(m, signing_key=True) for m in key_file_findings(args.env_file, os.environ)]
            if not findings:
                print(
                    f"OK (nur Signaturschluessel) -- {args.env_file}: unterstuetzte Dateiform, {DELEGATION_SECRET_VAR} und "
                    f"{WEBHOOK_SECRET_VAR} vorhanden, erzeugt und getrennt, kein Schluesselwert in einer anderen "
                    "Zeile, keine abweichenden oder weiteren Exporte dieser Shell. Nicht geprueft: alle uebrigen "
                    "Werte, ob diese Datei wirklich die Quelle des existingSecret ist, und die Umgebung laufender "
                    "Prozesse (docs/betrieb.md 9.0)."
                )
                return 0
        else:
            try:
                findings = check(args.config, args.env_file, overrides, os.environ)
            except ConfigError as exc:
                print(f"Fehler in {args.config}: {exc}", file=sys.stderr)
                return 2
        # Single-service .env files are developer operation: such a
        # check says nothing about the signing keys.
        note = ("\nHinweis: Signaturschluessel nicht geprueft -- mit --service-env (Einzelbetrieb = "
                "Entwicklerbetrieb, docs/betrieb.md 9.0). Produktiv: deploy/.env bzw. `check --keys-only`.")
        if not findings:
            print("OK -- keine Widersprueche gefunden." + (note if overrides else ""))
            return 0
        print(f"{len(findings)} Problem(e) gefunden:\n")
        for i, finding in enumerate(findings, 1):
            print(f"{i}. {finding.message}\n")
        if overrides:
            print(note.lstrip("\n"))
        return 1

    parser.error(f"unbekannter Befehl: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
