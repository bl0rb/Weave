"""The gate catalog of the admin Benchmark area (app/services/gate_catalog.py).

The SQL of every measured gate is the query of docs/betrieb.md section 13.1,
word for word; the thresholds are those of docs/plan-aufgaben-pods.md
"## Mess-Gates". The SQL itself runs against PostgreSQL in
test_gates_postgres.py.
"""

import re
from pathlib import Path

import pytest

from app.core.config import settings
from app.services import gate_catalog as gc

REPO = Path(__file__).resolve().parents[4]
BETRIEB = (REPO / 'docs' / 'betrieb.md').read_text(encoding='utf-8')


def _normalize(sql: str) -> str:
    return re.sub(r'\s+', ' ', sql).strip()


def test_catalog_queries_match_the_documentation_word_for_word():
    documented = {_normalize(block) for block in re.findall(r'```sql\n(.*?)```', BETRIEB, re.S)}
    for gate in gc.GATES:
        for query in gate.queries:
            assert _normalize(query) in documented, f'{gate.id}: query differs from docs/betrieb.md'


def test_every_section_names_a_paragraph_of_section_13():
    section_13 = BETRIEB[BETRIEB.index('## 13. Skalierung im Cluster'):]
    for gate in gc.GATES:
        assert f'**{gate.section}**' in section_13 or f'**{gate.section}.**' in section_13, gate.id


def test_every_phase5_gate_of_the_plan_is_in_the_catalog():
    covered = {ref for gate in gc.GATES for ref in gate.plan}
    assert {f'P5-{n:02d}' for n in range(1, 19)} <= covered
    assert len(gc.GATES_BY_ID) == len(gc.GATES)


def test_measured_gates_have_queries_and_the_others_none():
    for gate in gc.GATES:
        measurable = gate.kind in ('measured', 'partial', 'staging')
        assert bool(gate.queries) is measurable and (gate.evaluate is not None) is measurable, gate.id


def test_gate_queries_only_count_production_work():
    """Profile comparisons and test runs (jobs.benchmark_run_id) stay out of every gate."""
    for gate in gc.GATES:
        for query in gate.queries:
            if re.search(r'\bFROM jobs\b', query) and gate.id != 'cold_start':
                assert re.search(r'WHERE[^;]*benchmark_run_id IS NULL', query), gate.id
    # The cold start numbers every attempt of a pod and reports real jobs only.
    assert 'benchmark_run_id IS NULL AS echt' in gc.COLD_START_SQL
    assert re.search(r"WHERE ergebnis = 'finished' AND echt AND", gc.COLD_START_SQL)


# --- thresholds ------------------------------------------------------------------------


def _verdict(gate_id, *results):
    return gc.GATES_BY_ID[gate_id].evaluate(list(results))


@pytest.mark.parametrize('p95, status', [(30.0, 'ok'), (30.1, 'triggered')])
def test_bulk_vs_bulk_over_30_minutes(p95, status):
    assert _verdict('bulk_vs_bulk', [{'kleine_auftraege': 4, 'warten_p95_min': p95}]).status == status
    assert _verdict('bulk_vs_bulk', [{'kleine_auftraege': 0, 'warten_p95_min': None}]).status == 'insufficient'


@pytest.mark.parametrize('share, wait, status', [
    (25.0, 60.0, 'ok'), (25.1, 15.0, 'ok'), (25.1, 15.1, 'triggered'), (0.0, 99.0, 'ok'),
    (30.0, None, 'insufficient'), (10.0, None, 'ok'),
])
def test_vl_share_needs_both_share_and_wait(share, wait, status):
    verdict = _verdict('vl_share', [{'vl_anteil_prozent': share, 'vl_auftraege': 3, 'auftraege': 10}],
                       [{'versuche': 10, 'warten_p95_min': wait}])
    assert verdict.status == status
    assert _verdict('vl_share', [{'vl_anteil_prozent': None, 'vl_auftraege': 0, 'auftraege': 0}],
                    [{'versuche': 0, 'warten_p95_min': None}]).status == 'insufficient'


def test_vl_latency_needs_50_jobs_or_500_pages_per_connection():
    small = {'verbindung': 'a', 'auftraege': 49, 'seiten': 499, 's_je_seite_p95': 4.0}
    assert _verdict('vl_latency', [small]).status == 'insufficient'
    verdict = _verdict('vl_latency', [dict(small, auftraege=50), {'verbindung': 'b', 'auftraege': 3, 'seiten': 500,
                                                                  's_je_seite_p95': 9.0}])
    assert verdict.status == 'triggered'
    assert verdict.values['schaetzwert_s_je_seite'] == 11.25  # p95 x 1.25
    assert verdict.values['wert_je_verbindung_noetig'] is True  # 9 / 4 > 2


@pytest.mark.parametrize('lost, aborted, status', [(2.0, 5.0, 'ok'), (2.1, 0.0, 'triggered'), (0.0, 5.1, 'triggered')])
def test_vl_lost_pages_over_2_or_5_percent(lost, aborted, status):
    row = {'verlorene_seiten_prozent': lost, 'abbrueche_nach_20_seiten_prozent': aborted}
    assert _verdict('vl_lost_pages', [row]).status == status
    assert _verdict('vl_lost_pages', [{'verlorene_seiten_prozent': None,
                                       'abbrueche_nach_20_seiten_prozent': None}]).status == 'insufficient'


def test_memory_limit_needs_every_default_profile_and_takes_the_heaviest():
    rows = [{'profil': 'ppocrv6_tiny', 'auftraege': 20, 'rss_peak_p99_mb': 1500.0},
            {'profil': 'ppocrv6_small', 'auftraege': 20, 'rss_peak_p99_mb': 2000.0},
            {'profil': 'ppocrv6_medium', 'auftraege': 25, 'rss_peak_p99_mb': 3000.0},
            {'profil': 'ppocrv6_small_structurev3', 'auftraege': 22, 'rss_peak_p99_mb': 2500.0}]
    verdict = _verdict('memory', rows)
    assert verdict.status == 'triggered'
    assert verdict.values == {'profil': 'ppocrv6_medium', 'rss_peak_p99_mb': 3000, 'limits_memory_vorschlag_mb': 3900,
                              'ohne_vorgabelimit': False}
    heavy = rows[:2] + [dict(rows[2], rss_peak_p99_mb=6400.0)] + rows[3:]
    assert _verdict('memory', heavy).values['ohne_vorgabelimit'] is True
    # 19 tiny jobs, no structurev3: the heaviest value is still open.
    short = [dict(rows[0], auftraege=19)] + rows[1:3]
    verdict = _verdict('memory', short)
    assert verdict.status == 'insufficient'
    assert verdict.values['fehlende_profile'] == ['ppocrv6_tiny', '*_structurev3']


@pytest.mark.parametrize('load, duration, status', [
    (1.9, 20.0, 'ok'), (2.0, 100.0, 'triggered'), (1.0, 10.0, 'triggered'), (0.9, 10.0, 'ok'),
])
def test_pipeline_load_from_2_seconds_or_10_percent(load, duration, status):
    row = {'profil': 'ppocrv6_tiny_structurev3', 'auftraege': 90, 'ladevorgaenge': 20, 'laden_p50_s': load,
           'dauer_p50_s': duration}
    assert _verdict('pipeline_load', [row]).status == status
    # The sample is the number of pipeline builds, and only PP-StructureV3 profiles count.
    assert _verdict('pipeline_load', [dict(row, ladevorgaenge=19)]).status == 'insufficient'
    assert _verdict('pipeline_load', [dict(row, profil='paddlevl_1_6_0_9b')]).status == 'insufficient'


def test_fallback_counts_the_pypdf_share_of_pdfs():
    rows = [{'engine': 'paddleocr', 'grund': '-', 'auftraege': 99, 'prozent_der_pdf': 99.0},
            {'engine': 'pypdf-fallback', 'grund': 'x', 'auftraege': 1, 'prozent_der_pdf': 1.0}]
    assert _verdict('fallback_share', rows).status == 'ok'
    rows[1]['prozent_der_pdf'] = 1.01
    assert _verdict('fallback_share', rows).status == 'attention'
    assert _verdict('fallback_share', []).status == 'insufficient'


@pytest.mark.parametrize('cause, status', [('drained', 'ok'), ('worker_died', 'attention'), ('heartbeat_stale', 'attention')])
def test_losses_suspect_an_oom_on_worker_died_or_heartbeat_stale(cause, status):
    verdict = _verdict('losses', [{'tag': None, 'ursache': cause, 'profil': 'p', 'verluste': 2, 'pods': 1}])
    assert verdict.status == status and verdict.values['ursachen'] == {cause: 2}
    assert _verdict('losses', []).status == 'ok'


def test_cold_start_only_reports_the_extra_time_of_the_first_claim():
    """P5-06 and P5-10 need the pod timestamps; the database part never decides them."""
    verdict = _verdict('cold_start', [{'profil': 'p', 'erster_p50_s': 300.0, 'folgende_p50_s': 100.0, 'pods': 2},
                                      {'profil': 'q', 'erster_p50_s': None, 'folgende_p50_s': 3.0, 'pods': 0}])
    assert (verdict.status, verdict.values) == ('info', {'mehrzeit_erster_auftrag_s': {'p': 200.0}})
    assert _verdict('cold_start', [{'profil': 'p', 'erster_p50_s': None, 'folgende_p50_s': 3.0, 'pods': 0}]).status == 'insufficient'


def test_any_retried_withdrawal_triggers_p5_15():
    assert _verdict('withdrawal_retries', [{'mit_wiederholung': 0, 'rueckzuege': 9}]).status == 'ok'
    assert _verdict('withdrawal_retries', [{'mit_wiederholung': 1, 'rueckzuege': 9}]).status == 'triggered'


def test_connections_show_one_sample_without_a_verdict():
    verdict = _verdict('connections', [{'max_connections': 100, 'sitzungen': 98}])
    assert verdict.status == 'info' and verdict.values['reserve'] == 2


def test_job_duration_against_half_the_soft_limit(monkeypatch):
    monkeypatch.setattr(settings, 'celery_task_soft_time_limit_seconds', 1000)
    row = {'profil': 'p', 'seitenklasse': 1, 'fertig': 5, 'am_limit': 0, 'dauer_p50_s': 100.0, 'dauer_p95_s': 500.0}
    assert _verdict('job_duration', [row]).status == 'ok'
    assert _verdict('job_duration', [dict(row, dauer_p95_s=500.1)]).status == 'attention'
    assert _verdict('job_duration', [dict(row, am_limit=1)]).status == 'attention'
    assert _verdict('job_duration', []).status == 'insufficient'


def test_staging_gates_show_values_without_a_verdict():
    assert _verdict('memory_slope', [{'profil': 'p', 'mb_je_auftrag': 3.5}]).status == 'staging_only'
    assert _verdict('memory_slope', []).status == 'insufficient'
    # The tick query always answers one row (the window), late ticks or not.
    tick = {'gelaufene_ticks': 240, 'verspaetet': 0, 'ueber_2x': 0, 'ueber_2x_prozent': 0.0, 'max_s': None}
    assert _verdict('tick_lateness', [tick]).status == 'staging_only'
    assert _verdict('queue_wait', [{'queue': 'q'}]).status == 'info'
