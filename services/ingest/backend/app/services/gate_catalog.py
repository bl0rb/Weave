"""The measurement gates of the admin "Benchmark" area (docs/betrieb.md section 13.1).

Every change of Phase 5 in docs/plan-aufgaben-pods.md is bound to a gate: a
measured value and a threshold. This catalog lists each gate once, with
where its numbers come from:

- ``measured``: Weave-Ingest computes it from its own database. The SQL is
  the query of section 13.1, word for word (tests/test_gate_catalog.py
  compares both, so the documentation and the admin area cannot drift).
- ``partial``: the database part is measured here; the rest (kubectl top,
  pod events, cgroup counters) needs the command in section 13.1.
- ``staging``: measurable, but the gate only holds under the staging
  conditions the plan names (e.g. CELERY_MAX_TASKS_PER_CHILD=1000); the
  value is shown, never judged.
- ``sampler``: sampled by the browser from the admin system status (P4-05).
- ``command``: Ingest cannot reach the data (chat traces in weave_api,
  service logs, the cluster); the admin area names the section with the
  command.

Gate queries exclude profile comparisons and test runs
(``benchmark_run_id IS NULL``): they measure production work only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Literal

from app.core.config import settings

Kind = Literal['measured', 'partial', 'staging', 'sampler', 'command']
# ok: no action; triggered: the threshold is reached, the Phase 5 change is due;
# attention: a guideline is exceeded (no Phase 5 change behind it);
# insufficient: too little data for a verdict; info: values without a threshold here.
Status = Literal['ok', 'triggered', 'attention', 'insufficient', 'info', 'staging_only']

Rows = list[dict]


@dataclass(frozen=True)
class Verdict:
    status: Status
    values: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Gate:
    id: str
    group: Literal['ocr', 'vl', 'memory', 'queues', 'knowledge', 'chat', 'database', 'resources']
    plan: tuple[str, ...]
    kind: Kind
    # Bold paragraph title in docs/betrieb.md section 13 / 13.1.
    section: str
    queries: tuple[str, ...] = ()
    evaluate: Callable[[list[Rows]], Verdict] | None = None


MEMORY_SQL = '''\
-- Ingest-Datenbank
SELECT processing_info->'settings'->>'profile_id' AS profil,
       count(*) AS auftraege,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (processing_info->'execution'->'worker_memory'->>'rss_peak_mb')::numeric) AS rss_peak_p95_mb,
       percentile_cont(0.99) WITHIN GROUP (ORDER BY (processing_info->'execution'->'worker_memory'->>'rss_peak_mb')::numeric) AS rss_peak_p99_mb,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (processing_info->'execution'->'worker_memory'->>'rss_peak_mb')::numeric)
         FILTER (WHERE (processing_info->'execution'->'worker_memory'->>'ocr_jobs_in_child')::int = 1) AS rss_peak_p95_erster_auftrag_mb,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (processing_info->'execution'->'pipeline_load'->>'load_seconds')::numeric)
         FILTER (WHERE processing_info->'execution'->'pipeline_load'->>'cache_hit' = 'false') AS laden_p50_s,
       count(*) FILTER (WHERE processing_info->'execution'->'pipeline_load'->>'cache_hit' = 'false') AS ladevorgaenge,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (processing_info->'execution'->>'duration_seconds')::numeric)
         FILTER (WHERE status = 'FINISHED') AS dauer_p50_s
FROM jobs
WHERE status IN ('FINISHED', 'FAILED') AND benchmark_run_id IS NULL
  AND (processing_info->'execution'->>'finished_at')::timestamptz > now() - interval '7 days'
  AND processing_info->'execution' ? 'worker_memory'
GROUP BY 1 ORDER BY 1;
'''

DURATION_SQL = '''\
SELECT processing_info->'settings'->>'profile_id' AS profil,
       width_bucket((processing_info->'execution'->>'page_count')::int, 0, 200, 8) AS seitenklasse,
       count(*) FILTER (WHERE status = 'FINISHED') AS fertig,
       count(*) FILTER (WHERE processing_info->'execution'->>'failure_kind' IN ('soft_time_limit', 'hard_time_limit')) AS am_limit,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (processing_info->'execution'->>'duration_seconds')::numeric)
         FILTER (WHERE status = 'FINISHED') AS dauer_p50_s,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (processing_info->'execution'->>'duration_seconds')::numeric)
         FILTER (WHERE status = 'FINISHED') AS dauer_p95_s
FROM jobs
WHERE status IN ('FINISHED', 'FAILED') AND benchmark_run_id IS NULL
  AND coalesce((processing_info->'execution'->>'finished_at')::timestamptz, updated_at) > now() - interval '7 days'
GROUP BY 1, 2 ORDER BY 1, 2;
'''

QUEUE_WAIT_SQL = '''\
SELECT a->>'queue' AS queue,
       processing_info->'settings'->>'profile_id' AS profil,
       count(*) AS versuche,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM (a->>'started_at')::timestamptz - (a->>'queued_at')::timestamptz)) AS warten_p50_s,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM (a->>'started_at')::timestamptz - (a->>'queued_at')::timestamptz)) AS warten_p95_s
FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
WHERE updated_at > now() - interval '7 days' AND benchmark_run_id IS NULL
  AND (a->>'queued_at')::timestamptz > now() - interval '7 days'
  AND a->>'started_at' IS NOT NULL
  AND coalesce((a->>'redelivered')::boolean, false) = false
GROUP BY 1, 2 ORDER BY 1, 2;
'''

BULK_VS_BULK_SQL = '''\
WITH v AS (
  SELECT processing_info->'settings'->>'collection_id' AS sammlung,
         (a->>'queued_at')::timestamptz AS eingereiht,
         (a->>'started_at')::timestamptz AS begonnen
  FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
  WHERE updated_at > now() - interval '7 days' AND benchmark_run_id IS NULL
    AND a->>'queue' = 'weave.ingest.ocr'
    AND (a->>'queued_at')::timestamptz > now() - interval '7 days'
    AND a->>'started_at' IS NOT NULL
    AND coalesce((a->>'redelivered')::boolean, false) = false),
starts AS (
  SELECT sammlung, date_trunc('minute', eingereiht) AS minute, count(*) AS groesse,
         min(eingereiht) AS von, max(begonnen) AS bis
  FROM v GROUP BY 1, 2)
SELECT count(*) AS kleine_auftraege,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM v.begonnen - v.eingereiht)) / 60 AS warten_p95_min
FROM v JOIN starts s ON s.sammlung IS NOT DISTINCT FROM v.sammlung AND s.minute = date_trunc('minute', v.eingereiht)
WHERE s.groesse <= 10
  AND EXISTS (SELECT 1 FROM starts g WHERE g.groesse > 100 AND g.von < v.eingereiht AND g.bis > v.eingereiht);
'''

VL_SHARE_SQL = '''\
SELECT round(100 * sum(dauer) FILTER (WHERE vl) / nullif(sum(dauer), 0), 1) AS vl_anteil_prozent,
       count(*) FILTER (WHERE vl) AS vl_auftraege, count(*) AS auftraege
FROM (SELECT (processing_info->'execution'->>'duration_seconds')::numeric AS dauer,
             (processing_info->'settings'->>'profile_id' = 'openai_vision'
              OR processing_info->'settings'->>'profile_id' LIKE 'vl:%') AS vl
      FROM jobs
      WHERE status IN ('FINISHED', 'FAILED') AND benchmark_run_id IS NULL
        AND processing_info->'execution' ? 'duration_seconds'
        AND (processing_info->'execution'->>'finished_at')::timestamptz > now() - interval '7 days') AS t;
'''

OCR_WAIT_P95_SQL = '''\
SELECT count(*) AS versuche,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM (a->>'started_at')::timestamptz - (a->>'queued_at')::timestamptz)) / 60 AS warten_p95_min
FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
WHERE updated_at > now() - interval '7 days' AND benchmark_run_id IS NULL
  AND a->>'queue' = 'weave.ingest.ocr'
  AND (a->>'queued_at')::timestamptz > now() - interval '7 days'
  AND a->>'started_at' IS NOT NULL
  AND coalesce((a->>'redelivered')::boolean, false) = false;
'''

VL_LATENCY_SQL = '''\
SELECT coalesce(processing_info->'settings'->>'vl_connection_id', processing_info->'settings'->>'profile_id') AS verbindung,
       count(*) AS auftraege,
       sum((processing_info->'execution'->'vl_timing'->>'pages')::int) AS seiten,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (processing_info->'execution'->'vl_timing'->>'seconds_total')::numeric
         / nullif((processing_info->'execution'->'vl_timing'->>'pages')::numeric, 0)) AS s_je_seite_p95
FROM jobs
WHERE processing_info->'execution' ? 'vl_timing' AND benchmark_run_id IS NULL
  AND created_at > now() - interval '30 days'
GROUP BY 1 ORDER BY 1;
'''

VL_LOST_PAGES_SQL = '''\
SELECT round(100.0 * sum((e->>'vl_pages_done')::int) FILTER (WHERE status = 'FAILED')
             / nullif(sum(coalesce((e->>'vl_pages_done')::int, (e->'vl_timing'->>'pages')::int)), 0), 1) AS verlorene_seiten_prozent,
       round(100.0 * count(*) FILTER (WHERE status = 'FAILED' AND (e->>'vl_pages_done')::int >= 20)
             / nullif(count(*), 0), 1) AS abbrueche_nach_20_seiten_prozent
FROM (SELECT status, processing_info->'execution' AS e FROM jobs
      WHERE (processing_info->'execution' ? 'vl_timing' OR processing_info->'execution' ? 'vl_pages_done')
        AND benchmark_run_id IS NULL AND created_at > now() - interval '30 days') AS t;
'''

M2_SLOPE_SQL = '''\
SELECT processing_info->'settings'->>'profile_id' AS profil,
       count(*) AS auftraege,
       round(regr_slope((e->'worker_memory'->>'rss_mb')::float8, (e->'worker_memory'->>'ocr_jobs_in_child')::float8)::numeric, 2) AS mb_je_auftrag,
       round(regr_intercept((e->'worker_memory'->>'rss_mb')::float8, (e->'worker_memory'->>'ocr_jobs_in_child')::float8)::numeric) AS ruhe_mb,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (e->'worker_memory'->>'rss_peak_mb')::numeric) AS rss_peak_p95_mb
FROM (SELECT processing_info, processing_info->'execution' AS e FROM jobs
      WHERE status = 'FINISHED' AND benchmark_run_id IS NULL AND processing_info->'execution' ? 'worker_memory'
        AND (processing_info->'execution'->>'finished_at')::timestamptz > now() - interval '2 days') AS t
GROUP BY 1 ORDER BY 1;
'''

FALLBACK_SQL = '''\
SELECT e->>'engine' AS engine, coalesce(e->>'fallback_reason', '-') AS grund, count(*) AS auftraege,
       round(100.0 * count(*) / sum(count(*)) OVER (), 2) AS prozent_der_pdf
FROM (SELECT processing_info->'execution' AS e FROM jobs
      WHERE status = 'FINISHED' AND benchmark_run_id IS NULL AND lower(original_filename) LIKE '%.pdf'
        AND (processing_info->'execution'->>'finished_at')::timestamptz > now() - interval '7 days') AS t
GROUP BY 1, 2 ORDER BY 3 DESC;
'''

LOSSES_SQL = '''\
SELECT date_trunc('day', (a->>'started_at')::timestamptz) AS tag, a->>'cause' AS ursache,
       processing_info->'settings'->>'profile_id' AS profil,
       count(*) AS verluste, count(DISTINCT a->>'host') AS pods
FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
WHERE updated_at > now() - interval '7 days' AND benchmark_run_id IS NULL
  AND (a->>'started_at')::timestamptz > now() - interval '7 days' AND a->>'outcome' = 'lost'
GROUP BY 1, 2, 3 ORDER BY 1, 2, 3;
'''

COLD_START_SQL = '''\
WITH v AS (
  SELECT a->>'host' AS pod, processing_info->'settings'->>'profile_id' AS profil, a->>'outcome' AS ergebnis,
         benchmark_run_id IS NULL AS echt, (a->>'started_at')::timestamptz AS begonnen,
         extract(epoch FROM (a->>'ended_at')::timestamptz - (a->>'started_at')::timestamptz) AS dauer_s,
         row_number() OVER (PARTITION BY a->>'host' ORDER BY (a->>'started_at')::timestamptz) AS nr,
         min((a->>'started_at')::timestamptz) OVER (PARTITION BY a->>'host') AS erster_claim
  FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
  WHERE a->>'started_at' IS NOT NULL)
SELECT profil,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY dauer_s) FILTER (WHERE nr = 1) AS erster_p50_s,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY dauer_s) FILTER (WHERE nr > 1) AS folgende_p50_s,
       count(*) FILTER (WHERE nr = 1) AS pods
FROM v
WHERE ergebnis = 'finished' AND echt AND erster_claim > now() - interval '7 days'
GROUP BY 1 ORDER BY 1;
'''

TICK_LATENESS_SQL = '''\
WITH fenster AS (SELECT now() - interval '2 hours' AS von, now() AS bis, 30 AS tick_s),
spaet AS (
  SELECT substring(message FROM 'started ([0-9]+) s late')::numeric AS s
  FROM worker_log_entries, fenster
  WHERE message LIKE 'publication tick started % s late%' AND created_at BETWEEN von AND bis)
SELECT round(gelaufen) AS gelaufene_ticks,
       (SELECT count(*) FROM spaet) AS verspaetet,
       (SELECT count(*) FROM spaet WHERE s > 2 * tick_s) AS ueber_2x,
       round(100.0 * (SELECT count(*) FROM spaet WHERE s > 2 * tick_s) / nullif(gelaufen, 0), 2) AS ueber_2x_prozent,
       (SELECT max(s) FROM spaet) AS max_s
FROM fenster,
     LATERAL (SELECT (extract(epoch FROM bis - von) - (SELECT coalesce(sum(s), 0) FROM spaet)) / tick_s AS gelaufen) AS g;
'''

WITHDRAWALS_SQL = '''\
SELECT count(*) FILTER (WHERE attempts > 1 OR (status = 'pending' AND error_message IS NOT NULL)) AS mit_wiederholung,
       count(*) AS rueckzuege
FROM knowledge_withdrawals
WHERE created_at > now() - interval '7 days';
'''

CONNECTIONS_SQL = '''\
SELECT current_setting('max_connections')::int AS max_connections,
       count(*) FILTER (WHERE datname IS NOT NULL) AS sitzungen
FROM pg_stat_activity;
'''

OCR_THROUGHPUT_SQL = '''\
SELECT a->>'host' AS pod,
       round(sum((processing_info->'execution'->>'page_count')::numeric)
             / nullif(sum(extract(epoch FROM (a->>'ended_at')::timestamptz - (a->>'started_at')::timestamptz)), 0), 3) AS seiten_je_s
FROM jobs, jsonb_array_elements(processing_info->'attempts') AS a
WHERE a->>'outcome' = 'finished' AND updated_at > now() - interval '1 day' AND benchmark_run_id IS NULL
  AND (a->>'started_at')::timestamptz > now() - interval '1 day'
GROUP BY 1 ORDER BY 1;
'''

# --- evaluation (thresholds from docs/plan-aufgaben-pods.md "## Mess-Gates") ---

# A profile's sample counts from this many jobs on (P5-03, P5-04, M1).
MIN_JOBS_PER_PROFILE = 20


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _duration(results: list[Rows]) -> Verdict:
    rows = results[0]
    if not rows:
        return Verdict('insufficient')
    soft = settings.celery_task_soft_time_limit_seconds
    at_limit = sum(int(row.get('am_limit') or 0) for row in rows)
    slow = [row for row in rows if (_num(row.get('dauer_p95_s')) or 0) > soft / 2]
    status: Status = 'attention' if at_limit or slow else 'ok'
    return Verdict(status, {'am_limit': at_limit, 'klassen_ueber_halbem_soft_limit': len(slow), 'soft_limit_s': soft})


def _info(results: list[Rows]) -> Verdict:
    return Verdict('info' if results[0] else 'insufficient')


def _bulk_vs_bulk(results: list[Rows]) -> Verdict:
    row = results[0][0] if results[0] else {}
    small, p95 = int(row.get('kleine_auftraege') or 0), _num(row.get('warten_p95_min'))
    if not small or p95 is None:
        return Verdict('insufficient', {'kleine_auftraege': small})
    return Verdict('triggered' if p95 > 30 else 'ok', {'kleine_auftraege': small, 'warten_p95_min': p95})


def _vl_share(results: list[Rows]) -> Verdict:
    share_row = results[0][0] if results[0] else {}
    wait_row = results[1][0] if results[1] else {}
    jobs = int(share_row.get('auftraege') or 0)
    share, p95 = _num(share_row.get('vl_anteil_prozent')), _num(wait_row.get('warten_p95_min'))
    values = {'vl_anteil_prozent': share, 'vl_auftraege': int(share_row.get('vl_auftraege') or 0),
              'auftraege': jobs, 'warten_p95_min': p95}
    if not jobs or ((share or 0) > 25 and p95 is None):
        return Verdict('insufficient', values)
    return Verdict('triggered' if (share or 0) > 25 and p95 > 15 else 'ok', values)


def _vl_latency(results: list[Rows]) -> Verdict:
    ready = [row for row in results[0]
             if (int(row.get('auftraege') or 0) >= 50 or int(row.get('seiten') or 0) >= 500)
             and _num(row.get('s_je_seite_p95')) is not None]
    if not ready:
        return Verdict('insufficient', {'verbindungen': len(results[0])})
    p95s = [_num(row['s_je_seite_p95']) for row in ready]
    spread = max(p95s) / min(p95s) if min(p95s) else None
    return Verdict('triggered', {
        'verbindungen_mit_stichprobe': len(ready),
        'schaetzwert_s_je_seite': round(max(p95s) * 1.25, 2),
        'spreizung': round(spread, 2) if spread is not None else None,
        'wert_je_verbindung_noetig': spread is not None and spread > 2,
    })


def _vl_lost_pages(results: list[Rows]) -> Verdict:
    row = results[0][0] if results[0] else {}
    lost, aborted = _num(row.get('verlorene_seiten_prozent')), _num(row.get('abbrueche_nach_20_seiten_prozent'))
    values = {'verlorene_seiten_prozent': lost, 'abbrueche_nach_20_seiten_prozent': aborted}
    if lost is None and aborted is None:
        return Verdict('insufficient', values)
    return Verdict('triggered' if (lost or 0) > 2 or (aborted or 0) > 5 else 'ok', values)


# P5-03: the OCR limit follows the heaviest default profile, so each of these
# needs its own sample (structurev3 counts once, in any size).
DEFAULT_PROFILES = ('ppocrv6_tiny', 'ppocrv6_small', 'ppocrv6_medium')


def _ready_profiles(rows: Rows) -> Rows:
    return [row for row in rows if int(row.get('auftraege') or 0) >= MIN_JOBS_PER_PROFILE]


def _memory(results: list[Rows]) -> Verdict:
    ready = [row for row in _ready_profiles(results[0]) if _num(row.get('rss_peak_p99_mb')) is not None]
    names = {str(row.get('profil')) for row in ready}
    missing = [name for name in DEFAULT_PROFILES if name not in names]
    if not any(name.endswith('_structurev3') for name in names):
        missing.append('*_structurev3')
    if missing:
        return Verdict('insufficient', {'fehlende_profile': missing, 'mindestens_auftraege': MIN_JOBS_PER_PROFILE})
    heaviest = max(ready, key=lambda row: _num(row['rss_peak_p99_mb']))
    p99 = _num(heaviest['rss_peak_p99_mb'])
    limit = round(p99 * 1.3)
    return Verdict('triggered', {
        'profil': heaviest.get('profil'), 'rss_peak_p99_mb': round(p99), 'limits_memory_vorschlag_mb': limit,
        # Above 8 GiB there is no default limit, but a required setting (P5-03).
        'ohne_vorgabelimit': limit > 8192,
    })


def _pipeline_load(results: list[Rows]) -> Verdict:
    """M1/P5-04 is the PP-StructureV3 pipeline cache; PaddleOCR-VL caches per process already.
    The sample is the number of pipeline builds (cache misses), not of jobs. The golden
    comparison on 5 reference documents stays a manual step."""
    ready = [row for row in results[0]
             if str(row.get('profil') or '').endswith('_structurev3')
             and int(row.get('ladevorgaenge') or 0) >= MIN_JOBS_PER_PROFILE
             and _num(row.get('laden_p50_s')) is not None and _num(row.get('dauer_p50_s'))]
    if not ready:
        return Verdict('insufficient', {'mindestens_ladevorgaenge': MIN_JOBS_PER_PROFILE})
    due = [row.get('profil') for row in ready
           if _num(row['laden_p50_s']) >= 2 or _num(row['laden_p50_s']) >= 0.1 * _num(row['dauer_p50_s'])]
    return Verdict('triggered' if due else 'ok', {'profile_mit_ladeanteil': due, 'profile_gemessen': len(ready)})


def _staging(results: list[Rows]) -> Verdict:
    return Verdict('staging_only' if any(results) else 'insufficient')


def _fallback(results: list[Rows]) -> Verdict:
    rows = results[0]
    if not rows:
        return Verdict('insufficient')
    share = sum(_num(row.get('prozent_der_pdf')) or 0 for row in rows if row.get('engine') == 'pypdf-fallback')
    return Verdict('attention' if share > 1 else 'ok', {'pypdf_fallback_prozent': round(share, 2)})


def _losses(results: list[Rows]) -> Verdict:
    causes: dict[str, int] = {}
    for row in results[0]:
        causes[str(row.get('ursache'))] = causes.get(str(row.get('ursache')), 0) + int(row.get('verluste') or 0)
    # On cgroup v2 an OOM kill shows up as heartbeat_stale, not worker_died.
    suspicious = causes.get('worker_died', 0) + causes.get('heartbeat_stale', 0)
    return Verdict('attention' if suspicious else 'ok', {'ursachen': causes})


def _cold_start(results: list[Rows]) -> Verdict:
    """Only the first claim's extra time per profile. The gates (download share of the
    cold start for P5-06, node provisioning for P5-10) need the pod timestamps of
    section 13.1, so the database part never decides them."""
    extra = {}
    for row in results[0]:
        first, later = _num(row.get('erster_p50_s')), _num(row.get('folgende_p50_s'))
        if first is not None and later is not None:
            extra[str(row.get('profil'))] = round(first - later, 1)
    return Verdict('info' if extra else 'insufficient', {'mehrzeit_erster_auftrag_s': extra})


def _withdrawals(results: list[Rows]) -> Verdict:
    row = results[0][0] if results[0] else {}
    retried = int(row.get('mit_wiederholung') or 0)
    return Verdict('triggered' if retried else 'ok', {'mit_wiederholung': retried,
                                                      'rueckzuege': int(row.get('rueckzuege') or 0)})


def _connections(results: list[Rows]) -> Verdict:
    row = results[0][0] if results[0] else {}
    maximum, sessions = int(row.get('max_connections') or 0), int(row.get('sitzungen') or 0)
    # An upper bound: autovacuum and parallel workers have a database too but no
    # connection slot. One sample is not the peak the gate asks for.
    return Verdict('info', {'max_connections': maximum, 'sitzungen': sessions, 'reserve': maximum - sessions})


GATES: tuple[Gate, ...] = (
    Gate('job_duration', 'ocr', (), 'measured', 'Auftragsdauer je Profil und Seitenzahl', (DURATION_SQL,), _duration),
    Gate('queue_wait', 'queues', (), 'measured', 'Wartezeit je Queue und Profil', (QUEUE_WAIT_SQL,), _info),
    Gate('bulk_vs_bulk', 'queues', ('P5-13',), 'measured', 'Massen- gegen Massenstart', (BULK_VS_BULK_SQL,),
         _bulk_vs_bulk),
    Gate('vl_share', 'vl', ('P5-14',), 'measured', 'VL-Anteil im OCR-Pool', (VL_SHARE_SQL, OCR_WAIT_P95_SQL), _vl_share),
    Gate('vl_latency', 'vl', ('P5-01',), 'measured', 'VL-Seitenlatenz je Verbindung', (VL_LATENCY_SQL,), _vl_latency),
    Gate('vl_lost_pages', 'vl', ('P5-02',), 'measured', 'Verlorene bezahlte VL-Seiten', (VL_LOST_PAGES_SQL,),
         _vl_lost_pages),
    Gate('memory', 'memory', ('P5-03',), 'partial', 'Speicher und Laden je Profil', (MEMORY_SQL,), _memory),
    Gate('pipeline_load', 'memory', ('P5-04',), 'partial', 'Speicher und Laden je Profil', (MEMORY_SQL,),
         _pipeline_load),
    Gate('memory_slope', 'memory', ('P5-05',), 'staging', 'Speicherverlauf im Kindprozess', (M2_SLOPE_SQL,), _staging),
    Gate('fallback_share', 'ocr', (), 'measured', 'Fallback-Anteil', (FALLBACK_SQL,), _fallback),
    Gate('losses', 'ocr', (), 'partial', 'Verluste nach Ursache', (LOSSES_SQL,), _losses),
    Gate('cold_start', 'ocr', ('P5-06', 'P5-10'), 'partial', 'Kaltstart des OCR-Pods', (COLD_START_SQL,), _cold_start),
    Gate('ocr_threads', 'resources', ('P5-07',), 'partial', 'OCR-Threads', (OCR_THROUGHPUT_SQL,), _info),
    Gate('tick_lateness', 'queues', (), 'staging', 'Tick-Verspätung und Pool-Trennung', (TICK_LATENESS_SQL,), _staging),
    Gate('queue_age', 'queues', ('P5-08',), 'sampler', 'Wartezeit IO- und knowledge-Queue'),
    Gate('withdrawal_retries', 'knowledge', ('P5-15',), 'measured', '`index_document`-Dauer und Sperren',
         (WITHDRAWALS_SQL,), _withdrawals),
    Gate('index_document', 'knowledge', ('P3-10', 'P5-15'), 'command', '`index_document`-Dauer und Sperren'),
    Gate('connections', 'database', ('P5-11',), 'partial', 'Verbindungen und Bedarf', (CONNECTIONS_SQL,), _connections),
    Gate('embedding_errors', 'chat', ('P5-09', 'P5-18'), 'command', '`embedding_error` und `rerank_error`'),
    Gate('reranker_agent', 'chat', (), 'command', 'Reranker im Agentenmodus'),
    Gate('turn_grace', 'chat', ('P2-11',), 'command', 'Turn-Dauer für die Chat-Grace'),
    Gate('prepare_context', 'chat', ('P5-17',), 'command', '`prepare_context_ms` und interne Aufrufe'),
    Gate('orphaned_conversations', 'chat', ('P5-16',), 'command', 'Verwaiste Doppel-Konversationen'),
    Gate('retrieval_db_time', 'database', ('P5-12',), 'command', 'DB-Zeit von Retrieval und Primärlast'),
    Gate('requests_limits', 'resources', ('P5-03',), 'command', 'Requests und Limits'),
)

GATES_BY_ID: dict[str, Gate] = {gate.id: gate for gate in GATES}
