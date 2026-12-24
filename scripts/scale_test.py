#!/usr/bin/env python3
"""Scale test for a Weave staging installation (docs/betrieb.md section 13.2).

Standard library only, so it runs on any operator machine with Python 3.11+.
Three subcommands:

    scale_test.py ingest-burst --ingest-url URL --files PDF|DIR ... [--count N]
        Creates a throwaway collection, uploads N documents into it (the
        given files, cycled, each under its own name), queues them -- by
        default with one collection start on the bulk lane, with
        --queue-on-upload on upload, optionally on the interactive lane --
        polls every job until it is FINISHED or FAILED (or --timeout ends
        the wait), writes the jobs to --out and deletes the collection again
        (--keep leaves it for inspection). Per job it records the wait from
        the first publish to the first claim (processing_info.attempts:
        started_at - queued_at, never a redelivered attempt), the duration,
        the recoveries and the causes of lost attempts. A job that cannot be
        read keeps its last state (each GET is tried 3 times on 5xx, 429 and
        connection errors); only 10 poll rounds without any answer end the
        run. The collection is deleted on every way out.

    scale_test.py chat-load --api-url URL --bot-id BOT --turns N
        Sends N chat turns to Weave-API's POST /v1/chat/stream, --concurrency
        at a time, each in a new conversation, and writes per turn the time
        to the first answer token (TTFT, measured here), the total time up to
        the `done` event, the server's own ttft_ms/total_ms and the
        embedding_error/rerank_error flags of the final trace.

    scale_test.py report --ingest FILE --chat FILE [--baseline FILE] ...
        Checks the written runs against the thresholds and exits 1
        when one is missed, 0 when all hold, 2 on unusable input. A check
        without data (no turn with retrieval, no claimed job) is a miss, not
        a pass. --wait-from (the moment the pool reached maxReplicas) counts
        only jobs claimed from then on, and only their wait from then on. Values
        only the cluster knows (pg_stat_activity peak, time to scale back) are
        passed in from the commands in section 13.1.

Tokens come only from the environment (WEAVE_INGEST_TOKEN: a personal Ingest
API token `pd_...` of a user who may create collections; WEAVE_API_TOKEN: a
Weave-API token, `python -m app.cli create-token`), are sent only in the
Authorization header and never printed or written: every message and every
result file passes through a redaction of both. Plain http is accepted only
for this machine (loopback addresses, localhost, .localhost and .test names;
Compose publishes its ports there); any other host needs https or an
explicit --allow-http. Redirects are refused:
urllib would carry the Authorization header to the new address.

Run it against staging, never production: the burst fills the OCR queue and
the chat load counts against the bot users' rate limit
(RATE_LIMIT_PER_MINUTE, 30 turns per minute and user by default).
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

# Same set Weave-Ingest accepts for an upload (app/services/storage.py).
UPLOAD_SUFFIXES = {".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".png", ".jpg", ".jpeg", ".eml", ".md", ".xml", ".vtt"}
TERMINAL = {"FINISHED", "FAILED"}
HTTP_TIMEOUT = 60.0
# A chat turn may run long (agent mode, research); Weave-API itself waits 900 s.
CHAT_TIMEOUT = 900.0

# A GET answered 5xx, 429 or not at all is tried this often (a rollout or a
# scale step of the backend must not end a run that polls for an hour).
GET_ATTEMPTS = 3
# Poll rounds in a row in which not a single job could be read end the run.
MAX_FAILED_POLL_ROUNDS = 10


class _NoRedirect(HTTPRedirectHandler):
    """Refuse every redirect: urllib would carry the Authorization header to
    the new URL, past the http/local-host check (an SSO proxy, a downgrade)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError for the 30x itself


# Indirections the tests replace.
urlopen = build_opener(_NoRedirect).open
_clock = time.monotonic
_sleep = time.sleep

# Every token in use; _redact removes them from anything shown or stored.
_SECRETS: set[str] = set()
_SECRETS_LOCK = threading.Lock()


class UsageError(Exception):
    """Bad arguments or input: exit code 2."""


class HttpError(Exception):
    def __init__(self, status: int | None, detail: str):
        self.status = status
        super().__init__(_redact(f"HTTP {status}: {detail}" if status else detail))


def _redact(text: str) -> str:
    with _SECRETS_LOCK:
        secrets = sorted(_SECRETS, key=len, reverse=True)
    for secret in secrets:
        text = text.replace(secret, "***")
    return text


def _say(message: str) -> None:
    print(_redact(message), file=sys.stderr, flush=True)


def _token(env_name: str) -> str:
    token = os.environ.get(env_name, "").strip()
    if not token:
        raise UsageError(f"Umgebungsvariable {env_name} ist leer: das Token kommt nur aus der Umgebung.")
    with _SECRETS_LOCK:
        _SECRETS.add(token)
    return token


def _base_url(url: str, allow_http: bool) -> str:
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UsageError(f"{url!r} ist keine http(s)-Adresse.")
    if parts.scheme == "http" and not allow_http and not _is_local(parts.hostname):
        raise UsageError(
            f"{parts.hostname} ueber http: das Token ginge im Klartext durchs Netz. https verwenden "
            "oder --allow-http setzen.")
    return url.strip().rstrip("/")


def _is_local(host: str) -> bool:
    """This machine: a loopback address, localhost or a reserved .localhost/.test name.

    A single-label name (a Compose or Kubernetes service) is not enough: the
    resolver may complete it with a search domain to a host on the network.
    """
    host = host.lower()
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    return host == "localhost" or host.endswith((".localhost", ".test"))


class Client:
    """Bearer-token JSON client on urllib; never sends Origin or Referer (Ingest's origin guard)."""

    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self._auth = f"Bearer {token}"
        with _SECRETS_LOCK:
            _SECRETS.add(token)

    def _request(self, method: str, path: str, *, body: bytes | None = None, content_type: str | None = None,
                 query: dict | None = None, accept: str = "application/json") -> Request:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        request = Request(url, data=body, method=method)
        request.add_header("Authorization", self._auth)
        request.add_header("Accept", accept)
        if content_type:
            request.add_header("Content-Type", content_type)
        return request

    def call(self, method: str, path: str, *, json_body=None, body: bytes | None = None,
             content_type: str | None = None, query: dict | None = None, deadline: float | None = None):
        """One request; a GET is retried on 5xx, 429 and connection errors (writes are not).

        With a `deadline` (a _clock() value) no attempt waits past it and none
        starts after it, so the retries cannot stretch a run beyond --timeout.
        """
        if json_body is not None:
            body, content_type = json.dumps(json_body).encode(), "application/json"
        attempts = GET_ATTEMPTS if method == "GET" else 1
        for attempt in range(1, attempts + 1):
            request = self._request(method, path, body=body, content_type=content_type, query=query)
            timeout = HTTP_TIMEOUT if deadline is None else max(1.0, min(HTTP_TIMEOUT, deadline - _clock()))
            try:
                with urlopen(request, timeout=timeout) as response:
                    raw = response.read()
                return json.loads(raw) if raw.strip() else None
            except urllib.error.HTTPError as exc:
                error = HttpError(exc.code, _error_detail(exc))
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                error = HttpError(None, f"{method} {path}: {getattr(exc, 'reason', None) or type(exc).__name__}")
            except ValueError as exc:  # not JSON: a proxy page
                raise HttpError(None, f"{method} {path}: no JSON answer ({exc})") from None
            if attempt == attempts or not (error.status is None or error.status == 429 or error.status >= 500):
                raise error
            if deadline is not None and _clock() + 2 ** attempt >= deadline:
                raise error
            _sleep(2 ** attempt)
        raise AssertionError("unreachable")

    def stream(self, path: str, json_body: dict):
        """The open response of a server-sent-events request (a context manager)."""
        request = self._request("POST", path, body=json.dumps(json_body).encode(),
                                content_type="application/json", accept="text/event-stream")
        try:
            return urlopen(request, timeout=CHAT_TIMEOUT)
        except urllib.error.HTTPError as exc:
            raise HttpError(exc.code, _error_detail(exc)) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise HttpError(None, f"POST {path}: {getattr(exc, 'reason', None) or type(exc).__name__}") from None


def _error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read().decode("utf-8", "replace")
    except Exception:  # an unreadable error body still leaves the status
        raw = ""
    try:
        detail = json.loads(raw).get("detail")
    except (ValueError, AttributeError):
        detail = None
    text = detail if isinstance(detail, str) else (json.dumps(detail) if detail is not None else raw)
    # Redact before shortening: a cut through an echoed token would leave its prefix.
    return _redact(str(text or exc.reason or "")).strip()[:300]


def multipart(fields: dict[str, str], file: tuple[str, str, bytes]) -> tuple[bytes, str]:
    """A multipart/form-data body with text fields and one file part."""
    boundary = f"weave-scale-test-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    field, filename, data = file
    chunks.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n".encode())
    chunks.append(data)
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


# --- evaluation ------------------------------------------------------------------


def percentile(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile, the same rule as the awk one-liners in docs/betrieb.md."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(q * len(ordered)))
    return ordered[rank - 1]


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def summarize_job(job: dict) -> dict:
    """What the report needs of one GET /api/v1/jobs/{id} answer."""
    info = job.get("processing_info") or {}
    execution = info.get("execution") or {}
    attempts = [a for a in info.get("attempts") or [] if isinstance(a, dict)]
    first = next((a for a in attempts if a.get("queued_at") and not a.get("redelivered")), None)
    wait = None
    if first is not None:
        queued, started = _parse_time(first.get("queued_at")), _parse_time(first.get("started_at"))
        if queued and started:
            wait = round((started - queued).total_seconds(), 3)
    duration = execution.get("duration_seconds")
    return {
        "id": job.get("id"),
        "status": job.get("status"),
        "queue": attempts[0].get("queue") if attempts else None,
        "queued_at": first.get("queued_at") if first else None,
        "started_at": first.get("started_at") if first else None,
        "wait_s": wait,
        "duration_s": float(duration) if isinstance(duration, (int, float)) else None,
        "recoveries": execution.get("recoveries") if isinstance(execution.get("recoveries"), int) else 0,
        "lost_causes": [a.get("cause") or "unknown" for a in attempts if a.get("outcome") == "lost"],
    }


# Keys for report --skip, one per check.
CHECKS = {"wait": "Wartezeit p95 (s)", "failed": "Abgebrochene Auftraege", "lost": "Verlorene Versuche",
          "chat-errors": "Chat-Fehler", "embedding": "embedding_error", "ttft": "TTFT p95 (s)"}


def _check(rows: list, name: str, value, limit, ok: bool | None, detail: str = "") -> None:
    rows.append({"name": name, "value": value, "limit": limit, "ok": bool(ok), "detail": detail})


def _waits(jobs: list[dict], since: datetime | None) -> list[float]:
    """Wait of each claimed job; with `since` only jobs claimed from then on, and
    only the part of their wait from then on (a collection start queues all jobs
    at once, long before the pool reaches maxReplicas)."""
    if since is None:
        return [j["wait_s"] for j in jobs if isinstance(j.get("wait_s"), (int, float))]
    waits = []
    for job in jobs:
        queued, started = _parse_time(job.get("queued_at")), _parse_time(job.get("started_at"))
        if queued and started and started >= since:
            waits.append(round((started - max(queued, since)).total_seconds(), 3))
    return waits


def evaluate(args, ingest: dict | None, chat: dict | None, baseline: dict | None) -> list[dict]:
    rows: list[dict] = []
    if ingest is not None:
        jobs = ingest.get("jobs") or []
        waits = _waits(jobs, args.since)
        p95 = percentile(waits, 0.95)
        _check(rows, "Wartezeit p95 (s)", p95, f"<= {args.max_wait_p95:g}",
               p95 is not None and p95 <= args.max_wait_p95,
               f"{len(waits)} Auftraege" + (f" ab {args.wait_from}" if args.wait_from else "") if waits else "keine Daten")
        unfinished = [j for j in jobs if j.get("status") != "FINISHED"]
        _check(rows, "Abgebrochene Auftraege", len(unfinished), f"<= {args.max_failed}",
               bool(jobs) and len(unfinished) <= args.max_failed,
               (", ".join(sorted({str(j.get('status')) for j in unfinished})) if unfinished else f"{len(jobs)} Auftraege")
               if jobs else "keine Daten")
        allowed = {c.strip() for c in (args.allowed_lost_causes or "").split(",") if c.strip()}
        causes = [cause for j in jobs for cause in j.get("lost_causes") or []]
        lost = [cause for cause in causes if cause not in allowed]
        detail = ", ".join(f"{c} x{causes.count(c)}" for c in sorted(set(causes)))
        if allowed and causes:
            detail += f" (erlaubt: {', '.join(sorted(allowed))})"
        _check(rows, "Verlorene Versuche", len(lost), f"<= {args.max_lost_attempts}",
               bool(jobs) and len(lost) <= args.max_lost_attempts, detail if jobs else "keine Daten")
    if chat is not None:
        turns = chat.get("turns") or []
        done = [t for t in turns if t.get("ok")]
        failed = len(turns) - len(done)
        rate = failed / len(turns) if turns else None
        _check(rows, "Chat-Fehler", _ratio(rate), f"<= {args.max_chat_error_rate:.1%}",
               rate is not None and rate <= args.max_chat_error_rate,
               f"{failed} von {len(turns)} Turns" if turns else "keine Daten")
        searched = [t for t in done if t.get("retrieval")]
        errors = sum(1 for t in searched if t.get("embedding_error"))
        rate = errors / len(searched) if searched else None
        _check(rows, "embedding_error", _ratio(rate), f"< {args.max_embedding_error_rate:.1%}",
               rate is not None and rate < args.max_embedding_error_rate,
               f"{errors} von {len(searched)} Turns mit Suche" if searched else "keine Daten (kein Turn mit Suche)")
        ttft = percentile([t["ttft_s"] for t in done if isinstance(t.get("ttft_s"), (int, float))], 0.95)
        if baseline is not None:
            base = percentile([t["ttft_s"] for t in baseline.get("turns") or []
                               if t.get("ok") and isinstance(t.get("ttft_s"), (int, float))], 0.95)
            limit = base * args.ttft_factor if base is not None else None
            _check(rows, "TTFT p95 (s)", ttft, f"<= {args.ttft_factor:g} x {base}" if base is not None else "Baseline?",
                   ttft is not None and limit is not None and ttft <= limit,
                   "keine Daten" if ttft is None or base is None else f"Baseline p95 {base:g} s")
        else:
            _check(rows, "TTFT p95 (s)", ttft, "nur Anzeige", ttft is not None,
                   "ohne --baseline kein Vergleich" if ttft is not None else "keine Daten")
    if args.pg_peak is not None:
        limit = args.max_connections - 3
        _check(rows, "pg_stat_activity-Spitze", args.pg_peak, f"<= {limit} (maxConnections - 3)",
               args.pg_peak <= limit)
    if args.scale_back_seconds is not None:
        limit = 600 + args.scale_in_pods * 120
        _check(rows, "Rueckbau (s)", args.scale_back_seconds, f"<= {limit} (600 + {args.scale_in_pods} x 120)",
               args.scale_back_seconds <= limit)
    return rows


def _ratio(value: float | None):
    return None if value is None else round(value, 4)


def _load(path: str | None, kind: str) -> dict | None:
    if path is None:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"{path}: nicht lesbar ({exc}).") from None
    if not isinstance(data, dict) or data.get("kind") != kind:
        raise UsageError(f"{path}: keine Ergebnisdatei von {kind}.")
    return data


def report(args) -> int:
    if args.ingest is None and args.chat is None and args.pg_peak is None and args.scale_back_seconds is None:
        raise UsageError("Nichts zu pruefen: --ingest, --chat, --pg-peak oder --scale-back-seconds angeben.")
    if (args.pg_peak is None) != (args.max_connections is None):
        raise UsageError("--pg-peak und --max-connections nur zusammen angeben.")
    if (args.scale_back_seconds is None) != (args.scale_in_pods is None):
        raise UsageError("--scale-back-seconds und --scale-in-pods nur zusammen angeben.")
    args.since = None
    if args.wait_from:
        try:
            args.since = datetime.fromisoformat(args.wait_from.replace("Z", "+00:00"))
        except ValueError:
            raise UsageError(f"--wait-from {args.wait_from!r} ist kein ISO-8601-Zeitpunkt.") from None
        if args.since.tzinfo is None:
            raise UsageError("--wait-from braucht eine Zeitzone, z. B. 2026-12-14T10:05:00+01:00 oder ...Z.")
    skipped = {key.strip() for key in (args.skip or "").split(",") if key.strip()}
    unknown = skipped - set(CHECKS)
    if unknown:
        raise UsageError(f"--skip kennt {', '.join(sorted(unknown))} nicht; moeglich: {', '.join(CHECKS)}.")
    rows = evaluate(args, _load(args.ingest, "ingest-burst"), _load(args.chat, "chat-load"),
                    _load(args.baseline, "chat-load"))
    rows = [row for row in rows if row["name"] not in {CHECKS[key] for key in skipped}]
    if not rows:
        raise UsageError("Alle Pruefungen uebersprungen.")
    width = max(len(row["name"]) for row in rows)
    for row in rows:
        value = "-" if row["value"] is None else (f"{row['value']:.1%}" if isinstance(row["value"], float)
                                                   and row["name"] in ("Chat-Fehler", "embedding_error")
                                                   else row["value"])
        verdict = "OK" if row["ok"] else "VERFEHLT"
        print(f"{verdict:9} {row['name']:{width}}  {value}  (Schwelle {row['limit']})"
              + (f"  {row['detail']}" if row["detail"] else ""))
    return 0 if all(row["ok"] for row in rows) else 1


# --- runs ----------------------------------------------------------------------------


def pick_files(paths: list[str], count: int | None) -> list[tuple[str, str]]:
    """(source path, upload name) for `count` uploads, the files cycled, each under its own name.

    Ingest answers a second upload with the same name and content in one
    collection as a duplicate (409); the running number keeps them apart.
    """
    sources: list[Path] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            sources.extend(sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() in UPLOAD_SUFFIXES))
        elif path.is_file() and path.suffix.lower() in UPLOAD_SUFFIXES:
            sources.append(path)
        else:
            raise UsageError(f"{raw}: keine Datei mit einer der Endungen {', '.join(sorted(UPLOAD_SUFFIXES))}.")
    if not sources:
        raise UsageError("Keine hochladbare Datei gefunden.")
    total = count if count is not None else len(sources)
    if total < 1:
        raise UsageError("--count muss mindestens 1 sein.")
    picked = []
    for i in range(total):
        source = sources[i % len(sources)]
        picked.append((str(source), f"{source.stem}-{i + 1:04d}{source.suffix}"))
    return picked


def _require_out(path: str) -> None:
    target = Path(path)
    if target.is_dir() or not target.parent.is_dir():
        raise UsageError(f"--out {path}: Verzeichnis fehlt oder der Pfad ist selbst eines.")
    if not os.access(target if target.exists() else target.parent, os.W_OK):
        raise UsageError(f"--out {path}: nicht beschreibbar.")


def _write(path: str, data: dict) -> None:
    Path(path).write_text(_redact(json.dumps(data, indent=2, ensure_ascii=False)) + "\n", encoding="utf-8")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ingest_burst(args) -> int:
    _require_out(args.out)
    if args.interactive and not args.queue_on_upload:
        raise UsageError("--interactive gilt nur mit --queue-on-upload (ein Sammlungsstart nutzt immer die Massenspur).")
    if args.upload_concurrency < 1 or args.poll_concurrency < 1 or args.poll_interval < 0 or args.timeout <= 0:
        raise UsageError("--upload-concurrency und --poll-concurrency ab 1, --poll-interval ab 0, --timeout ueber 0.")
    client = Client(_base_url(args.ingest_url, args.allow_http), _token(args.token_env))
    files = pick_files(args.files, args.count)
    name = args.name or f"scale-test-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    started_at = _utc_now()
    try:
        created = client.call("POST", "/api/v1/collections", json_body={
            "name": name, "slug": name, "visibility": "restricted",
            "description": "Skalierungstest (scripts/scale_test.py); wird nach dem Lauf geloescht.",
        })
    except HttpError as exc:
        _say(f"Sammlung {name} nicht angelegt: {exc}")
        return 1
    collection_id = created["collection_id"]
    _say(f"Sammlung {name} ({collection_id}) angelegt, lade {len(files)} Dateien hoch ...")
    deleted = False
    jobs: dict[str, dict] = {}
    try:
        fields = {}
        if args.queue_on_upload:
            fields["profile_id"] = args.profile
            if args.interactive:
                fields["interactive"] = "true"

        def upload(item):
            source, upload_name = item
            body, content_type = multipart(fields, ("file", upload_name, Path(source).read_bytes()))
            answer = client.call("POST", f"/api/v1/collections/{collection_id}/upload", body=body,
                                 content_type=content_type)
            if answer.get("start_error"):
                _say(f"{upload_name}: {answer['start_error']}")
            return answer["job_id"]

        with ThreadPoolExecutor(max_workers=args.upload_concurrency) as pool:
            job_ids = list(pool.map(upload, files))
        if not args.queue_on_upload:
            answer = client.call("POST", f"/api/v1/collections/{collection_id}/start",
                                 json_body={"profile_id": args.profile})
            _say(f"Sammlung gestartet: {answer.get('started_jobs')} Auftraege auf der Massenspur.")
        jobs = {job_id: {"id": job_id, "status": "PENDING"} for job_id in job_ids}
        deadline = _clock() + args.timeout
        failed_rounds = 0

        def poll(job_id):
            try:
                return client.call("GET", f"/api/v1/jobs/{job_id}", deadline=deadline)
            except HttpError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=args.poll_concurrency) as pool:
            while True:
                open_ids = [job_id for job_id, job in jobs.items() if job.get("status") not in TERMINAL]
                answers = list(pool.map(poll, open_ids))
                errors = [answer for answer in answers if isinstance(answer, HttpError)]
                for answer in answers:
                    if not isinstance(answer, HttpError):
                        jobs[answer["id"]] = answer
                # A job keeps its last known state while it cannot be read.
                failed_rounds = failed_rounds + 1 if errors and len(errors) == len(answers) else 0
                if errors:
                    _say(f"{len(errors)} Auftraege nicht lesbar: {errors[0]}")
                if failed_rounds >= MAX_FAILED_POLL_ROUNDS:
                    raise HttpError(None, f"{failed_rounds} Abfragerunden ohne Antwort: {errors[0]}")
                remaining = sum(1 for job in jobs.values() if job.get("status") not in TERMINAL)
                if not remaining:
                    break
                if _clock() >= deadline:
                    _say(f"{remaining} Auftraege nicht fertig nach {args.timeout:g} s; sie zaehlen als abgebrochen.")
                    break
                _sleep(args.poll_interval)
    except HttpError as exc:
        _say(f"Lauf abgebrochen: {exc}")
        return_code = 1
    else:
        return_code = 0
    finally:
        if args.keep:
            _say(f"Sammlung {name} bleibt stehen (--keep).")
        else:
            try:
                client.call("DELETE", f"/api/v1/collections/{collection_id}",
                            query={"with_content": "true", "confirm_name": name})
                deleted = True
            except HttpError as exc:
                _say(f"Sammlung {name} nicht geloescht, bitte von Hand entfernen: {exc}")
    _write(args.out, {
        "kind": "ingest-burst", "started_at": started_at, "finished_at": _utc_now(),
        "params": {"ingest_url": client.base_url, "count": len(files), "profile": args.profile,
                   "queue_on_upload": args.queue_on_upload, "interactive": args.interactive},
        "collection": {"id": collection_id, "name": name, "deleted": deleted},
        "jobs": [summarize_job(job) for job in jobs.values()],
    })
    _say(f"Ergebnis: {args.out}")
    return return_code


def chat_turn(client: Client, bot_id: str, message: str) -> dict:
    """One turn: TTFT is the first `delta`, the end is `done` (a later `title` is not awaited)."""
    turn = {"ok": False, "error": None, "ttft_s": None, "total_s": None, "server_ttft_ms": None,
            "total_ms": None, "retrieval": False, "embedding_error": False, "rerank_error": False}
    started = _clock()
    trace = None
    try:
        with client.stream("/v1/chat/stream", {"bot_id": bot_id, "message": message}) as response:
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue  # blank separators and ": keepalive" comments
                try:
                    event = json.loads(line[5:].strip())
                except ValueError:
                    continue
                kind = event.get("type")
                if kind == "delta" and turn["ttft_s"] is None:
                    turn["ttft_s"] = round(_clock() - started, 3)
                elif kind == "trace" and isinstance(event.get("trace"), dict):
                    trace = event["trace"]
                elif kind == "done":
                    turn["ok"] = True
                    turn["total_s"] = round(_clock() - started, 3)
                    break
                elif kind == "error":
                    turn["error"] = str(event.get("detail") or "error event")
                    break
            else:
                turn["error"] = "stream ended without done"
    except HttpError as exc:
        turn["error"] = str(exc)
    except (OSError, http.client.HTTPException) as exc:  # a connection dropped mid-stream
        turn["error"] = f"stream broke: {type(exc).__name__}"
    if trace is not None:
        timings = trace.get("timings_ms") or {}
        turn["server_ttft_ms"] = timings.get("ttft_ms")
        turn["total_ms"] = timings.get("total_ms")
        search = (trace.get("retrieval") or {}).get("search")
        if isinstance(search, dict):
            turn["retrieval"] = True
            turn["embedding_error"] = search.get("embedding_error") is True
            turn["rerank_error"] = search.get("rerank_error") is True
    if turn["error"]:
        turn["error"] = _redact(turn["error"])
    return turn


def chat_load(args) -> int:
    _require_out(args.out)
    client = Client(_base_url(args.api_url, args.allow_http), _token(args.token_env))
    if args.message_file:
        try:
            lines = Path(args.message_file).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise UsageError(f"{args.message_file}: nicht lesbar ({exc}).") from None
        messages = [line.strip() for line in lines if line.strip()]
    else:
        messages = [args.message] if args.message else []
    if not messages:
        raise UsageError("--message oder --message-file mit mindestens einer Frage angeben.")
    if args.turns < 1 or args.concurrency < 1:
        raise UsageError("--turns und --concurrency muessen mindestens 1 sein.")
    started_at = _utc_now()
    _say(f"{args.turns} Turns an {args.bot_id}, {args.concurrency} gleichzeitig ...")
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        turns = list(pool.map(lambda i: chat_turn(client, args.bot_id, messages[i % len(messages)]),
                              range(args.turns)))
    failed = [t for t in turns if not t["ok"]]
    for turn in failed[:5]:
        _say(f"Turn fehlgeschlagen: {turn['error']}")
    _write(args.out, {
        "kind": "chat-load", "started_at": started_at, "finished_at": _utc_now(),
        "params": {"api_url": client.base_url, "bot_id": args.bot_id, "turns": args.turns,
                   "concurrency": args.concurrency},
        "turns": turns,
    })
    _say(f"{len(turns) - len(failed)} von {len(turns)} Turns fertig. Ergebnis: {args.out}")
    return 0


# --- command line --------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    burst = sub.add_parser("ingest-burst", help="Dokumente in eine Wegwerf-Sammlung laden und verarbeiten lassen")
    burst.add_argument("--ingest-url", required=True, help="Basis-URL von Weave-Ingest, z. B. https://ingest.staging.example")
    burst.add_argument("--files", nargs="+", required=True, help="Dateien oder Verzeichnisse (PDF u. a.)")
    burst.add_argument("--count", type=int, help="Anzahl Uploads (Dateien werden wiederholt); Vorgabe: Anzahl Dateien")
    burst.add_argument("--profile", default="ppocrv6_tiny", help="OCR-Profil (Vorgabe ppocrv6_tiny)")
    burst.add_argument("--queue-on-upload", action="store_true",
                       help="Profil beim Upload mitgeben statt eines Sammlungsstarts")
    burst.add_argument("--interactive", action="store_true", help="mit --queue-on-upload: interaktive Spur")
    burst.add_argument("--name", help="Name und Slug der Sammlung (Vorgabe scale-test-<Zeit>)")
    burst.add_argument("--timeout", type=float, default=3600.0, help="max. Wartezeit auf alle Auftraege in s")
    burst.add_argument("--poll-interval", type=float, default=10.0)
    burst.add_argument("--upload-concurrency", type=int, default=4)
    burst.add_argument("--poll-concurrency", type=int, default=8)
    burst.add_argument("--keep", action="store_true", help="Sammlung nach dem Lauf nicht loeschen")
    burst.add_argument("--token-env", default="WEAVE_INGEST_TOKEN")
    burst.add_argument("--allow-http", action="store_true")
    burst.add_argument("--out", required=True, help="Ergebnisdatei (JSON)")

    chat = sub.add_parser("chat-load", help="Chat-Turns gegen Weave-API schicken und messen")
    chat.add_argument("--api-url", required=True, help="Basis-URL von Weave-API")
    chat.add_argument("--bot-id", required=True)
    chat.add_argument("--turns", type=int, default=20)
    chat.add_argument("--concurrency", type=int, default=4)
    chat.add_argument("--message", help="Frage fuer alle Turns")
    chat.add_argument("--message-file", help="Datei mit einer Frage je Zeile (reihum verwendet)")
    chat.add_argument("--token-env", default="WEAVE_API_TOKEN")
    chat.add_argument("--allow-http", action="store_true")
    chat.add_argument("--out", required=True, help="Ergebnisdatei (JSON)")

    check = sub.add_parser("report", help="Laeufe gegen die Schwellen pruefen")
    check.add_argument("--ingest", help="Ergebnis von ingest-burst")
    check.add_argument("--chat", help="Ergebnis von chat-load unter Last")
    check.add_argument("--baseline", help="Ergebnis von chat-load ohne Last (fuer TTFT)")
    check.add_argument("--max-wait-p95", type=float, default=120.0, help="Wartezeit p95 in s (Vorgabe 120)")
    check.add_argument("--wait-from", help="Wartezeit erst ab diesem Zeitpunkt (ISO 8601 mit Zeitzone), "
                                          "z. B. ab Erreichen von maxReplicas; zaehlt nur danach geclaimte Auftraege")
    check.add_argument("--max-failed", type=int, default=0, help="nicht FINISHED (Vorgabe 0)")
    check.add_argument("--max-lost-attempts", type=int, default=0, help="verlorene Versuche (Vorgabe 0)")
    check.add_argument("--allowed-lost-causes", help="Ursachen, die nicht zaehlen, z. B. drained (Rollout mitten im Burst)")
    check.add_argument("--ttft-factor", type=float, default=1.5, help="TTFT p95 <= Faktor x Baseline (Vorgabe 1,5)")
    check.add_argument("--max-embedding-error-rate", type=float, default=0.01, help="Anteil, strikt kleiner (Vorgabe 0,01)")
    check.add_argument("--max-chat-error-rate", type=float, default=0.01, help="fehlgeschlagene Turns (Vorgabe 0,01)")
    check.add_argument("--skip", help="Pruefungen auslassen, kommagetrennt: " + ", ".join(CHECKS))
    check.add_argument("--pg-peak", type=int, help="gemessene Spitze aus pg_stat_activity")
    check.add_argument("--max-connections", type=int, help="postgresql.maxConnections bzw. max_connections")
    check.add_argument("--scale-back-seconds", type=float, help="Zeit vom Burst-Ende bis minReplicas")
    check.add_argument("--scale-in-pods", type=int, help="abgebaute Repliken n (Schwelle 600 + n x 120 s)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "ingest-burst":
            return ingest_burst(args)
        if args.command == "chat-load":
            return chat_load(args)
        return report(args)
    except UsageError as exc:
        _say(f"Fehler: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
