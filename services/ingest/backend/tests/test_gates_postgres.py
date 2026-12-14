"""The gate queries of the admin Benchmark area on real PostgreSQL.

Every measurable gate runs its documented SQL against seeded jobs; profile
comparisons and test runs (benchmark_run_id) must not move any value. The
measurement runs read-only, bounded by a statement timeout, and one at a
time across all pods.
"""

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.models.models import BenchmarkRun, Job, JobStatus, KnowledgeWithdrawal, WorkerLogEntry
from app.services import gate_catalog, gate_measurements

pytestmark = pytest.mark.postgres

BACKEND_DIR = Path(__file__).resolve().parent.parent
NOW = datetime.now(timezone.utc).replace(microsecond=0)
POD = 'rel-weave-ingest-worker-7d9f8-aaaa1'


def _attempt(queued, started, ended, outcome='finished', cause=None, queue='weave.ingest.ocr', redelivered=False,
             host=POD):
    attempt = {'host': host, 'queue': queue, 'queued_at': None if redelivered else queued.isoformat(),
               'redelivered': redelivered, 'started_at': started.isoformat(),
               'ended_at': ended.isoformat() if ended else None, 'outcome': outcome}
    if cause:
        attempt['cause'] = cause
    return attempt


def _job(db, *, status=JobStatus.FINISHED, profile='ppocrv6_tiny', execution=None, attempts=None, collection=None,
         benchmark_run_id=None, filename='scan.pdf', created=None):
    job = Job(
        id=str(uuid.uuid4()), original_filename=filename, upload_path=filename, status=status,
        created_at=created or NOW - timedelta(hours=1), updated_at=NOW, benchmark_run_id=benchmark_run_id,
        processing_info={'settings': {'profile_id': profile, 'collection_id': collection},
                         'execution': execution or {}, 'attempts': attempts or []},
    )
    job.lineage_id = job.id
    db.add(job)
    return job


def _finished(seconds, *, pages=4, peak=1400.0, child=1, load=None, started=None):
    started = started or NOW - timedelta(minutes=30)
    execution = {'status': 'finished', 'started_at': started.isoformat(),
                 'finished_at': (started + timedelta(seconds=seconds)).isoformat(), 'duration_seconds': seconds,
                 'page_count': pages, 'engine': 'paddleocr', 'used_fallback': False,
                 'worker_memory': {'rss_mb': 900 + 3.5 * child, 'rss_peak_mb': peak, 'tasks_in_child': child,
                                   'ocr_jobs_in_child': child}}
    if load is not None:
        execution['pipeline_load'] = {'pipeline': 'ppstructurev3', 'cache_hit': False, 'load_seconds': load}
    return execution


@pytest.fixture
def gate_db(postgres_url, monkeypatch):
    cfg = Config()
    cfg.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(cfg, 'head')
    engine = create_engine(postgres_url, future=True)
    Session = sessionmaker(bind=engine, future=True, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(gate_measurements, '_session_factory', Session)
    monkeypatch.setattr(gate_measurements, '_store', lambda result: None)
    try:
        yield Session
    finally:
        engine.dispose()


def _seed(Session):
    with Session() as db:
        # A start of 120 documents in one collection, all in one minute ...
        big = NOW - timedelta(hours=3)
        for k in range(120):
            started = big + timedelta(seconds=40 + 30 * k)
            _job(db, collection='big', execution=_finished(30.0, child=k + 1, peak=1400.0 + k),
                 attempts=[_attempt(big, started, started + timedelta(seconds=30))], created=big)
        # ... and a small start behind it, waiting 40 minutes.
        small = big + timedelta(minutes=5)
        for k in range(3):
            started = small + timedelta(minutes=40)
            _job(db, collection='small', profile='ppocrv6_small', execution=_finished(20.0),
                 attempts=[_attempt(small, started, started + timedelta(seconds=20))], created=small)
        # VL: one finished, one failed after 25 paid pages.
        _job(db, profile='openai_vision', execution=dict(_finished(60.0, pages=30), vl_timing={
            'pages': 30, 'seconds_total': 90.0, 'seconds_max': 5.0}),
             attempts=[_attempt(NOW - timedelta(minutes=90), NOW - timedelta(minutes=90), NOW - timedelta(minutes=89))])
        _job(db, status=JobStatus.FAILED, profile='openai_vision',
             execution={'status': 'failed', 'vl_pages_done': 25, 'vl_timing': {'pages': 25, 'seconds_total': 70.0},
                        'finished_at': (NOW - timedelta(minutes=50)).isoformat(), 'duration_seconds': 70.0})
        # A lost attempt (OOM on cgroup v2 looks like a stale heartbeat) and a fallback.
        _job(db, profile='ppocrv6_medium', execution=_finished(50.0), attempts=[
            _attempt(NOW - timedelta(minutes=40), NOW - timedelta(minutes=39), NOW - timedelta(minutes=38),
                     outcome='lost', cause='heartbeat_stale'),
            _attempt(NOW - timedelta(minutes=40), NOW - timedelta(minutes=30), NOW - timedelta(minutes=29),
                     redelivered=True)])
        for _ in range(2):  # 2 of 128 PDFs, above 1 %
            _job(db, execution=dict(_finished(2.0), engine='pypdf-fallback', used_fallback=True,
                                    fallback_reason='paddle unavailable'))
        # 20 PP-StructureV3 builds of 2.5 s each (M1).
        for k in range(20):
            started = NOW - timedelta(minutes=20) + timedelta(seconds=k)
            _job(db, profile='ppocrv6_small_structurev3', execution=_finished(20.0, load=2.5),
                 attempts=[_attempt(started, started, started + timedelta(seconds=20),
                                    host='rel-weave-ingest-worker-7d9f8-bbbb2')])
        # One late publication tick (75 s) in the window.
        db.add(WorkerLogEntry(id=str(uuid.uuid4()), created_at=NOW - timedelta(minutes=10), level='WARNING',
                              logger_name='app.workers.publication_tasks', worker_name='rel-weave-ingest-worker-io-1-x',
                              message='publication tick started 75 s late (tick interval 30 s): default queue backed up'))
        # A withdrawal that needed a second attempt.
        withdrawn = _job(db, execution=_finished(5.0))
        db.flush()
        db.add(KnowledgeWithdrawal(job_id=withdrawn.id, status='sent', attempts=2, created_at=NOW - timedelta(days=1)))

        # A profile comparison whose variants would move every gate if counted.
        run = BenchmarkRun(original_filename='x.pdf', content_sha256='0' * 64)
        db.add(run)
        db.flush()
        for _ in range(30):
            _job(db, status=JobStatus.FAILED, profile='openai_vision', benchmark_run_id=run.id,
                 execution={'status': 'failed', 'vl_pages_done': 500, 'vl_timing': {'pages': 500, 'seconds_total': 9e5},
                            'finished_at': (NOW - timedelta(minutes=5)).isoformat(), 'duration_seconds': 9e5,
                            'worker_memory': {'rss_mb': 1, 'rss_peak_mb': 99999.0, 'tasks_in_child': 1,
                                              'ocr_jobs_in_child': 1}},
                 attempts=[_attempt(small, small + timedelta(hours=9), None, outcome='lost', cause='worker_died')])
        # A comparison variant that was the very first job on a pod: the pod's
        # first real job is then a warm one and must not count as cold.
        early = NOW - timedelta(hours=5)
        _job(db, profile='ppocrv6_tiny', benchmark_run_id=run.id, execution=_finished(999.0),
             attempts=[_attempt(early, early, early + timedelta(seconds=999), host='rel-weave-ingest-worker-7d9f8-cccc3')])
        _job(db, profile='ppocrv6_tiny', execution=_finished(10.0),
             attempts=[_attempt(early, early + timedelta(hours=1), early + timedelta(hours=1, seconds=10),
                                host='rel-weave-ingest-worker-7d9f8-cccc3')])
        db.commit()


def test_every_measurable_gate_runs_on_postgres(gate_db):
    _seed(gate_db)
    results = {gate.id: gate_measurements.measure(gate.id) for gate in gate_catalog.GATES if gate.queries}
    failed = {gate_id: (result['status'], result.get('detail')) for gate_id, result in results.items()
              if result['status'] in ('error', 'timeout', 'unsupported', 'busy')}
    assert failed == {}

    assert results['bulk_vs_bulk']['status'] == 'triggered'
    assert results['bulk_vs_bulk']['values'] == {'kleine_auftraege': 3, 'warten_p95_min': 40.0}
    # Lost pages: 25 of 55, the comparison's 30 x 500 pages left out.
    assert results['vl_lost_pages']['values'] == {'verlorene_seiten_prozent': 45.5,
                                                  'abbrueche_nach_20_seiten_prozent': 50.0}
    assert results['losses']['status'] == 'attention'
    assert results['losses']['values'] == {'ursachen': {'heartbeat_stale': 1}}
    assert results['fallback_share']['status'] == 'attention'
    assert results['withdrawal_retries']['status'] == 'triggered'
    # Only tiny and a structurev3 profile have their 20 jobs yet.
    assert results['memory']['status'] == 'insufficient'
    assert results['memory']['values']['fehlende_profile'] == ['ppocrv6_small', 'ppocrv6_medium']
    assert max(row['rss_peak_p99_mb'] for row in results['memory']['rows'][0]) < 1600  # not the comparison's 99999
    assert results['pipeline_load']['status'] == 'triggered'
    assert results['pipeline_load']['values']['profile_mit_ladeanteil'] == ['ppocrv6_small_structurev3']
    assert results['memory_slope']['status'] == 'staging_only'
    # The comparison's 30 VL jobs of 9e5 s each would make VL the whole pool and its 540 min waits the p95.
    vl_share = results['vl_share']['values']
    assert results['vl_share']['status'] == 'ok' and vl_share['vl_auftraege'] == 2 and vl_share['vl_anteil_prozent'] < 5
    assert vl_share['warten_p95_min'] < 60
    assert results['vl_latency']['status'] == 'insufficient'
    assert all(row['warten_p95_s'] < 3600 for row in results['queue_wait']['rows'][0])
    assert all(row['dauer_p95_s'] < 1000 for row in results['job_duration']['rows'][0] if row['dauer_p95_s'])
    # Pod cccc3: its first attempt was a comparison variant, so it has no cold sample.
    assert results['cold_start']['status'] == 'info'
    # Counting the variant's 999 s as tiny's first job would add ~485 s here.
    assert results['cold_start']['values'] == {'mehrzeit_erster_auftrag_s': {
        'ppocrv6_small_structurev3': 0.0, 'ppocrv6_tiny': 0.0}}
    tick = results['tick_lateness']['rows'][0][0]
    assert (tick['verspaetet'], tick['ueber_2x'], tick['max_s']) == (1, 1, 75.0)
    assert results['connections']['values']['max_connections'] > 0
    assert results['connections']['values']['sitzungen'] >= 1
    # Rows come back JSON-ready.
    json.dumps(results)


def test_measurements_run_read_only(gate_db, monkeypatch):
    gate = gate_catalog.GATES_BY_ID['fallback_share']
    monkeypatch.setitem(gate_catalog.GATES_BY_ID, 'fallback_share',
                        gate_catalog.Gate(gate.id, gate.group, gate.plan, gate.kind, gate.section,
                                          ('CREATE TABLE gate_probe (i int)',), gate.evaluate))
    result = gate_measurements.measure('fallback_share')
    assert result['status'] == 'error' and 'read-only' in result['detail']
    with gate_db() as db:
        assert db.execute(text("SELECT to_regclass('gate_probe')")).scalar() is None


def test_a_slow_query_ends_at_the_statement_timeout(gate_db, monkeypatch):
    gate = gate_catalog.GATES_BY_ID['fallback_share']
    monkeypatch.setitem(gate_catalog.GATES_BY_ID, 'fallback_share',
                        gate_catalog.Gate(gate.id, gate.group, gate.plan, gate.kind, gate.section,
                                          ('SELECT pg_sleep(5)',), gate.evaluate))
    monkeypatch.setattr(gate_measurements, 'statement_timeout_ms', lambda: 200)
    result = gate_measurements.measure('fallback_share')
    assert result['status'] == 'timeout'
    assert result['duration_ms'] < 4000


def test_one_measurement_at_a_time_across_pods(gate_db):
    with gate_db() as holder:
        holder.execute(text('SELECT pg_advisory_lock(:key)'), {'key': gate_measurements.LOCK_KEY})
        try:
            assert gate_measurements.measure('fallback_share')['status'] == 'busy'
        finally:
            holder.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': gate_measurements.LOCK_KEY})
    assert gate_measurements.measure('fallback_share')['status'] != 'busy'
    # The lock ends with the measurement's transaction: another pod gets it right away.
    with gate_db() as other:
        assert other.execute(text('SELECT pg_try_advisory_lock(:key)'), {'key': gate_measurements.LOCK_KEY}).scalar()
        other.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': gate_measurements.LOCK_KEY})
