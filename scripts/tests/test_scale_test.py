"""Tests fuer scripts/scale_test.py: Auswertung, Schwellen, Token-Schutz
und die HTTP-Ablaeufe gegen einen nachgebauten Server (kein Netz)."""

from __future__ import annotations

import email.parser
import email.policy
import http.client
import io
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

import scale_test as st

INGEST_TOKEN = "pd_ingest-secret-token-1234567890"
API_TOKEN = "api-secret-token-abcdefghijklmnop"


class _Response(io.BytesIO):
    """What urlopen returns: a readable, line-iterable context manager."""

    def __init__(self, status: int = 200, body: bytes | str | dict | list = b"", headers: dict | None = None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode()
        super().__init__(body)
        self.status = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class _Server:
    """Routes (method, path) to a handler; records every request."""

    def __init__(self):
        self.routes: dict[tuple[str, str], object] = {}
        self.requests: list[dict] = []

    def route(self, method: str, path: str, handler) -> None:
        self.routes[(method, path)] = handler

    def __call__(self, request, timeout=None):
        url = urllib.parse.urlsplit(request.full_url)
        entry = {
            "method": request.get_method(), "path": url.path, "query": urllib.parse.parse_qs(url.query),
            "headers": {k.lower(): v for k, v in request.header_items()}, "body": request.data, "timeout": timeout,
        }
        self.requests.append(entry)
        handler = self.routes.get((entry["method"], entry["path"]))
        if handler is None:
            raise AssertionError(f"unexpected request {entry['method']} {entry['path']}")
        answer = handler(entry) if callable(handler) else handler
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def server(monkeypatch):
    fake = _Server()
    monkeypatch.setattr(st, "urlopen", fake)
    monkeypatch.setattr(st, "_sleep", lambda seconds: None)
    return fake


def _http_error(url: str, status: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, status, "error", {}, io.BytesIO(body.encode()))


# --- Auswertung und Schwellen ------------------------------------------------


def test_percentile_and_threshold_check(tmp_path, capsys):
    """Perzentil nach dem naechsten Rang (wie das awk in docs/betrieb.md),
    Schwellen und der Exit-Code des Berichts."""
    assert st.percentile([], 0.95) is None
    assert st.percentile([3.0], 0.95) == 3.0
    values = [float(v) for v in range(1, 21)]  # 1..20
    assert st.percentile(values, 0.5) == 10.0
    assert st.percentile(values, 0.95) == 19.0
    assert st.percentile(list(reversed(values)), 0.95) == 19.0
    assert st.percentile(values, 1.0) == 20.0

    def job(i, wait, status="FINISHED", lost=0):
        return {"id": f"j{i}", "status": status, "queued_at": f"2026-12-14T10:{i:02d}:00+00:00",
                "started_at": f"2026-12-14T10:{i:02d}:{wait:02d}+00:00",
                "wait_s": float(wait), "duration_s": 5.0, "recoveries": lost, "lost_causes": ["drained"] * lost}

    # The early jobs wait longest: the pool is still scaling up.
    burst = tmp_path / "burst.json"
    burst.write_text(json.dumps({"kind": "ingest-burst", "jobs": [job(i, 49 - i) for i in range(20)]}))
    chat = tmp_path / "chat.json"
    turns = [{"ok": True, "ttft_s": 1.0 + i / 10, "total_s": 4.0, "retrieval": True, "embedding_error": False,
              "rerank_error": False} for i in range(20)]
    chat.write_text(json.dumps({"kind": "chat-load", "turns": turns}))
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"kind": "chat-load", "turns": [dict(t, ttft_s=2.0) for t in turns]}))

    args = ["report", "--ingest", str(burst), "--chat", str(chat), "--baseline", str(baseline),
            "--pg-peak", "260", "--max-connections", "270", "--scale-back-seconds", "800", "--scale-in-pods", "2"]
    assert st.main(args) == 0
    out = capsys.readouterr().out
    assert "Wartezeit p95" in out and "OK" in out and "VERFEHLT" not in out

    # Each threshold on its own: one miss turns the exit code to 1.
    misses = [
        ["--max-wait-p95", "40"],                       # p95 of 30..49 is 48
        ["--pg-peak", "268"],                            # > 270 - 3
        ["--scale-back-seconds", "841"],                 # > 600 + 2 x 120
        ["--ttft-factor", "1.0"],                        # p95 2.8 > 1.0 x 2.0
    ]
    for extra in misses:
        assert st.main(args + extra) == 1, extra
        assert "VERFEHLT" in capsys.readouterr().out

    # Waits counted only from the moment maxReplicas was reached (jobs 15..19 wait 34..30 s).
    assert st.main(args + ["--max-wait-p95", "40", "--wait-from", "2026-12-14T10:15:00+00:00"]) == 0
    capsys.readouterr()

    # A failed job and a lost attempt are aborted work.
    jobs = [job(i, 30) for i in range(19)] + [job(19, 30, status="FAILED")]
    burst.write_text(json.dumps({"kind": "ingest-burst", "jobs": jobs}))
    assert st.main(args) == 1
    jobs[-1] = job(19, 30, lost=1)
    burst.write_text(json.dumps({"kind": "ingest-burst", "jobs": jobs}))
    assert st.main(args) == 1
    burst.write_text(json.dumps({"kind": "ingest-burst", "jobs": [job(i, 30) for i in range(20)]}))

    # embedding_error at 1 % or more of the turns with retrieval fails.
    chat.write_text(json.dumps({"kind": "chat-load", "turns": turns[:-1] + [dict(turns[-1], embedding_error=True)]}))
    assert st.main(args) == 1
    capsys.readouterr()

    # A check without data is not a pass.
    chat.write_text(json.dumps({"kind": "chat-load", "turns": [dict(t, retrieval=False) for t in turns]}))
    assert st.main(args) == 1
    assert "keine Daten" in capsys.readouterr().out

    # Unreadable input is a usage error, not a verdict.
    assert st.main(["report", "--ingest", str(tmp_path / "missing.json")]) == 2


def test_report_needs_both_values_for_paired_checks(tmp_path, capsys):
    burst = tmp_path / "burst.json"
    burst.write_text(json.dumps({"kind": "ingest-burst", "jobs": [
        {"id": "j1", "status": "FINISHED", "queued_at": None, "wait_s": 10.0, "duration_s": 1.0, "recoveries": 0,
         "lost_causes": []}]}))
    assert st.main(["report", "--ingest", str(burst), "--pg-peak", "10"]) == 2
    assert "--max-connections" in capsys.readouterr().err
    assert st.main(["report", "--ingest", str(burst), "--scale-in-pods", "2"]) == 2
    assert st.main(["report"]) == 2


def test_job_summary_wait_skips_redelivered_attempts():
    job = {
        "id": "j1", "status": "FINISHED", "processing_info": {
            "execution": {"status": "finished", "duration_seconds": 42.5, "recoveries": 1},
            "attempts": [
                {"queue": "weave.ingest.ocr", "queued_at": "2026-12-14T10:00:00+00:00", "redelivered": False,
                 "started_at": "2026-12-14T10:01:30+00:00", "ended_at": "2026-12-14T10:02:00+00:00",
                 "outcome": "lost", "cause": "drained"},
                {"queue": "weave.ingest.ocr", "queued_at": None, "redelivered": True,
                 "started_at": "2026-12-14T10:05:00+00:00", "ended_at": "2026-12-14T10:06:00+00:00",
                 "outcome": "finished"},
            ],
        },
    }
    summary = st.summarize_job(job)
    assert summary == {
        "id": "j1", "status": "FINISHED", "queue": "weave.ingest.ocr", "queued_at": "2026-12-14T10:00:00+00:00",
        "started_at": "2026-12-14T10:01:30+00:00", "wait_s": 90.0, "duration_s": 42.5, "recoveries": 1,
        "lost_causes": ["drained"],
    }
    # Not claimed yet: no wait, nothing lost.
    pending = st.summarize_job({"id": "j2", "status": "PENDING", "processing_info": {"execution": {"status": "queued"}}})
    assert (pending["wait_s"], pending["lost_causes"], pending["queue"]) == (None, [], None)
    assert st.summarize_job({"id": "j3", "status": "PENDING", "processing_info": None})["wait_s"] is None


# --- HTTP-Bausteine ------------------------------------------------------------


def test_multipart_body_round_trips():
    body, content_type = st.multipart({"profile_id": "ppocrv6_tiny", "interactive": "true"},
                                      ("file", "scan-0001.pdf", b"%PDF-1.4\r\n--x\r\n"))
    message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + body)
    parts = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
    assert parts["profile_id"].get_content() == "ppocrv6_tiny"
    assert parts["interactive"].get_content() == "true"
    assert parts["file"].get_filename() == "scan-0001.pdf"
    assert parts["file"].get_payload(decode=True) == b"%PDF-1.4\r\n--x\r\n"


def _sse(*events: dict | str) -> bytes:
    out = []
    for event in events:
        out.append(event if isinstance(event, str) else f"data: {json.dumps(event)}\n\n")
    return "".join(out).encode()


def test_chat_turn_measures_ttft_and_reads_the_last_trace(server, monkeypatch):
    ticks = iter([0.0, 0.4, 3.0])  # request sent, first delta, done (the title after done is not awaited)
    monkeypatch.setattr(st, "_clock", lambda: next(ticks))
    final = {"timings_ms": {"ttft_ms": 1180.0, "total_ms": 2950.0},
             "retrieval": {"search": {"embedding_error": True, "rerank_error": False}}}
    server.route("POST", "/v1/chat/stream", _Response(200, _sse(
        ": keepalive\n\n",
        {"type": "trace", "trace": {"timings_ms": {"prepare_context_ms": 12.0}, "retrieval": None}},
        {"type": "delta", "text": "Hal"}, {"type": "delta", "text": "lo"},
        {"type": "trace", "trace": final}, {"type": "sources", "sources": []},
        {"type": "done", "message_id": 7}, {"type": "title", "title": "egal"},
    )))
    client = st.Client("http://api.test", API_TOKEN)
    turn = st.chat_turn(client, "support", "Wie lange dauert ein Upload?")
    assert turn == {"ok": True, "error": None, "ttft_s": 0.4, "total_s": 3.0, "server_ttft_ms": 1180.0,
                    "total_ms": 2950.0, "retrieval": True, "embedding_error": True, "rerank_error": False}
    sent = server.requests[0]
    assert json.loads(sent["body"]) == {"bot_id": "support", "message": "Wie lange dauert ein Upload?"}
    assert sent["headers"]["authorization"] == f"Bearer {API_TOKEN}"
    assert sent["headers"]["accept"] == "text/event-stream"


def test_chat_turn_errors(server, monkeypatch):
    monkeypatch.setattr(st, "_clock", lambda: 1.0)
    client = st.Client("http://api.test", API_TOKEN)

    server.route("POST", "/v1/chat/stream", _Response(200, _sse({"type": "error", "detail": "Runtime unreachable"})))
    turn = st.chat_turn(client, "support", "x")
    assert (turn["ok"], turn["error"], turn["ttft_s"]) == (False, "Runtime unreachable", None)

    # Ends without done or error: a silent drop.
    server.route("POST", "/v1/chat/stream", _Response(200, _sse({"type": "delta", "text": "a"})))
    turn = st.chat_turn(client, "support", "x")
    assert (turn["ok"], turn["error"]) == (False, "stream ended without done")

    server.route("POST", "/v1/chat/stream", lambda req: _http_error("http://api.test/v1/chat/stream", 429,
                                                                       '{"detail":"Rate limit exceeded"}'))
    turn = st.chat_turn(client, "support", "x")
    assert (turn["ok"], turn["error"]) == (False, "HTTP 429: Rate limit exceeded")
    assert turn["retrieval"] is False


# --- Ablaeufe ----------------------------------------------------------------------


def _ingest_routes(server, *, polls_until_done=2, fail_job=None):
    state = {"uploads": [], "polls": {}, "lock": threading.Lock()}
    server.route("POST", "/api/v1/collections", lambda req: _Response(201, {
        "collection_id": "c1", "slug": json.loads(req["body"])["slug"], "name": json.loads(req["body"])["name"]}))

    def upload(req):
        with state["lock"]:  # uploads run in parallel: hand out the ids atomically
            state["uploads"].append(req)
            n = len(state["uploads"])
        return _Response(201, {"job_id": f"job-{n}", "status": "PENDING"})

    server.route("POST", "/api/v1/collections/c1/upload", upload)
    server.route("POST", "/api/v1/collections/c1/start", lambda req: _Response(200, {"collection_id": "c1", "started_jobs": 3}))

    def poll(job_id):
        def handler(req):
            count = state["polls"][job_id] = state["polls"].get(job_id, 0) + 1
            done = count >= polls_until_done
            status = ("FAILED" if job_id == fail_job else "FINISHED") if done else "RUNNING"
            return _Response(200, {"id": job_id, "status": status, "processing_info": {
                "execution": {"duration_seconds": 3.0, "recoveries": 0} if done else {"status": "running"},
                "attempts": [{"queue": "weave.ingest.ocr", "queued_at": "2026-12-14T10:00:00+00:00",
                              "redelivered": False, "started_at": "2026-12-14T10:00:20+00:00",
                              "outcome": "finished" if done else "running"}]}})
        return handler

    for i in range(1, 4):
        server.route("GET", f"/api/v1/jobs/job-{i}", poll(f"job-{i}"))
    server.route("DELETE", "/api/v1/collections/c1", lambda req: _Response(200, {"status": "deleted"}))
    return state


def test_ingest_burst_uploads_starts_polls_and_cleans_up(server, tmp_path, monkeypatch):
    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 burst")
    out = tmp_path / "burst.json"
    state = _ingest_routes(server)

    code = st.main(["ingest-burst", "--ingest-url", "http://ingest.test/", "--files", str(pdf), "--count", "3",
                    "--name", "scale-test-a", "--out", str(out), "--poll-interval", "0"])
    assert code == 0
    create = json.loads(server.requests[0]["body"])
    assert create["name"] == "scale-test-a" and create["slug"] == "scale-test-a" and create["description"]
    # Three uploads of the same file under unique names (a repeated name with
    # the same content would be answered 409 as a duplicate), no profile: the
    # explicit start below queues them on the bulk lane.
    names = sorted(req["body"].split(b'filename="')[1].split(b'"')[0].decode() for req in state["uploads"])
    assert names == ["scan-0001.pdf", "scan-0002.pdf", "scan-0003.pdf"]
    assert all(b'name="profile_id"' not in req["body"] for req in state["uploads"])
    start = [req for req in server.requests if req["path"].endswith("/start")]
    assert [json.loads(req["body"]) for req in start] == [{"profile_id": "ppocrv6_tiny"}]
    delete = server.requests[-1]
    assert (delete["method"], delete["path"]) == ("DELETE", "/api/v1/collections/c1")
    assert delete["query"] == {"with_content": ["true"], "confirm_name": ["scale-test-a"]}
    assert all(req["headers"]["authorization"] == f"Bearer {INGEST_TOKEN}" for req in server.requests)
    # Origin guard: no Origin or Referer on writes.
    assert not any("origin" in req["headers"] or "referer" in req["headers"] for req in server.requests)

    result = json.loads(out.read_text())
    assert result["kind"] == "ingest-burst"
    assert [job["status"] for job in result["jobs"]] == ["FINISHED"] * 3
    assert result["jobs"][0]["wait_s"] == 20.0
    assert result["collection"] == {"id": "c1", "name": "scale-test-a", "deleted": True}


def test_ingest_burst_profile_on_upload_and_interactive_lane(server, tmp_path, monkeypatch):
    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 burst")
    state = _ingest_routes(server)
    code = st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf), "--count", "3",
                    "--name", "scale-test-b", "--out", str(tmp_path / "b.json"), "--poll-interval", "0",
                    "--queue-on-upload", "--interactive", "--profile", "ppocrv6_small", "--keep"])
    assert code == 0
    assert all(b'name="profile_id"\r\n\r\nppocrv6_small' in req["body"] for req in state["uploads"])
    assert all(b'name="interactive"\r\n\r\ntrue' in req["body"] for req in state["uploads"])
    assert not any(req["path"].endswith("/start") for req in server.requests)
    # --keep leaves the collection for inspection.
    assert not any(req["method"] == "DELETE" for req in server.requests)


def test_ingest_burst_cleans_up_after_a_timeout(server, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 burst")
    _ingest_routes(server, polls_until_done=10_000)
    ticks = iter(float(t) for t in range(0, 100_000, 50))
    monkeypatch.setattr(st, "_clock", lambda: next(ticks))
    out = tmp_path / "burst.json"
    code = st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf), "--count", "3",
                    "--name", "scale-test-c", "--out", str(out), "--poll-interval", "0", "--timeout", "120"])
    # The run is written and the collection removed; unfinished jobs are
    # aborted work in the report, not a crash here.
    assert code == 0
    assert server.requests[-1]["method"] == "DELETE"
    assert [job["status"] for job in json.loads(out.read_text())["jobs"]] == ["RUNNING"] * 3
    assert "nicht fertig" in capsys.readouterr().err


def test_chat_load_runs_the_turns_and_writes_them(server, tmp_path, monkeypatch):
    monkeypatch.setenv("WEAVE_API_TOKEN", API_TOKEN)
    final = {"timings_ms": {"ttft_ms": 900.0, "total_ms": 2000.0},
             "retrieval": {"search": {"embedding_error": False, "rerank_error": False}}}
    server.route("POST", "/v1/chat/stream", lambda req: _Response(200, _sse(
        {"type": "delta", "text": "a"}, {"type": "trace", "trace": final}, {"type": "done", "message_id": 1})))
    messages = tmp_path / "fragen.txt"
    messages.write_text("Erste Frage?\n\nZweite Frage?\n")
    out = tmp_path / "chat.json"
    code = st.main(["chat-load", "--api-url", "http://api.test", "--bot-id", "support", "--turns", "5",
                    "--concurrency", "2", "--message-file", str(messages), "--out", str(out)])
    assert code == 0
    sent = sorted(json.loads(req["body"])["message"] for req in server.requests)
    assert sent == ["Erste Frage?"] * 3 + ["Zweite Frage?"] * 2
    result = json.loads(out.read_text())
    assert result["kind"] == "chat-load" and len(result["turns"]) == 5
    assert all(turn["ok"] and turn["retrieval"] for turn in result["turns"])
    assert result["params"]["bot_id"] == "support"


def test_tokens_never_printed(server, tmp_path, monkeypatch, capsys):
    """Ein Fehler, dessen Text das Token zurueckspiegelt, gibt es weder auf der
    Konsole noch in der Ergebnisdatei wieder."""
    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    monkeypatch.setenv("WEAVE_API_TOKEN", API_TOKEN)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 burst")

    def echo(req):
        return _http_error("http://ingest.test" + req["path"], 401,
                           json.dumps({"detail": f"bad token {req['headers']['authorization']}"}))

    server.route("POST", "/api/v1/collections", echo)
    code = st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf), "--count", "1",
                    "--name", "scale-test-d", "--out", str(tmp_path / "burst.json")])
    assert code == 1

    server.route("POST", "/v1/chat/stream", lambda req: _http_error(
        "http://api.test/v1/chat/stream", 401, f"no: {req['headers']['authorization']}"))
    out = tmp_path / "chat.json"
    assert st.main(["chat-load", "--api-url", "http://api.test", "--bot-id", "b", "--turns", "2",
                    "--message", "Hallo", "--out", str(out)]) == 0

    # The token really was sent, so the check below is not vacuous.
    assert {req["headers"]["authorization"] for req in server.requests} == {
        f"Bearer {INGEST_TOKEN}", f"Bearer {API_TOKEN}"}
    captured = capsys.readouterr()
    for token in (INGEST_TOKEN, API_TOKEN):
        assert token not in captured.out and token not in captured.err
        assert token not in out.read_text()
    assert "***" in captured.err + out.read_text()


def test_missing_token_or_file_is_a_usage_error(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("WEAVE_INGEST_TOKEN", raising=False)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    assert st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf),
                    "--out", str(tmp_path / "x.json")]) == 2
    assert "WEAVE_INGEST_TOKEN" in capsys.readouterr().err

    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    assert st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(tmp_path / "fehlt.pdf"),
                    "--out", str(tmp_path / "x.json")]) == 2
    assert st.main(["ingest-burst", "--ingest-url", "ftp://ingest.test", "--files", str(pdf),
                    "--out", str(tmp_path / "x.json")]) == 2
    # A token sent in clear text to anything but this machine needs an explicit opt-in.
    assert st.main(["ingest-burst", "--ingest-url", "http://staging.example.com", "--files", str(pdf),
                    "--out", str(tmp_path / "x.json")]) == 2
    assert "--allow-http" in capsys.readouterr().err


@pytest.mark.parametrize("out", ["fehlt/x.json", "ordner", "datei/x.json", "gesperrt/x.json", "nur-lesen.json"])
def test_an_unusable_out_path_is_a_usage_error_before_any_request(server, tmp_path, monkeypatch, capsys, out):
    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    monkeypatch.setenv("WEAVE_API_TOKEN", API_TOKEN)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    (tmp_path / "ordner").mkdir()
    (tmp_path / "datei").write_text("alt")
    (tmp_path / "nur-lesen.json").write_text("alt")
    denied = {str(tmp_path / "gesperrt"), str(tmp_path / "nur-lesen.json")}
    (tmp_path / "gesperrt").mkdir()
    access = st.os.access
    monkeypatch.setattr(st.os, "access", lambda path, mode: str(path) not in denied and access(path, mode))
    for args in (["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf)],
                 ["chat-load", "--api-url", "http://api.test", "--bot-id", "b", "--message", "hi"]):
        assert st.main([*args, "--out", str(tmp_path / out)]) == 2
        assert "--out" in capsys.readouterr().err
    assert server.requests == []


def test_an_existing_out_file_is_not_emptied_by_the_check(tmp_path):
    out = tmp_path / "x.json"
    out.write_text("alt")
    st._require_out(str(out))
    st._require_out(str(tmp_path / "neu.json"))
    assert out.read_text() == "alt" and not (tmp_path / "neu.json").exists()


def test_files_from_a_directory_are_cycled(tmp_path):
    (tmp_path / "b.pdf").write_bytes(b"b")
    (tmp_path / "a.pdf").write_bytes(b"a")
    (tmp_path / "notes.txt").write_bytes(b"x")
    picked = st.pick_files([str(tmp_path)], 5)
    assert [(Path(src).name, name) for src, name in picked] == [
        ("a.pdf", "a-0001.pdf"), ("b.pdf", "b-0002.pdf"), ("a.pdf", "a-0003.pdf"),
        ("b.pdf", "b-0004.pdf"), ("a.pdf", "a-0005.pdf"),
    ]


def test_every_redaction_layer_holds_on_its_own(tmp_path, monkeypatch):
    """Fehlertext, Ergebnisdatei und Token-Quelle schwaerzen jeweils fuer sich;
    faellt eine Schicht weg, haelt keine andere den Test gruen."""
    secret = "layer-secret-token-0987654321"
    monkeypatch.setattr(st, "_SECRETS", set())
    monkeypatch.setenv("SCALE_LAYER_TOKEN", secret)
    assert st._token("SCALE_LAYER_TOKEN") == secret
    assert st._redact(f"x {secret} y") == "x *** y"  # registered by the token source alone

    monkeypatch.setattr(st, "_SECRETS", {secret})
    assert secret not in str(st.HttpError(401, f"echo {secret}"))

    out = tmp_path / "r.json"
    st._write(str(out), {"note": f"echo {secret}"})
    assert secret not in out.read_text() and "***" in out.read_text()


# --- Befunde aus dem Review ---------------------------------------------------------


def _burst_file(tmp_path, jobs):
    path = tmp_path / "burst.json"
    path.write_text(json.dumps({"kind": "ingest-burst", "jobs": jobs}))
    return str(path)


def test_wait_from_counts_only_the_wait_after_it(tmp_path, capsys):
    """Ein Sammlungsstart reiht alle Auftraege auf einmal ein, lange bevor der Pool
    maxReplicas erreicht: gezaehlt wird die Wartezeit ab --wait-from, nur fuer
    Auftraege, die danach geclaimt wurden."""
    jobs = [{"id": f"j{i}", "status": "FINISHED", "queued_at": "2026-12-14T10:00:00+00:00",
             "started_at": f"2026-12-14T10:{i:02d}:00+00:00", "wait_s": i * 60.0, "lost_causes": []}
            for i in range(1, 21)]
    burst = _burst_file(tmp_path, jobs)
    # From the first publish every job waited up to 20 min: a miss.
    assert st.main(["report", "--ingest", burst]) == 1
    capsys.readouterr()
    # From 10:18 on: jobs 18..20, waiting 0, 60 and 120 s.
    assert st.main(["report", "--ingest", burst, "--wait-from", "2026-12-14T10:18:00Z"]) == 0
    assert "3 Auftraege ab 2026-12-14T10:18:00Z" in capsys.readouterr().out
    assert st.main(["report", "--ingest", burst, "--wait-from", "2026-12-14T10:18:00Z", "--max-wait-p95", "119"]) == 1
    capsys.readouterr()
    # Unreadable or without a time zone: a usage error, never a silently unfiltered report.
    assert st.main(["report", "--ingest", burst, "--wait-from", "14:05"]) == 2
    assert st.main(["report", "--ingest", burst, "--wait-from", "2026-12-14T10:18:00"]) == 2
    assert "Zeitzone" in capsys.readouterr().err


def test_allowed_lost_causes_do_not_count(tmp_path, capsys):
    jobs = [{"id": "j1", "status": "FINISHED", "wait_s": 1.0, "lost_causes": ["drained", "drained"]},
            {"id": "j2", "status": "FINISHED", "wait_s": 1.0, "lost_causes": ["heartbeat_stale"]}]
    burst = _burst_file(tmp_path, jobs)
    assert st.main(["report", "--ingest", burst, "--allowed-lost-causes", "drained"]) == 1
    assert st.main(["report", "--ingest", burst, "--allowed-lost-causes", "drained,heartbeat_stale"]) == 0
    assert "drained x2, heartbeat_stale x1 (erlaubt: drained, heartbeat_stale)" in capsys.readouterr().out


def test_upload_failure_still_deletes_the_collection(server, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 burst")
    _ingest_routes(server)
    server.route("POST", "/api/v1/collections/c1/upload",
                 lambda req: _http_error("http://ingest.test/api/v1/collections/c1/upload", 413, '{"detail":"File too large"}'))
    out = tmp_path / "burst.json"
    assert st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf), "--count", "2",
                    "--name", "scale-test-e", "--out", str(out), "--poll-interval", "0"]) == 1
    assert server.requests[-1]["method"] == "DELETE"
    assert json.loads(out.read_text())["collection"]["deleted"] is True
    assert "HTTP 413: File too large" in capsys.readouterr().err


def test_polling_survives_transient_errors_and_gives_up_on_persistent_ones(server, tmp_path, monkeypatch):
    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 burst")
    _ingest_routes(server)
    finished = server.routes[("GET", "/api/v1/jobs/job-1")]
    hiccups = {"left": 2}

    def flaky(req):
        if hiccups["left"]:
            hiccups["left"] -= 1
            return _http_error("http://ingest.test/api/v1/jobs/job-1", 503, "busy")
        return finished(req)

    server.route("GET", "/api/v1/jobs/job-1", flaky)
    out = tmp_path / "burst.json"
    assert st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf), "--count", "3",
                    "--name", "scale-test-f", "--out", str(out), "--poll-interval", "0"]) == 0
    assert [job["status"] for job in json.loads(out.read_text())["jobs"]] == ["FINISHED"] * 3

    # The backend stays away: after MAX_FAILED_POLL_ROUNDS rounds without any
    # answer the run ends, writes what it knows and still cleans up.
    server.requests.clear()  # the upload counter goes on: this run gets job-4..job-6
    for i in range(1, 4):
        server.route("GET", f"/api/v1/jobs/job-{i + 3}", lambda req: urllib.error.URLError("connection refused"))
    assert st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf), "--count", "3",
                    "--name", "scale-test-g", "--out", str(out), "--poll-interval", "0"]) == 1
    gets = [req for req in server.requests if req["method"] == "GET"]
    assert len(gets) == 3 * st.GET_ATTEMPTS * st.MAX_FAILED_POLL_ROUNDS
    assert server.requests[-1]["method"] == "DELETE"
    assert [job["status"] for job in json.loads(out.read_text())["jobs"]] == ["PENDING"] * 3


class _BrokenStream(_Response):
    def __iter__(self):
        yield b'data: {"type": "delta", "text": "a"}\n'
        raise http.client.IncompleteRead(b"partial")


def test_a_stream_cut_mid_chunk_is_a_failed_turn_not_a_crash(server, tmp_path, monkeypatch):
    monkeypatch.setenv("WEAVE_API_TOKEN", API_TOKEN)
    server.route("POST", "/v1/chat/stream", lambda req: _BrokenStream(200, b""))
    out = tmp_path / "chat.json"
    assert st.main(["chat-load", "--api-url", "http://api.test", "--bot-id", "b", "--turns", "2",
                    "--message", "Hallo", "--out", str(out)]) == 0
    turns = json.loads(out.read_text())["turns"]
    assert [(t["ok"], t["error"]) for t in turns] == [(False, "stream broke: IncompleteRead")] * 2
    assert all(t["ttft_s"] is not None for t in turns)


def test_redirects_are_refused():
    """urllib truege das Authorization-Header zur neuen Adresse; das Skript folgt keiner Weiterleitung."""
    handler = st._NoRedirect()
    request = urllib.request.Request("https://ingest.example/api/v1/jobs/x")
    request.add_header("Authorization", "Bearer secret")
    assert handler.redirect_request(request, None, 302, "Found", {}, "http://evil.example/") is None
    assert any(isinstance(h, st._NoRedirect) for h in st.urlopen.__self__.handlers)


@pytest.mark.parametrize("host, local", [
    ("localhost", True), ("127.0.0.1", True), ("::1", True), ("api.test", True), ("app.localhost", True),
    # A single label may be completed by a search domain to a host on the network.
    ("weave-api", False), ("staging", False), ("167772165", False),
    ("2001:db8::5", False), ("127.example.com", False), ("10.0.0.5", False), ("staging.example.com", False),
])
def test_only_this_machine_and_local_names_may_use_plain_http(host, local):
    assert st._is_local(host) is local


def test_a_token_cut_by_the_error_length_limit_is_still_redacted(server, monkeypatch):
    client = st.Client("http://ingest.test", INGEST_TOKEN)
    padding = "x" * 280
    server.route("GET", "/api/v1/jobs/x", lambda req: _http_error(
        "http://ingest.test/api/v1/jobs/x", 400, f"{padding}{req['headers']['authorization']}"))
    with pytest.raises(st.HttpError) as caught:
        client.call("GET", "/api/v1/jobs/x")
    assert INGEST_TOKEN[:12] not in str(caught.value)


def test_interactive_needs_queue_on_upload(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    assert st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf), "--interactive",
                    "--out", str(tmp_path / "x.json")]) == 2
    assert "--queue-on-upload" in capsys.readouterr().err


def test_only_transient_get_errors_are_retried(server):
    """5xx, 429 und Verbindungsfehler werden wiederholt, ein 4xx nicht, ein POST nie."""
    client = st.Client("http://ingest.test", INGEST_TOKEN)
    server.route("GET", "/api/v1/jobs/gone", lambda req: _http_error("http://ingest.test/api/v1/jobs/gone", 404,
                                                                      '{"detail":"Job not found"}'))
    with pytest.raises(st.HttpError, match="HTTP 404: Job not found"):
        client.call("GET", "/api/v1/jobs/gone")
    server.route("GET", "/api/v1/jobs/busy", lambda req: _http_error("http://ingest.test/api/v1/jobs/busy", 429, "slow down"))
    with pytest.raises(st.HttpError):
        client.call("GET", "/api/v1/jobs/busy")
    server.route("POST", "/api/v1/collections", lambda req: _http_error("http://ingest.test/api/v1/collections", 503, "x"))
    with pytest.raises(st.HttpError):
        client.call("POST", "/api/v1/collections", json_body={})
    assert [r["path"].rsplit("/", 1)[-1] for r in server.requests] == ["gone"] + ["busy"] * st.GET_ATTEMPTS + ["collections"]


def test_an_unreadable_job_keeps_its_state_while_the_others_answer(server, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 burst")
    _ingest_routes(server)
    finished = server.routes[("GET", "/api/v1/jobs/job-1")]
    # One whole round of attempts fails for job-1, the next round reads it.
    hiccups = {"left": st.GET_ATTEMPTS}

    def flaky(req):
        if hiccups["left"]:
            hiccups["left"] -= 1
            return _http_error("http://ingest.test/api/v1/jobs/job-1", 502, "bad gateway")
        return finished(req)

    server.route("GET", "/api/v1/jobs/job-1", flaky)
    out = tmp_path / "burst.json"
    assert st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf), "--count", "3",
                    "--name", "scale-test-h", "--out", str(out), "--poll-interval", "0"]) == 0
    assert "1 Auftraege nicht lesbar: HTTP 502: bad gateway" in capsys.readouterr().err
    assert [job["status"] for job in json.loads(out.read_text())["jobs"]] == ["FINISHED"] * 3


def test_retries_stop_at_the_deadline(server, monkeypatch):
    now = {"t": 100.0}
    monkeypatch.setattr(st, "_clock", lambda: now["t"])
    slept = []
    monkeypatch.setattr(st, "_sleep", slept.append)
    server.route("GET", "/api/v1/jobs/x", lambda req: _http_error("http://ingest.test/api/v1/jobs/x", 503, "x"))
    client = st.Client("http://ingest.test", INGEST_TOKEN)
    with pytest.raises(st.HttpError):
        client.call("GET", "/api/v1/jobs/x", deadline=101.0)
    # No backoff past the deadline, and the attempt waited at most until it.
    assert (len(server.requests), slept) == (1, [])
    assert server.requests[0]["timeout"] == 1.0
    with pytest.raises(st.HttpError):
        client.call("GET", "/api/v1/jobs/x", deadline=1000.0)
    assert slept == [2, 4] and server.requests[-1]["timeout"] == st.HTTP_TIMEOUT


def test_report_can_skip_checks(tmp_path, capsys):
    chat = tmp_path / "chat.json"
    chat.write_text(json.dumps({"kind": "chat-load", "turns": [
        {"ok": True, "ttft_s": 9.0, "retrieval": False, "embedding_error": False}] * 3}))
    # Without a searching turn the embedding check has no data and fails ...
    assert st.main(["report", "--chat", str(chat)]) == 1
    capsys.readouterr()
    # ... unless the step does not ask for it.
    assert st.main(["report", "--chat", str(chat), "--skip", "embedding"]) == 0
    assert "embedding_error" not in capsys.readouterr().out
    assert st.main(["report", "--chat", str(chat), "--skip", "embedding,nonsense"]) == 2
    assert st.main(["report", "--chat", str(chat), "--skip", "embedding,chat-errors,ttft"]) == 2


@pytest.mark.parametrize("extra", [["--upload-concurrency", "0"], ["--poll-concurrency", "0"],
                                   ["--poll-interval", "-1"], ["--timeout", "0"]])
def test_bad_burst_settings_are_usage_errors_before_anything_is_created(server, tmp_path, monkeypatch, extra):
    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    assert st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf),
                    "--out", str(tmp_path / "x.json"), *extra]) == 2
    assert server.requests == []


def test_rounds_where_other_jobs_answer_do_not_count_towards_the_abort(server, tmp_path, monkeypatch):
    """Nur Runden ganz ohne Antwort zaehlen gegen den Abbruch; ein einzelner
    unlesbarer Auftrag beendet den Lauf nicht, solange andere antworten."""
    monkeypatch.setenv("WEAVE_INGEST_TOKEN", INGEST_TOKEN)
    monkeypatch.setattr(st, "MAX_FAILED_POLL_ROUNDS", 2)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 burst")
    _ingest_routes(server)
    finished = server.routes[("GET", "/api/v1/jobs/job-1")]
    hiccups = {"left": 3 * st.GET_ATTEMPTS}  # three rounds; in two of them the others still answer

    def flaky(req):
        if hiccups["left"]:
            hiccups["left"] -= 1
            return _http_error("http://ingest.test/api/v1/jobs/job-1", 502, "bad gateway")
        return finished(req)

    server.route("GET", "/api/v1/jobs/job-1", flaky)
    out = tmp_path / "burst.json"
    assert st.main(["ingest-burst", "--ingest-url", "http://ingest.test", "--files", str(pdf), "--count", "3",
                    "--name", "scale-test-i", "--out", str(out), "--poll-interval", "0"]) == 0
    assert [job["status"] for job in json.loads(out.read_text())["jobs"]] == ["FINISHED"] * 3
