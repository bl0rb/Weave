"""Tests for app.services.search: apply_filters/meta_matches, vector_search,
fulltext_search, rrf_fuse, and the top-level search() pipeline.

Runs entirely against the pytest suite's own sqlite test.db (see
tests/conftest.py) -- every test seeds its own small corpus of
Document/Chunk rows via make_document()/make_chunk() and cleans up again via
the `db`/`corpus` fixtures below, exactly like tests/test_models.py's own
try/finally pattern, so tests never see each other's rows.

Chunk embeddings are computed with the REAL FakeEmbeddingProvider (the same
class app/services/embeddings.py's get_provider() returns for the
process-wide default settings.embedding_provider == 'fake'), never a
hand-rolled stand-in vector -- that is what makes "query the exact same text
back" a meaningful assertion (cosine similarity ~1.0) rather than a tautology
against some other, unrelated fake vector.
"""

from types import SimpleNamespace
import hashlib
import threading
import time

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import psycopg

from app.core.config import settings
from app.models.models import Chunk, Collection, Document, DocumentStatus
from app.schemas.search import SearchFilters, SearchRequest
from app.services import search as search_service
from app.services.collections import readable_collections
from app.services.embeddings import FakeEmbeddingProvider
from tests.conftest import TestingSessionLocal, make_chunk, make_collection, make_document

_PROVIDER = FakeEmbeddingProvider()


def _embed(text: str) -> list[float]:
    return _PROVIDER.embed_query(text)


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.query(Chunk).delete()
        session.query(Document).delete()
        session.commit()
        session.close()


def _seed_doc(db, **overrides) -> Document:
    doc = make_document(**overrides)
    db.add(doc)
    db.flush()
    return doc


def _seed_chunk(db, doc: Document, text: str, *, chunk_index: int = 0, embedding_model: str | None = None, meta: dict | None = None) -> Chunk:
    chunk = make_chunk(
        doc,
        chunk_index=chunk_index,
        text=text,
        embedding=_embed(text),
        embedding_model=embedding_model if embedding_model is not None else settings.embedding_model,
        meta=meta if meta is not None else {'team': doc.team, 'department': doc.department},
    )
    db.add(chunk)
    return chunk


# Shared across the corpus fixture and several assertions below: the "hit"
# text is the one every in-scope, correctly-embedded chunk is seeded with
# (a chunk found via BOTH the vector and fulltext leg for the same query),
# "partial" only overlaps on one of its two tokens, "unrelated" overlaps on
# neither.
_HIT_TEXT = 'Bitte geben Sie Ihre Kundennummer 4711 an, wenn Sie anrufen.'
_PARTIAL_TEXT = 'Die Kundennummer wird oben im Formular angezeigt.'
_UNRELATED_TEXT = 'Der Kaffee in der Kueche ist heute leider alle.'


@pytest.fixture
def corpus(db):
    """A deliberately adversarial corpus covering every filter/status/model
    edge case the search pipeline must handle -- see the inline comments on
    each seeded document for which invariant it exercises.
    """
    doc_support = _seed_doc(db, team='Kundenservice', department='Support', status=DocumentStatus.INDEXED)
    hit_chunk = _seed_chunk(db, doc_support, _HIT_TEXT, chunk_index=0)
    unrelated_chunk = _seed_chunk(db, doc_support, _UNRELATED_TEXT, chunk_index=1)

    doc_support_2 = _seed_doc(db, team='Kundenservice', department='Support', status=DocumentStatus.INDEXED)
    partial_chunk = _seed_chunk(db, doc_support_2, _PARTIAL_TEXT, chunk_index=0)

    # Different team -- in scope for status/embedding purposes, but must
    # never surface once allowed_teams=['Kundenservice'] is enforced, even
    # though its content is a byte-identical match.
    doc_other_team = _seed_doc(db, team='Engineering', department='Platform', status=DocumentStatus.INDEXED)
    other_team_chunk = _seed_chunk(db, doc_other_team, _HIT_TEXT, chunk_index=0)

    # Same team, indexed, identical content -- but embedded under a model
    # that doesn't match settings.embedding_model. Only the vector leg must
    # skip it; fulltext has no notion of embedding_model at all.
    doc_wrong_model = _seed_doc(db, team='Kundenservice', department='Support', status=DocumentStatus.INDEXED)
    wrong_model_chunk = _seed_chunk(db, doc_wrong_model, _HIT_TEXT, chunk_index=0, embedding_model='other-model')

    # Same team, same identical content, one row per non-indexed status --
    # none of these may ever appear in a result, no matter how good a match.
    doc_blocked = _seed_doc(db, team='Kundenservice', department='Support', status=DocumentStatus.BLOCKED)
    blocked_chunk = _seed_chunk(db, doc_blocked, _HIT_TEXT, chunk_index=0)

    doc_pending = _seed_doc(db, team='Kundenservice', department='Support', status=DocumentStatus.PENDING)
    pending_chunk = _seed_chunk(db, doc_pending, _HIT_TEXT, chunk_index=0)

    doc_superseded = _seed_doc(db, team='Kundenservice', department='Support', status=DocumentStatus.SUPERSEDED)
    superseded_chunk = _seed_chunk(db, doc_superseded, _HIT_TEXT, chunk_index=0)

    db.commit()
    for chunk in (
        hit_chunk, unrelated_chunk, partial_chunk, other_team_chunk, wrong_model_chunk,
        blocked_chunk, pending_chunk, superseded_chunk,
    ):
        db.refresh(chunk)

    return SimpleNamespace(
        db=db,
        hit_chunk=hit_chunk,
        unrelated_chunk=unrelated_chunk,
        partial_chunk=partial_chunk,
        other_team_chunk=other_team_chunk,
        wrong_model_chunk=wrong_model_chunk,
        blocked_chunk=blocked_chunk,
        pending_chunk=pending_chunk,
        superseded_chunk=superseded_chunk,
    )


def _ids(pairs) -> list[int]:
    return [chunk.id for chunk, _score in pairs]


# --- vector_search --------------------------------------------------------------


def test_vector_search_scores_identical_text_near_one(corpus):
    query_vec = _embed(_HIT_TEXT)
    results = search_service.vector_search(corpus.db, query_vec, None, None, None, limit=10)

    result_ids = _ids(results)
    assert corpus.hit_chunk.id in result_ids
    score_by_id = dict(results)
    hit_score = next(score for chunk, score in results if chunk.id == corpus.hit_chunk.id)
    assert hit_score == pytest.approx(1.0, abs=1e-9)


def test_vector_search_skips_non_indexed_statuses(corpus):
    query_vec = _embed(_HIT_TEXT)
    results = search_service.vector_search(corpus.db, query_vec, None, None, None, limit=50)
    result_ids = set(_ids(results))

    assert corpus.blocked_chunk.id not in result_ids
    assert corpus.pending_chunk.id not in result_ids
    assert corpus.superseded_chunk.id not in result_ids


def test_vector_search_skips_embedding_model_mismatch(corpus):
    query_vec = _embed(_HIT_TEXT)
    results = search_service.vector_search(corpus.db, query_vec, None, None, None, limit=50)
    assert corpus.wrong_model_chunk.id not in set(_ids(results))


def test_vector_search_allowed_teams_is_a_hard_boundary(corpus):
    query_vec = _embed(_HIT_TEXT)
    results = search_service.vector_search(corpus.db, query_vec, None, ['Kundenservice'], None, limit=50)
    result_ids = set(_ids(results))

    assert corpus.hit_chunk.id in result_ids
    # Byte-identical content and vector -- excluded ONLY because of the team
    # boundary, never because of any relevance judgment.
    assert corpus.other_team_chunk.id not in result_ids


def test_vector_search_team_filter_excludes_other_teams(corpus):
    query_vec = _embed(_HIT_TEXT)
    results = search_service.vector_search(
        corpus.db, query_vec, SearchFilters(team='Engineering'), None, None, limit=50
    )
    result_ids = set(_ids(results))
    assert corpus.other_team_chunk.id in result_ids
    assert corpus.hit_chunk.id not in result_ids


# --- fulltext_search --------------------------------------------------------------


def test_fulltext_search_finds_exact_terms(corpus):
    results = search_service.fulltext_search(corpus.db, 'Kundennummer 4711', None, None, None, limit=50)
    score_by_id = {chunk.id: score for chunk, score in results}

    assert corpus.hit_chunk.id in score_by_id
    assert corpus.partial_chunk.id in score_by_id
    assert score_by_id[corpus.hit_chunk.id] == pytest.approx(1.0)
    assert score_by_id[corpus.partial_chunk.id] == pytest.approx(0.5)
    assert score_by_id[corpus.hit_chunk.id] > score_by_id[corpus.partial_chunk.id]
    assert corpus.unrelated_chunk.id not in score_by_id


def test_fulltext_search_ignores_embedding_model(corpus):
    """Unlike vector_search, embedding_model is not even a concept fulltext
    matching knows about -- a chunk embedded under the "wrong" model still
    surfaces here as long as its team/status are in scope."""
    results = search_service.fulltext_search(corpus.db, 'Kundennummer 4711', None, None, None, limit=50)
    assert corpus.wrong_model_chunk.id in set(_ids(results))


def test_fulltext_search_skips_non_indexed_statuses(corpus):
    results = search_service.fulltext_search(corpus.db, 'Kundennummer 4711', None, None, None, limit=50)
    result_ids = set(_ids(results))
    assert corpus.blocked_chunk.id not in result_ids
    assert corpus.pending_chunk.id not in result_ids
    assert corpus.superseded_chunk.id not in result_ids


def test_fulltext_search_allowed_teams_is_a_hard_boundary(corpus):
    results = search_service.fulltext_search(
        corpus.db, 'Kundennummer 4711', None, ['Kundenservice'], None, limit=50
    )
    assert corpus.other_team_chunk.id not in set(_ids(results))


def _postgres_fulltext_sql(monkeypatch, **fields) -> tuple[str, dict]:
    """The statement fulltext_search() sends to Postgres, which this suite does
    not have (contracts/chunk-store.md names the indexes it has to fit)."""
    monkeypatch.setattr(settings, 'database_url', 'postgresql+psycopg://reader@db/weave_knowledge')
    sent = []
    db = SimpleNamespace(execute=lambda stmt: sent.append(stmt) or SimpleNamespace(all=list))
    search_service.fulltext_search(db, 'Katzen', None, None, ['space'], 10, **fields)
    compiled = sent[0].compile(dialect=psycopg.dialect())
    return ' '.join(str(compiled).split()), compiled.params


def test_fulltext_sql_without_a_language_is_the_plain_word_match(monkeypatch):
    sql, _ = _postgres_fulltext_sql(monkeypatch)
    query = "websearch_to_tsquery(%(websearch_to_tsquery_1)s::REGCONFIG, %(fts_query)s::VARCHAR)"
    assert sql.partition(' FROM ')[2] == (
        'chunks JOIN documents ON chunks.document_id = documents.id '
        f'WHERE (chunks.tsv @@ {query}) AND documents.status = %(status_1)s '
        'AND documents.collection_slug IN (__[POSTCOMPILE_collection_slug_1]) '
        f'ORDER BY ts_rank(chunks.tsv, {query}) DESC, chunks.id ASC LIMIT %(param_1)s::INTEGER'
    )
    assert f'ts_rank(chunks.tsv, {query}) AS rank' in sql


@pytest.mark.parametrize(('language', 'config'), [('de', 'german'), ('en', 'english')])
def test_fulltext_sql_with_a_language_fits_its_index_and_keeps_the_plain_words(monkeypatch, language, config):
    sql, params = _postgres_fulltext_sql(monkeypatch, language=language)
    candidates = sql.partition('JOIN (SELECT')[2].partition(') AS anon_1')[0]
    # Literally the indexed expression, with no bound parameter in it.
    assert f"to_tsvector('{config}'::regconfig, chunks.text) @@ websearch_to_tsquery('{config}'::regconfig, " in candidates
    assert '(chunks.tsv @@ websearch_to_tsquery(' in candidates and ' OR ' in candidates
    # Only an exclusion left of the question ('was ist das -wlan') matches nothing.
    stems = f"websearch_to_tsquery('{config}'::regconfig, %(fts_query)s::VARCHAR)"
    assert f'OR querytree({stems}) != %(querytree_1)s::VARCHAR AND (to_tsvector(' in candidates
    assert params['querytree_1'] == 'T'
    # Access is decided before the cut, not after it.
    assert 'documents.collection_slug IN' in candidates and 'LIMIT' in candidates
    # Five times as many left a search with timeout_ms=600 without any fulltext hit.
    assert 1000 in params.values()


@pytest.mark.parametrize('fields', [{}, {'timeout_ms': 5000}])
@pytest.mark.parametrize('parallel', [True, False])
def test_language_reaches_the_fulltext_leg(corpus, monkeypatch, parallel, fields):
    monkeypatch.setattr(settings, 'search_parallel_legs', parallel)
    real, languages = search_service.fulltext_search, []

    def _recording(db, query, filters, teams, collections, limit, language, deadline):
        languages.append(language)
        return real(db, query, filters, teams, collections, limit, language, deadline)

    monkeypatch.setattr(search_service, 'fulltext_search', _recording)
    deadline = time.monotonic() + 5 if fields else None
    for language in ('de', None):
        request = SearchRequest(query=_HIT_TEXT, allowed_teams=['Kundenservice'], language=language, **fields)
        results, trace = search_service.search(corpus.db, request, deadline=deadline)
        assert results and trace.fulltext_candidates
    assert languages == ['de', None]


@pytest.mark.parametrize('language', ['fr', 'german', 'DE', '', "de'); --"])
def test_search_request_knows_only_the_listed_languages(language):
    with pytest.raises(ValidationError):
        SearchRequest(query='x', language=language)


# --- metadata filters against chunks.meta (source/tags) ---------------------------


def test_meta_filters_source_and_tags(db):
    doc = _seed_doc(db, team='Kundenservice', department='Support', status=DocumentStatus.INDEXED)
    text = 'Ein Dokument ueber Rechnungen und Mahnungen.'
    matching = _seed_chunk(
        db, doc, text, chunk_index=0, meta={'team': doc.team, 'source': 'invoice.pdf', 'tags': ['finance', 'urgent']}
    )
    other_source = _seed_chunk(
        db, doc, text, chunk_index=1, meta={'team': doc.team, 'source': 'other.pdf', 'tags': ['hr']}
    )
    db.commit()

    query_vec = _embed(text)

    by_source = search_service.vector_search(
        db, query_vec, SearchFilters(source='invoice.pdf'), None, None, limit=10
    )
    source_ids = set(_ids(by_source))
    assert matching.id in source_ids
    assert other_source.id not in source_ids

    by_tag = search_service.vector_search(db, query_vec, SearchFilters(tags=['urgent']), None, None, limit=10)
    tag_ids = set(_ids(by_tag))
    assert matching.id in tag_ids
    assert other_source.id not in tag_ids


def test_the_source_filter_knows_the_name_of_an_uploaded_file(db):
    # Weave-Ingest stores an upload under an internal name, and that is its `source`.
    text = 'Ein Dokument ueber Rechnungen und Mahnungen.'
    expected = {}
    for name in ('invoice.pdf', 'other.pdf'):
        doc = _seed_doc(db, status=DocumentStatus.INDEXED, original_filename=name)
        chunk = _seed_chunk(db, doc, text, meta={'source': f'{doc.id}.pdf'})
        db.commit()
        expected[name] = expected[f'{doc.id}.pdf'] = {chunk.id}
    for value, ids in {**expected, 'INVOICE.pdf': set()}.items():
        filters = SearchFilters(source=value)
        assert set(_ids(search_service.vector_search(db, _embed(text), filters, None, None, limit=10))) == ids
        assert set(_ids(search_service.fulltext_search(db, 'Rechnungen', filters, None, None, limit=10))) == ids


def test_language_and_document_type_filter_on_what_a_hit_reports(db):
    """Weave-Knowledge copies neither into `chunks.meta`, so a filter on meta
    alone never matched a real document although every hit reported both."""
    text = 'Ein Dokument ueber Rechnungen und Mahnungen.'
    faq = _seed_doc(db, status=DocumentStatus.INDEXED, frontmatter={'document_type': 'faq', 'language': 'de'})
    policy = _seed_doc(db, status=DocumentStatus.INDEXED, frontmatter={'document_type': 'policy', 'language': 'de'})
    bare = _seed_doc(db, status=DocumentStatus.INDEXED, frontmatter={})
    # The chunk's own value wins over the document's, as in the hit.
    english = _seed_chunk(db, faq, text, chunk_index=0, meta={'language': 'en'})
    german, other, untyped = (_seed_chunk(db, doc, text, chunk_index=1, meta={}) for doc in (faq, policy, bare))
    db.commit()

    for filters, expected in (
        (SearchFilters(document_type='faq'), {english.id, german.id}),
        (SearchFilters(language='de'), {german.id, other.id}),
        (SearchFilters(language='de', document_type='faq'), {german.id}),
        (SearchFilters(), {english.id, german.id, other.id, untyped.id}),
    ):
        assert set(_ids(search_service.vector_search(db, _embed(text), filters, None, None, limit=10))) == expected
        assert set(_ids(search_service.fulltext_search(db, text, filters, None, None, limit=10))) == expected
        results, _ = search_service.search(db, SearchRequest(query=text, filters=filters))
        assert all(getattr(hit, key) == value for hit in results for key, value in filters.model_dump(exclude_none=True).items())


# --- allowed_collections (Collections contract point 5) ---------------------------


def _seed_collection_corpus(db):
    """A small, dedicated corpus for the `allowed_collections` boundary and
    `filters.collection` refinement: one document per collection slug, plus
    one legacy (unscoped) document with `collection_slug=None`. All in the
    same team/status so only collection scoping ever explains a difference
    in what a query returns.
    """
    text = 'Bitte pruefen Sie den Status Ihrer Bestellung im Kundenportal.'

    doc_support = _seed_doc(
        db, team='Kundenservice', department='Support', status=DocumentStatus.INDEXED, collection_slug='support-docs'
    )
    support_chunk = _seed_chunk(db, doc_support, text, chunk_index=0)

    doc_eng = _seed_doc(
        db, team='Kundenservice', department='Support', status=DocumentStatus.INDEXED, collection_slug='eng-docs'
    )
    eng_chunk = _seed_chunk(db, doc_eng, text, chunk_index=0)

    doc_legacy = _seed_doc(
        db, team='Kundenservice', department='Support', status=DocumentStatus.INDEXED, collection_slug=None
    )
    legacy_chunk = _seed_chunk(db, doc_legacy, text, chunk_index=0)

    db.commit()
    for chunk in (support_chunk, eng_chunk, legacy_chunk):
        db.refresh(chunk)

    return SimpleNamespace(
        db=db, text=text, support_chunk=support_chunk, eng_chunk=eng_chunk, legacy_chunk=legacy_chunk
    )


def test_vector_search_allowed_collections_is_a_hard_boundary(db):
    seeded = _seed_collection_corpus(db)
    query_vec = _embed(seeded.text)

    results = search_service.vector_search(db, query_vec, None, None, ['support-docs'], limit=50)
    result_ids = set(_ids(results))

    # Byte-identical content and vector, in-scope team/status -- excluded
    # ONLY because 'eng-docs' isn't in allowed_collections, never because of
    # relevance.
    assert seeded.support_chunk.id in result_ids
    assert seeded.eng_chunk.id not in result_ids
    # No sentinel -> unscoped legacy content stays invisible too (see the
    # dedicated legacy-document tests below for the sentinel's own effect).
    assert seeded.legacy_chunk.id not in result_ids


def test_fulltext_search_allowed_collections_is_a_hard_boundary(db):
    seeded = _seed_collection_corpus(db)

    results = search_service.fulltext_search(db, seeded.text, None, None, ['support-docs'], limit=50)
    result_ids = set(_ids(results))

    assert seeded.support_chunk.id in result_ids
    assert seeded.eng_chunk.id not in result_ids
    assert seeded.legacy_chunk.id not in result_ids


def test_allowed_collections_excludes_a_perfectly_matching_foreign_collection(db):
    """Regression for the exact wording of the contract: a document whose
    collection matches every OTHER filter perfectly must still be excluded
    purely because its collection isn't in allowed_collections."""
    seeded = _seed_collection_corpus(db)
    query_vec = _embed(seeded.text)

    vector_ids = set(_ids(search_service.vector_search(db, query_vec, None, None, ['eng-docs'], limit=50)))
    assert seeded.eng_chunk.id in vector_ids
    assert seeded.support_chunk.id not in vector_ids

    fulltext_ids = set(_ids(search_service.fulltext_search(db, seeded.text, None, None, ['eng-docs'], limit=50)))
    assert seeded.eng_chunk.id in fulltext_ids
    assert seeded.support_chunk.id not in fulltext_ids


def test_allowed_collections_empty_list_yields_zero_results(db):
    """`allowed_collections=[]` is "no collection authorized" -- same
    semantics as `allowed_teams=[]` -- not "no restriction"."""
    seeded = _seed_collection_corpus(db)
    query_vec = _embed(seeded.text)

    assert search_service.vector_search(db, query_vec, None, None, [], limit=50) == []
    assert search_service.fulltext_search(db, seeded.text, None, None, [], limit=50) == []


def test_allowed_collections_none_leaves_legacy_documents_visible(db):
    """`allowed_collections=None` is "no collection restriction at all" --
    every in-scope chunk surfaces, scoped or not."""
    seeded = _seed_collection_corpus(db)
    query_vec = _embed(seeded.text)

    result_ids = set(_ids(search_service.vector_search(db, query_vec, None, None, None, limit=50)))
    assert seeded.support_chunk.id in result_ids
    assert seeded.eng_chunk.id in result_ids
    assert seeded.legacy_chunk.id in result_ids


def test_allowed_collections_sentinel_reveals_legacy_documents_only(db):
    """The `NO_COLLECTION_SENTINEL` ("__none__") specifically re-admits
    `collection_slug IS NULL` documents ON TOP OF whichever real slugs are
    listed alongside it -- Collections contract point 5's Altbestand rule,
    verified against both legs and both directions (present vs. absent)."""
    seeded = _seed_collection_corpus(db)
    query_vec = _embed(seeded.text)

    with_sentinel = set(
        _ids(
            search_service.vector_search(
                db, query_vec, None, None, ['support-docs', search_service.NO_COLLECTION_SENTINEL], limit=50
            )
        )
    )
    assert seeded.support_chunk.id in with_sentinel
    assert seeded.legacy_chunk.id in with_sentinel
    assert seeded.eng_chunk.id not in with_sentinel

    without_sentinel = set(
        _ids(search_service.vector_search(db, query_vec, None, None, ['support-docs'], limit=50))
    )
    assert seeded.legacy_chunk.id not in without_sentinel

    # The sentinel alone (no real slug at all) admits ONLY legacy documents.
    sentinel_only = set(
        _ids(
            search_service.fulltext_search(
                db, seeded.text, None, None, [search_service.NO_COLLECTION_SENTINEL], limit=50
            )
        )
    )
    assert sentinel_only == {seeded.legacy_chunk.id}


def test_filters_collection_refines_within_allowed_collections(db):
    """`filters.collection` narrows further within the boundary -- it can
    select any ONE of the allowed slugs, never one outside it."""
    seeded = _seed_collection_corpus(db)
    query_vec = _embed(seeded.text)
    allowed = ['support-docs', 'eng-docs']

    narrowed = search_service.vector_search(
        db, query_vec, SearchFilters(collection='support-docs'), None, allowed, limit=50
    )
    assert set(_ids(narrowed)) == {seeded.support_chunk.id}


def test_filters_document_ids_refines_within_allowed_collections(db):
    """ADR-0009 §10: `filters.document_ids` narrows to the named documents
    inside the boundary; an id outside `allowed_collections` or a
    non-UUID value matches nothing, never widens and never raises."""
    seeded = _seed_collection_corpus(db)
    query_vec = _embed(seeded.text)
    support_id = str(seeded.support_chunk.document_id)
    eng_id = str(seeded.eng_chunk.document_id)

    focused = search_service.vector_search(
        db, query_vec, SearchFilters(document_ids=[support_id, 'not-a-uuid']), None, ['support-docs', 'eng-docs'], limit=50
    )
    assert set(_ids(focused)) == {seeded.support_chunk.id}
    fulltext = search_service.fulltext_search(
        db, seeded.text, SearchFilters(document_ids=[support_id]), None, ['support-docs', 'eng-docs'], limit=50
    )
    assert set(_ids(fulltext)) == {seeded.support_chunk.id}

    outside = search_service.vector_search(db, query_vec, SearchFilters(document_ids=[eng_id]), None, ['support-docs'], limit=50)
    assert outside == []
    assert search_service.vector_search(db, query_vec, SearchFilters(document_ids=[]), None, ['support-docs'], limit=50) == []


def test_filters_collection_outside_allowed_collections_yields_empty_not_error(db):
    """Asking for a `filters.collection` the caller wasn't granted must
    intersect to an empty result -- it must never raise, and it must never
    fall back to "no collection filter" and leak the boundary."""
    seeded = _seed_collection_corpus(db)
    query_vec = _embed(seeded.text)

    vector_results = search_service.vector_search(
        db, query_vec, SearchFilters(collection='eng-docs'), None, ['support-docs'], limit=50
    )
    assert vector_results == []

    fulltext_results = search_service.fulltext_search(
        db, seeded.text, SearchFilters(collection='eng-docs'), None, ['support-docs'], limit=50
    )
    assert fulltext_results == []


def test_allowed_collections_decides_space_documents_team_gates_only_legacy(db):
    """ADR 0008: inside a space, the grant-derived `allowed_collections` is
    the only read boundary -- `Document.team` (the uploader's primary team,
    stamped at release) must not be AND-ed in, or person grants, grants to
    other teams and public spaces return nothing. `allowed_teams` still
    gates legacy rows without a collection, admitted via the sentinel."""
    text = 'Ihr Vertrag wird automatisch verlaengert, sofern Sie nicht widersprechen.'
    doc_in_space = _seed_doc(
        db, team='Vertrieb', department='Sales', status=DocumentStatus.INDEXED, collection_slug='handbuch'
    )
    chunk_in_space = _seed_chunk(db, doc_in_space, text, chunk_index=0)

    # Uploader without a primary team -> Document.team NULL.
    doc_no_team = _seed_doc(db, team=None, department=None, status=DocumentStatus.INDEXED, collection_slug='handbuch')
    chunk_no_team = _seed_chunk(db, doc_no_team, text, chunk_index=0)

    doc_foreign_space = _seed_doc(
        db, team='Technik', department='Platform', status=DocumentStatus.INDEXED, collection_slug='eng-docs'
    )
    chunk_foreign_space = _seed_chunk(db, doc_foreign_space, text, chunk_index=0)

    doc_legacy_hr = _seed_doc(db, team='HR', department='People', status=DocumentStatus.INDEXED, collection_slug=None)
    chunk_legacy_hr = _seed_chunk(db, doc_legacy_hr, text, chunk_index=0)

    db.commit()
    for chunk in (chunk_in_space, chunk_no_team, chunk_foreign_space, chunk_legacy_hr):
        db.refresh(chunk)

    query_vec = _embed(text)
    allowed = ['handbuch', search_service.NO_COLLECTION_SENTINEL]
    for teams in (['Technik'], []):
        vector_ids = set(_ids(search_service.vector_search(db, query_vec, None, teams, allowed, limit=50)))
        fulltext_ids = set(_ids(search_service.fulltext_search(db, text, None, teams, allowed, limit=50)))
        for result_ids in (vector_ids, fulltext_ids):
            assert result_ids == {chunk_in_space.id, chunk_no_team.id}

    # The legacy row stays protected by its team.
    hr_ids = set(_ids(search_service.vector_search(db, query_vec, None, ['HR'], allowed, limit=50)))
    assert hr_ids == {chunk_in_space.id, chunk_no_team.id, chunk_legacy_hr.id}

    # Without a concrete collection scope the team gate still covers every row.
    team_only = set(_ids(search_service.vector_search(db, query_vec, None, ['Technik'], None, limit=50)))
    assert team_only == {chunk_foreign_space.id}


def _seed_grant_scenario(db):
    """Alice (primary team 'Vertrieb') uploaded into space 'handbuch'; a
    legacy HR document without a collection sits next to it."""
    text = 'Reisekosten werden innerhalb von vierzehn Tagen erstattet.'
    doc = _seed_doc(db, team='Vertrieb', department='Sales', status=DocumentStatus.INDEXED, collection_slug='handbuch')
    chunk = _seed_chunk(db, doc, text, chunk_index=0)
    legacy = _seed_doc(db, team='HR', department='People', status=DocumentStatus.INDEXED, collection_slug=None)
    legacy_chunk = _seed_chunk(db, legacy, text, chunk_index=0)
    db.commit()
    db.refresh(chunk)
    db.refresh(legacy_chunk)
    return SimpleNamespace(text=text, chunk=chunk, legacy_chunk=legacy_chunk)


def _search_as(db, text: str, teams: list[str], user: str | None) -> set[int]:
    """What Weave-Runtime does for one end-user turn: resolve the readable
    spaces from the registry, then search with them plus the sentinel."""
    readable = [c.slug for c in readable_collections(db, teams=teams, user=user)]
    request = SearchRequest(
        query=text, allowed_teams=teams, allowed_collections=[*readable, search_service.NO_COLLECTION_SENTINEL], top_k=10
    )
    results, _trace = search_service.search(db, request)
    return {r.chunk_id for r in results}


@pytest.mark.parametrize(
    'collection_overrides, teams, user',
    [
        pytest.param({'visibility': 'restricted', 'read_users': ['bob']}, ['Technik'], 'bob', id='person-grant-other-team'),
        pytest.param({'visibility': 'restricted', 'read_teams': ['Technik']}, ['Technik'], 'bob', id='team-grant-other-team'),
        pytest.param({'visibility': 'public'}, ['Technik'], 'bob', id='public-space'),
        pytest.param({'visibility': 'restricted', 'read_users': ['bob']}, [], 'bob', id='user-without-teams'),
    ],
)
def test_search_pipeline_grant_from_outside_the_uploaders_team_finds_document(db, collection_overrides, teams, user):
    seeded = _seed_grant_scenario(db)
    db.add(make_collection(slug='handbuch', **collection_overrides))
    db.commit()
    try:
        result_ids = _search_as(db, seeded.text, teams, user)
        assert seeded.chunk.id in result_ids
        # Legacy content without a collection stays gated by its team.
        assert seeded.legacy_chunk.id not in result_ids
    finally:
        db.query(Collection).delete()
        db.commit()


def test_search_pipeline_without_grant_finds_nothing_and_legacy_stays_team_gated(db):
    seeded = _seed_grant_scenario(db)
    db.add(make_collection(slug='handbuch', visibility='restricted', read_users=['alice'], read_teams=['Vertrieb']))
    db.commit()
    try:
        # Same primary team as the uploader, but no grant: no longer enough.
        assert seeded.chunk.id not in _search_as(db, seeded.text, ['Technik'], 'bob')
        assert _search_as(db, seeded.text, ['HR'], 'carl') == {seeded.legacy_chunk.id}
    finally:
        db.query(Collection).delete()
        db.commit()



def test_reconciled_legacy_document_follows_the_space_grants_not_the_team(db):
    """F41: once Weave-Knowledge's `reconcile-collections` has given a
    legacy row the space its job belongs to, the space's grants decide --
    the uploader's team alone no longer reads it, a granted person does."""
    seeded = _seed_grant_scenario(db)
    db.add(make_collection(slug='hr-wissen', visibility='restricted', read_users=['bob']))
    db.commit()
    try:
        assert _search_as(db, seeded.text, ['HR'], 'carl') == {seeded.legacy_chunk.id}
        assert seeded.legacy_chunk.id not in _search_as(db, seeded.text, ['Technik'], 'bob')

        db.get(Document, seeded.legacy_chunk.document_id).collection_slug = 'hr-wissen'
        db.commit()

        assert seeded.legacy_chunk.id not in _search_as(db, seeded.text, ['HR'], 'carl')
        assert seeded.legacy_chunk.id in _search_as(db, seeded.text, ['Technik'], 'bob')
    finally:
        db.query(Collection).delete()
        db.commit()


# --- rrf_fuse (pure function -- no DB needed) --------------------------------------


def test_rrf_fuse_prefers_a_chunk_found_by_both_legs():
    chunk_vector_only = SimpleNamespace(id=2)
    chunk_fulltext_only = SimpleNamespace(id=3)
    chunk_both = SimpleNamespace(id=1)

    vector_results = [(chunk_vector_only, 0.99), (chunk_both, 0.9)]
    fulltext_results = [(chunk_fulltext_only, 1.0), (chunk_both, 0.8)]

    fused = search_service.rrf_fuse(vector_results, fulltext_results, k=60)

    assert fused[0].chunk.id == chunk_both.id
    assert fused[0].vector_score == 0.9
    assert fused[0].fulltext_score == 0.8
    assert fused[0].rrf_score == pytest.approx(1 / 62 + 1 / 62)
    # Beats EITHER single-list top hit even though it wasn't rank 1 in
    # either individual list -- exactly what RRF is for.
    assert fused[0].rrf_score > fused[1].rrf_score


def test_rrf_fuse_orders_ties_by_chunk_id():
    chunk_high_id = SimpleNamespace(id=5)
    chunk_low_id = SimpleNamespace(id=2)
    # Each appears only once, both at rank 1 of their own (disjoint) list --
    # a genuine rrf_score tie (1/(k+1) each), broken only by chunk.id.
    fused = search_service.rrf_fuse([(chunk_high_id, 0.9)], [(chunk_low_id, 1.0)], k=60)
    assert [entry.chunk.id for entry in fused] == [2, 5]
    assert fused[0].rrf_score == pytest.approx(fused[1].rrf_score)


def test_rrf_fuse_reads_settings_rrf_k_by_default(monkeypatch):
    monkeypatch.setattr(settings, 'rrf_k', 10)
    chunk = SimpleNamespace(id=1)
    fused = search_service.rrf_fuse([(chunk, 1.0)], [], k=None)
    assert fused[0].rrf_score == pytest.approx(1 / 11)


# --- resolve_top_k / resolve_final_k -----------------------------------------------


def test_resolve_top_k_and_final_k_default_from_settings():
    request = SearchRequest(query='x')
    assert search_service.resolve_top_k(request) == settings.search_top_k
    assert search_service.resolve_final_k(request) == settings.search_final_k


def test_resolve_top_k_and_final_k_use_request_overrides():
    request = SearchRequest(query='x', top_k=3, final_k=2)
    assert search_service.resolve_top_k(request) == 3
    assert search_service.resolve_final_k(request) == 2


def test_resolve_final_k_default_is_clamped_to_top_k_but_explicit_is_not():
    assert search_service.resolve_final_k(SearchRequest(query='x', top_k=3)) == min(settings.search_final_k, 3)
    assert search_service.resolve_final_k(SearchRequest(query='x', top_k=3, final_k=7)) == 7


def test_resolve_top_k_default_is_raised_to_explicit_final_k(monkeypatch):
    monkeypatch.setattr(settings, 'search_top_k', 5)
    assert search_service.resolve_top_k(SearchRequest(query='x', final_k=12)) == 12
    assert search_service.resolve_top_k(SearchRequest(query='x', final_k=3)) == 5
    assert search_service.resolve_top_k(SearchRequest(query='x', top_k=4, final_k=12)) == 4


# --- search() end-to-end -----------------------------------------------------------


def test_search_pipeline_end_to_end(corpus):
    request = SearchRequest(query=_HIT_TEXT, allowed_teams=['Kundenservice'], top_k=10)
    results, trace = search_service.search(corpus.db, request)
    result_ids = [r.chunk_id for r in results]

    assert corpus.hit_chunk.id in result_ids
    # allowed_teams boundary holds even through the full pipeline, not just
    # the individual leg functions.
    assert corpus.other_team_chunk.id not in result_ids
    assert corpus.blocked_chunk.id not in result_ids
    assert corpus.pending_chunk.id not in result_ids
    assert corpus.superseded_chunk.id not in result_ids

    hit_result = next(r for r in results if r.chunk_id == corpus.hit_chunk.id)
    assert hit_result.scores.vector == pytest.approx(1.0, abs=1e-6)
    assert hit_result.scores.fulltext == pytest.approx(1.0, abs=1e-6)
    assert hit_result.scores.rrf > 0
    assert hit_result.scores.rerank is None
    assert hit_result.document_version == 1
    assert hit_result.team == 'Kundenservice'
    # corpus's own documents never set collection_slug -- a pre-Collections
    # legacy document, so the reported collection is None, not a made-up
    # slug (see test_search_pipeline_reports_source_collection below for the
    # non-legacy case).
    assert hit_result.collection is None
    assert hit_result.embedding_model == settings.embedding_model

    # In-scope, indexed, exact textual match -- but vector-skipped due to its
    # own model mismatch, so only the fulltext leg contributed its score.
    wrong_model_result = next(r for r in results if r.chunk_id == corpus.wrong_model_chunk.id)
    assert wrong_model_result.scores.vector is None
    assert wrong_model_result.scores.fulltext == pytest.approx(1.0, abs=1e-6)

    assert trace.vector_candidates >= 1
    assert trace.fulltext_candidates >= 1
    assert trace.fused >= 1
    # settings.rerank_provider defaults to 'none' (NoopReranker) -- every
    # fused candidate still passes through the reranking stage (reranked ==
    # the RRF top_k pool size, see SearchTrace's own docstring), it's just
    # that stage's SCORE that stays None, not the candidate count. Nothing
    # here exceeds settings.search_final_k's default (5), so final_k
    # trimming doesn't drop anything below `reranked` either.
    assert trace.reranked == len(results)
    assert not trace.rerank_error
    assert set(trace.timings_ms.keys()) == {'embed', 'vector_search', 'fulltext_search', 'fuse', 'rerank'}
    assert all(value >= 0 for value in trace.timings_ms.values())


def _snapshot(results, trace):
    """Everything a caller sees, minus the wall-clock timing values."""
    return (
        [(r.chunk_id, r.document_id, r.rank, r.scores.model_dump()) for r in results],
        trace.model_dump(exclude={'timings_ms'}),
        list(trace.timings_ms),
    )


def test_search_with_a_given_query_vec_skips_the_embedding(corpus, monkeypatch):
    request = SearchRequest(query=_HIT_TEXT, allowed_teams=['Kundenservice'], top_k=10)
    expected = _snapshot(*search_service.search(corpus.db, request))

    def _no_embedding(text):
        raise AssertionError('query_vec was given, nothing may be embedded')

    monkeypatch.setattr(search_service, 'embed_query', _no_embedding)
    got = _snapshot(*search_service.search(corpus.db, request, query_vec=_embed(_HIT_TEXT)))
    assert got == expected


def test_parallel_and_sequential_legs_return_identical_results(corpus, monkeypatch):
    request = SearchRequest(query=_HIT_TEXT, allowed_teams=['Kundenservice'], top_k=10)
    workers = []
    started = threading.Event()
    real_leg = search_service._fulltext_leg_own_session
    real_vector = search_service.vector_search_traced

    def _counting_leg(*args):
        workers.append(args)
        started.set()
        return real_leg(*args)

    def _vector_after_worker_start(*args):
        # Otherwise a fast vector leg may cancel the not-yet-started worker
        # (the busy-pool fallback) and this test would be timing dependent.
        started.wait(timeout=5)
        return real_vector(*args)

    monkeypatch.setattr(search_service, '_fulltext_leg_own_session', _counting_leg)
    monkeypatch.setattr(settings, 'search_parallel_legs', False)
    sequential = _snapshot(*search_service.search(corpus.db, request))
    assert workers == []

    monkeypatch.setattr(search_service, 'vector_search_traced', _vector_after_worker_start)
    monkeypatch.setattr(settings, 'search_parallel_legs', True)
    parallel = _snapshot(*search_service.search(corpus.db, request))
    assert len(workers) == 1
    assert parallel == sequential
    assert parallel[2] == ['embed', 'vector_search', 'fulltext_search', 'fuse', 'rerank']
    assert parallel[1]['fulltext_candidates'] >= 1


def test_parallel_fulltext_failure_falls_back_to_the_request_session(corpus, monkeypatch):
    request = SearchRequest(query=_HIT_TEXT, allowed_teams=['Kundenservice'], top_k=10)
    monkeypatch.setattr(settings, 'search_parallel_legs', False)
    expected = _snapshot(*search_service.search(corpus.db, request))

    def _broken_leg(*args):
        raise RuntimeError('worker session failed')

    monkeypatch.setattr(settings, 'search_parallel_legs', True)
    monkeypatch.setattr(search_service, '_fulltext_leg_own_session', _broken_leg)
    assert _snapshot(*search_service.search(corpus.db, request)) == expected



def test_parallel_fulltext_is_skipped_when_the_pool_is_exhausted(corpus, monkeypatch):
    request = SearchRequest(query=_HIT_TEXT, allowed_teams=['Kundenservice'], top_k=10)
    monkeypatch.setattr(settings, 'search_parallel_legs', False)
    expected = _snapshot(*search_service.search(corpus.db, request))
    workers = []
    monkeypatch.setattr(search_service, '_fulltext_leg_own_session', lambda *args: workers.append(args))
    monkeypatch.setattr(search_service, '_pool_has_headroom', lambda bind: False)
    monkeypatch.setattr(settings, 'search_parallel_legs', True)
    assert _snapshot(*search_service.search(corpus.db, request)) == expected
    assert workers == []


def test_a_slow_parallel_fulltext_leg_is_not_waited_for(corpus, monkeypatch):
    request = SearchRequest(query=_HIT_TEXT, allowed_teams=['Kundenservice'], top_k=10)
    monkeypatch.setattr(settings, 'search_parallel_legs', False)
    expected = _snapshot(*search_service.search(corpus.db, request))
    release = threading.Event()
    started = threading.Event()

    def _stuck_leg(*args):  # e.g. waiting for a pooled connection
        started.set()
        release.wait(timeout=5)
        raise RuntimeError('pool timeout')

    real_vector = search_service.vector_search_traced

    def _vector_after_worker_start(*args):
        started.wait(timeout=5)
        return real_vector(*args)

    monkeypatch.setattr(search_service, '_fulltext_leg_own_session', _stuck_leg)
    monkeypatch.setattr(search_service, 'vector_search_traced', _vector_after_worker_start)
    monkeypatch.setattr(settings, 'search_parallel_legs', True)
    monkeypatch.setattr(settings, 'search_parallel_wait_seconds', 0.05)
    try:
        assert _snapshot(*search_service.search(corpus.db, request)) == expected
    finally:
        release.set()


def test_pool_headroom_follows_checked_out_connections():
    from types import SimpleNamespace as NS

    def engine(checked_out, size=2, overflow=1):
        return NS(pool=NS(size=lambda: size, _max_overflow=overflow, checkedout=lambda: checked_out))

    assert search_service._pool_has_headroom(engine(2)) is True
    assert search_service._pool_has_headroom(engine(3)) is False
    assert search_service._pool_has_headroom(engine(50, overflow=-1)) is True
    assert search_service._pool_has_headroom(NS(pool=NS())) is True

def test_search_pipeline_keeps_fused_top_k_not_final_k(corpus):
    """search() keeps the fused top `top_k`, not `final_k` -- trimming to
    final_k is a reranker's job (Stage Integration), not this pipeline's."""
    request = SearchRequest(query=_HIT_TEXT, allowed_teams=['Kundenservice'], top_k=2, final_k=5)
    results, trace = search_service.search(corpus.db, request)

    assert len(results) == 2
    # More unique candidates existed across both legs (hit_chunk +
    # wrong_model_chunk tied at the top of the fulltext leg, plus whichever
    # of partial_chunk/unrelated_chunk the vector leg's own top_k=2 picked
    # up as its second candidate) than the top_k=2 trim keeps.
    assert trace.fused > len(results)


def test_min_score_on_the_rerank_score_drops_before_the_final_k_trim(corpus, monkeypatch):
    monkeypatch.setattr(settings, 'rerank_provider', 'fake')
    request = {'query': _HIT_TEXT, 'allowed_teams': ['Kundenservice'], 'top_k': 10, 'final_k': 10}
    everything, plain_trace = search_service.search(corpus.db, SearchRequest(**request))
    assert plain_trace.filtered_below_min_score is None
    # FakeReranker counts shared words, so 0.5 means "at least one".
    expected = [hit.chunk_id for hit in everything if hit.scores.rerank >= 0.5]
    assert 0 < len(expected) < len(everything)

    results, trace = search_service.search(corpus.db, SearchRequest(**request, min_score=0.5))
    assert [hit.chunk_id for hit in results] == expected
    assert [hit.rank for hit in results] == list(range(1, len(expected) + 1))
    assert trace.filtered_below_min_score == len(everything) - len(expected)
    assert trace.returned == len(expected)


def test_min_score_on_the_rrf_score_can_make_room_for_a_lower_ranked_hit(corpus, monkeypatch):
    """The reranker may put a hit first that the fusion rated low."""
    request = {'query': _HIT_TEXT, 'allowed_teams': ['Kundenservice'], 'top_k': 10, 'score_basis': 'rrf'}
    fused, _ = search_service.search(corpus.db, SearchRequest(**request, final_k=10))
    best = max(hit.scores.rrf for hit in fused)
    original = search_service._rerank
    monkeypatch.setattr(search_service, '_rerank', lambda query, kept, *rest: (original(query, kept)[0][::-1], False))

    results, trace = search_service.search(corpus.db, SearchRequest(**request, final_k=1, min_score=best))
    assert [hit.scores.rrf for hit in results] == [best]
    assert trace.filtered_below_min_score == len(fused) - 1


@pytest.mark.parametrize('rerank', [True, False])
def test_min_score_drops_hits_that_were_never_rated(corpus, rerank):
    # No reranker configured (or switched off): nothing has a rerank score.
    results, trace = search_service.search(
        corpus.db, SearchRequest(query=_HIT_TEXT, allowed_teams=['Kundenservice'], min_score=0.0, rerank=rerank)
    )
    assert results == []
    assert trace.filtered_below_min_score == trace.reranked > 0


def test_a_switched_off_reranker_takes_no_time(corpus, monkeypatch):
    monkeypatch.setattr(settings, 'rerank_provider', 'fake')
    results, trace = search_service.search(
        corpus.db, SearchRequest(query=_HIT_TEXT, allowed_teams=['Kundenservice'], rerank=False)
    )
    assert results and all(hit.scores.rerank is None for hit in results)
    assert trace.timings_ms['rerank'] == 0.0


# --- mode, weights, dedupe, shortened texts --------------------------------------


def _search(corpus, **fields):
    return search_service.search(
        corpus.db, SearchRequest(**{'query': _HIT_TEXT, 'allowed_teams': ['Kundenservice'], 'top_k': 10, **fields})
    )


def _forbidden(*args, **kwargs):
    raise AssertionError('this leg must not run')


@pytest.mark.parametrize('parallel', [True, False])
def test_mode_lexical_never_embeds(corpus, monkeypatch, parallel):
    monkeypatch.setattr(settings, 'search_parallel_legs', parallel)
    monkeypatch.setattr(search_service, 'embed_query', _forbidden)
    monkeypatch.setattr(search_service, 'vector_search_traced', _forbidden)
    results, trace = _search(corpus, mode='lexical')

    assert results and all(hit.scores.vector is None and hit.scores.rrf > 0 for hit in results)
    assert (trace.mode, trace.semantic_weight, trace.lexical_weight) == ('lexical', 0.0, 1.0)
    assert (trace.vector_candidates, trace.vector_backend, trace.embedding_error) == (0, None, False)
    assert (trace.timings_ms['embed'], trace.timings_ms['vector_search']) == (0.0, 0.0)
    assert list(trace.timings_ms) == ['embed', 'vector_search', 'fulltext_search', 'fuse', 'rerank']


@pytest.mark.parametrize('parallel', [True, False])
def test_mode_semantic_runs_no_fulltext_leg(corpus, monkeypatch, parallel):
    monkeypatch.setattr(settings, 'search_parallel_legs', parallel)
    monkeypatch.setattr(search_service, 'fulltext_search', _forbidden)
    monkeypatch.setattr(search_service, '_fulltext_leg_own_session', _forbidden)
    results, trace = _search(corpus, mode='semantic')

    assert results and all(hit.scores.fulltext is None and hit.scores.rrf > 0 for hit in results)
    assert (trace.mode, trace.semantic_weight, trace.lexical_weight) == ('semantic', 1.0, 0.0)
    assert (trace.fulltext_candidates, trace.timings_ms['fulltext_search']) == (0, 0.0)


@pytest.mark.parametrize('fields', [{'mode': 'semantic'}, {'semantic_weight': 1.0}])
@pytest.mark.parametrize('failure', ['embedding', 'index'])
def test_a_failed_vector_leg_is_answered_from_fulltext_with_real_scores(corpus, monkeypatch, fields, failure):
    expected, _ = _search(corpus, mode='lexical')
    if failure == 'embedding':
        def _outage(text):
            raise search_service.EmbeddingProviderError('down')
        monkeypatch.setattr(search_service, 'embed_query', _outage)
    else:
        monkeypatch.setattr(search_service, 'vector_search_traced', lambda *args: ([], 's3vectors-error'))
    results, trace = _search(corpus, **fields)

    assert [(hit.chunk_id, hit.scores) for hit in results] == [(hit.chunk_id, hit.scores) for hit in expected]
    assert all(hit.scores.rrf > 0 for hit in results)
    assert trace.embedding_error is (failure == 'embedding')
    assert trace.lexical_weight == 1.0


def test_semantic_weight_applies_to_this_request_only(corpus):
    _, plain = _search(corpus)
    results, trace = _search(corpus, semantic_weight=0.9)
    assert (trace.semantic_weight, trace.lexical_weight) == (0.9, pytest.approx(0.1))
    best = results[0]
    assert best.chunk_id == corpus.hit_chunk.id
    assert best.scores.rrf == pytest.approx(2 * (0.9 + 0.1) / (settings.rrf_k + 1))
    only_fulltext = next(hit for hit in results if hit.chunk_id == corpus.wrong_model_chunk.id)
    assert only_fulltext.scores.rrf == pytest.approx(2 * 0.1 / (settings.rrf_k + 2))
    assert (plain.mode, plain.semantic_weight, plain.lexical_weight) == (
        'hybrid', settings.semantic_weight, settings.lexical_weight,
    )


@pytest.mark.parametrize('fields', [
    {'mode': 'semantic', 'semantic_weight': 0.5}, {'mode': 'lexical', 'semantic_weight': 0.0},
    {'semantic_weight': 1.1}, {'mode': 'vector'}, {'dedupe': 'chunk'}, {'max_chars_per_hit': 49},
])
def test_search_request_rejects_what_it_cannot_honour(fields):
    with pytest.raises(ValidationError):
        SearchRequest(query='x', **fields)


def test_dedupe_keeps_the_best_hit_of_each_document_and_makes_room(corpus):
    everything, plain = _search(corpus)
    assert plain.deduplicated is None
    per_document = {}
    for hit in everything:
        per_document.setdefault(hit.document_id, hit.chunk_id)
    assert 1 < len(per_document) < len(everything)

    results, trace = _search(corpus, dedupe='document', final_k=len(per_document))
    assert [hit.chunk_id for hit in results] == list(per_document.values())
    assert [hit.rank for hit in results] == list(range(1, len(results) + 1))
    assert trace.deduplicated == len(everything) - len(per_document)
    assert trace.returned == len(per_document)


def test_dedupe_counts_only_what_min_score_let_through(corpus, monkeypatch):
    monkeypatch.setattr(settings, 'rerank_provider', 'fake')
    passing, _ = _search(corpus, min_score=0.5, final_k=10)
    results, trace = _search(corpus, min_score=0.5, final_k=10, dedupe='document')
    assert trace.deduplicated == len(passing) - len({hit.document_id for hit in passing})
    assert trace.filtered_below_min_score + trace.deduplicated + len(results) == trace.reranked


_LONG_TEXT = (
    'Allgemeine Hinweise zum Vertrag und wie er zustande kommt, was er ist und wer der Ansprechpartner ist. ' * 4
    + 'Die Selbstbeteiligung beträgt 28.500 Euro je Schadenfall. '
    + 'Weitere Regelungen stehen im Anhang dieses Dokuments. ' * 4
).strip()


def test_shortened_texts_change_neither_ranking_nor_citation(db):
    doc = _seed_doc(db, team='Kundenservice', status=DocumentStatus.INDEXED)
    chunk = _seed_chunk(db, doc, _LONG_TEXT)
    _seed_chunk(db, doc, 'Selbstbeteiligung', chunk_index=1)
    db.commit()
    fields = {'query': 'wie hoch ist der Selbstbeteiligung', 'allowed_teams': ['Kundenservice'], 'top_k': 10}

    def run(**extra):
        results, _ = search_service.search(db, SearchRequest(**fields, **extra))
        return {hit.chunk_id: hit for hit in results}, [(hit.chunk_id, hit.scores) for hit in results]

    full, order = run()
    assert (full[chunk.id].text, full[chunk.id].text_truncated) == (_LONG_TEXT, False)
    for extra, limit in (
        ({'max_chars_per_hit': 80}, 80), ({'max_chars_per_hit': 80, 'snippet': True}, 80), ({'snippet': True}, 300),
    ):
        hits, shortened_order = run(**extra)
        assert shortened_order == order
        hit = hits[chunk.id]
        assert hit.text_truncated and len(hit.text) <= limit and hit.text in _LONG_TEXT
        assert (hit.char_count, hit.citation_id) == (full[chunk.id].char_count, full[chunk.id].citation_id)
        # A text that fits stays as it is.
        assert [other.text_truncated for other in hits.values() if other.chunk_id != chunk.id] == [False]
    assert run(max_chars_per_hit=80)[0][chunk.id].text == _LONG_TEXT[:80].rsplit(' ', 1)[0]
    # The one telling word beats a stretch full of 'wie', 'ist' and 'der'.
    assert 'Selbstbeteiligung beträgt' in run(max_chars_per_hit=80, snippet=True)[0][chunk.id].text


@pytest.mark.parametrize('limit', range(50, 140))
def test_an_excerpt_is_cut_between_words_only(limit):
    words = set(_LONG_TEXT.split())
    for query in (None, 'Selbstbeteiligung Euro', 'Anhang', 'Vertrag Dokuments', 'gar nichts davon'):
        text = search_service._excerpt(_LONG_TEXT, limit, query)
        assert 0 < len(text) <= limit
        assert set(text.split()) <= words
    assert 'Selbstbeteiligung' in search_service._excerpt(_LONG_TEXT, limit, 'Selbstbeteiligung Euro')
    assert 'Anhang' in search_service._excerpt(_LONG_TEXT, limit, 'Anhang')


def test_an_excerpt_of_one_endless_word_is_still_bounded():
    endless = 'x' * 500
    assert search_service._excerpt(endless, 60) == 'x' * 60
    assert search_service._excerpt(f'Tarif {endless}', 60, endless) == 'Tarif'


def test_citation_id_survives_reindexing_and_follows_the_text(db):
    doc = _seed_doc(db, team='Kundenservice', status=DocumentStatus.INDEXED)
    _seed_chunk(db, doc, _HIT_TEXT)
    db.commit()
    request = SearchRequest(query=_HIT_TEXT, allowed_teams=['Kundenservice'])
    (before,), _ = search_service.search(db, request)
    assert before.citation_id == f'{doc.source_job_id}:{hashlib.sha256(_HIT_TEXT.encode()).hexdigest()[:16]}'
    assert before.lineage_id == doc.lineage_id

    # Re-indexing deletes and re-inserts the chunks; here at another position.
    db.query(Chunk).delete()
    _seed_chunk(db, doc, _HIT_TEXT, chunk_index=3)
    db.commit()
    (after,), _ = search_service.search(db, request)
    assert after.citation_id == before.citation_id

    db.query(Chunk).delete()
    _seed_chunk(db, doc, _HIT_TEXT + ' Neu.')
    db.commit()
    (changed,), _ = search_service.search(db, request)
    assert changed.citation_id != before.citation_id


@pytest.mark.parametrize(('text', 'chunk_index', 'fragment'), [
    ('## Reisekosten\n\nDas **Tagegeld** für [Reisen](https://x.example) beträgt 28 Euro pro Tag.', 0,
     '#:~:text=Das%20Tagegeld%20f%C3%BCr%20Reisen%20betr%C3%A4gt%2028%20Euro%20pro'),
    ('- E-Mail an die IT\n- Anruf', 0, '#:~:text=E%2DMail%20an%20die%20IT'),
    ('> 1. Zitat **eins**\n> weiter', 0, '#:~:text=Zitat%20eins'),
    ('| A | B |\n|---|---|\n\nText danach', 0, '#:~:text=Text%20danach'),
    ('## Reisekosten', 0, '#:~:text=Reisekosten'),
    # A later chunk opens with the tail of the one before, cut anywhere.
    ('ungskosten werden erstattet.\n\nMehr.', 2, '#:~:text=werden%20erstattet.'),
    ('## Titel\n\nGanzer Satz.', 2, '#:~:text=Ganzer%20Satz.'),
    (' ** ', 0, None),
    ('| A | B |', 0, None),
])
def test_section_url_points_at_the_start_of_the_chunk(text, chunk_index, fragment):
    url = 'https://wiki.example/r'
    assert search_service._section_url(url, text, chunk_index) == (fragment and url + fragment)


def test_section_url_needs_a_web_address_and_joins_an_existing_fragment():
    assert search_service._section_url(None, 'Text', 0) is None
    assert search_service._section_url('javascript:alert(1)', 'Text', 0) is None
    assert search_service._section_url('https://a.example/#top', 'Text', 0) == 'https://a.example/#top:~:text=Text'


def test_search_pipeline_enforces_allowed_collections_alongside_allowed_teams(db):
    """End-to-end proof that `SearchRequest.allowed_collections` is actually
    wired into search(), not just into the lower-level leg functions --
    and that `allowed_teams` does not widen it (see test_allowed_collections_
    decides_space_documents_team_gates_only_legacy above)."""
    text = 'Bitte aktualisieren Sie Ihre Rechnungsadresse im Kundenportal.'

    doc_both_ok = _seed_doc(
        db, team='Kundenservice', department='Support', status=DocumentStatus.INDEXED, collection_slug='support-docs'
    )
    chunk_both_ok = _seed_chunk(db, doc_both_ok, text, chunk_index=0)

    doc_wrong_collection = _seed_doc(
        db, team='Kundenservice', department='Support', status=DocumentStatus.INDEXED, collection_slug='eng-docs'
    )
    chunk_wrong_collection = _seed_chunk(db, doc_wrong_collection, text, chunk_index=0)

    db.commit()
    for chunk in (chunk_both_ok, chunk_wrong_collection):
        db.refresh(chunk)

    request = SearchRequest(
        query=text, allowed_teams=['Kundenservice'], allowed_collections=['support-docs'], top_k=10
    )
    results, _trace = search_service.search(db, request)
    result_ids = [r.chunk_id for r in results]

    assert chunk_both_ok.id in result_ids
    assert chunk_wrong_collection.id not in result_ids

    both_ok_result = next(r for r in results if r.chunk_id == chunk_both_ok.id)
    assert both_ok_result.collection == 'support-docs'


def test_search_pipeline_reports_source_collection_for_scope_verification(db):
    """SearchResult.collection is the basis for a downstream caller (e.g. a
    Weave-Runtime security check) to verify a reported source against its
    OWN authorized scope -- a hit from a real collection must carry that
    collection's slug, and a legacy hit with no collection at all must
    carry `None`, never a guessed or omitted value."""
    seeded = _seed_collection_corpus(db)

    request = SearchRequest(query=seeded.text, allowed_teams=['Kundenservice'], top_k=10)
    results, _trace = search_service.search(db, request)
    collection_by_chunk_id = {r.chunk_id: r.collection for r in results}

    assert collection_by_chunk_id[seeded.support_chunk.id] == 'support-docs'
    assert collection_by_chunk_id[seeded.eng_chunk.id] == 'eng-docs'
    assert collection_by_chunk_id[seeded.legacy_chunk.id] is None


def test_search_pipeline_reports_provenance_from_chunk_meta(db):
    doc = _seed_doc(db, team='Kundenservice', department='Support', status=DocumentStatus.INDEXED)
    text = 'Die Reisekostenrichtlinie regelt Hotel und Bahn.'
    wiki = _seed_chunk(db, doc, text, chunk_index=0, meta={
        'team': doc.team, 'source_kind': 'confluence', 'source_url': 'https://wiki.example/pages/7',
        'uploaded_by': 'ada', 'uploaded_at': '2026-09-28T10:00:00+00:00',
    })
    legacy = _seed_chunk(db, doc, text, chunk_index=1, meta={'team': doc.team, 'source_kind': ''})
    db.commit()

    results, _trace = search_service.search(db, SearchRequest(query=text, allowed_teams=['Kundenservice'], top_k=10))
    by_id = {r.chunk_id: r for r in results}

    assert (by_id[wiki.id].source_kind, by_id[wiki.id].source_url, by_id[wiki.id].uploaded_by) == (
        'confluence', 'https://wiki.example/pages/7', 'ada',
    )
    assert by_id[wiki.id].uploaded_at == '2026-09-28T10:00:00+00:00'
    assert by_id[wiki.id].section_url.startswith('https://wiki.example/pages/7#:~:text=Die%20Reisekostenrichtlinie')
    assert by_id[legacy.id].section_url is None
    # Released before provenance existed (or an empty value): no guessing.
    assert by_id[legacy.id].source_kind is None and by_id[legacy.id].source_url is None


def test_cosine_distance_expression_is_typed_as_float():
    """Regression: the Postgres vector leg was broken for every real query.

    Without an explicit return type, SQLAlchemy infers the `<=>` result
    type from the left operand (Vector) and hands the returned distance --
    a plain float -- to pgvector's result processor, which tries to parse
    it as a '[1,2,3]' literal and raises "'float' object is not
    subscriptable". The whole suite runs on SQLite, whose fallback computes
    cosine in Python and never builds this expression, so nothing caught it
    until the stack ran against real Postgres.
    """
    from sqlalchemy import Float, bindparam

    from app.models.models import Chunk

    expr = Chunk.embedding.op('<=>', return_type=Float)(bindparam('v'))
    assert isinstance(expr.type, Float), f'expected Float, got {expr.type!r}'


def test_refresh_control_plane_applies_and_clears_central_hit_count_defaults(monkeypatch):
    import app.services.search as search_module

    class _Response:
        status_code = 200

        def __init__(self, body: dict):
            self._body = body

        def json(self) -> dict:
            return self._body

    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest')
    monkeypatch.setattr(settings, 'ingest_api_token', 'token')
    monkeypatch.setattr(settings, 'search_top_k', 20)
    monkeypatch.setattr(settings, 'search_final_k', 5)
    monkeypatch.setattr(search_module, '_ENV_SEARCH_DEFAULTS', {'search_top_k': 20, 'search_final_k': 5})

    monkeypatch.setattr(search_module.httpx, 'get', lambda *a, **k: _Response({'search_top_k': 40, 'search_final_k': 10}))
    search_module.refresh_control_plane()
    assert (settings.search_top_k, settings.search_final_k) == (40, 10)

    # An admin clearing the field (null) restores the environment default.
    search_module.reset_control_plane_refresh()  # skip the refresh interval
    monkeypatch.setattr(search_module.httpx, 'get', lambda *a, **k: _Response({'search_top_k': None, 'search_final_k': None}))
    search_module.refresh_control_plane()
    assert (settings.search_top_k, settings.search_final_k) == (20, 5)

    # An older Weave-Ingest that sends neither key leaves the values alone.
    search_module.reset_control_plane_refresh()  # skip the refresh interval
    monkeypatch.setattr(settings, 'search_top_k', 33)
    monkeypatch.setattr(search_module.httpx, 'get', lambda *a, **k: _Response({}))
    search_module.refresh_control_plane()
    assert settings.search_top_k == 33


def test_refresh_control_plane_fetches_at_most_once_per_interval_and_never_waits(monkeypatch):
    """Every /search and /memory request used to GET Weave-Ingest's config
    (2s timeout) and rewrite the global settings. Now: one fetch per
    interval, and a request arriving while another thread refreshes does
    not wait for it."""
    import app.services.search as search_module

    class _Response:
        status_code = 200

        def json(self) -> dict:
            return {'search_top_k': 40}

    gets = []
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest')
    monkeypatch.setattr(settings, 'ingest_api_token', 'token')
    monkeypatch.setattr(settings, 'search_top_k', 20)
    monkeypatch.setattr(search_module.httpx, 'get', lambda *a, **k: gets.append(a) or _Response())

    search_module.refresh_control_plane()
    search_module.refresh_control_plane()
    assert len(gets) == 1 and settings.search_top_k == 40

    search_module._last_refresh -= search_module._CONTROL_PLANE_REFRESH_SECONDS
    with search_module._refresh_lock:  # another thread is refreshing
        search_module.refresh_control_plane()
    assert len(gets) == 1

    search_module.refresh_control_plane()
    assert len(gets) == 2


def test_result_documents_load_in_one_query_and_withdrawn_document_is_skipped(db, monkeypatch):
    """The Postgres legs select Chunk only, so result assembly used one
    db.get(Document) per result (N+1) and crashed with AttributeError (500)
    when Weave-Knowledge deleted a document between the leg query and that
    lookup. Simulated here: drop the Documents the SQLite legs loaded from
    the identity map (the Postgres shape) and withdraw one document right
    after fusion."""
    from sqlalchemy import event

    from tests.conftest import engine

    kept = _seed_doc(db, status=DocumentStatus.INDEXED)
    gone = _seed_doc(db, status=DocumentStatus.INDEXED)
    kept_chunk = _seed_chunk(db, kept, _HIT_TEXT)
    _seed_chunk(db, gone, _HIT_TEXT)
    db.commit()
    gone_id = gone.id

    document_selects: list[str] = []

    def record(conn, cursor, statement, *args):
        if 'FROM documents' in statement:
            document_selects.append(statement)

    real_fuse = search_service.rrf_fuse

    def fuse_then_withdraw(*args, **kwargs):
        fused = real_fuse(*args, **kwargs)
        for obj in list(db.identity_map.values()):
            if isinstance(obj, Document):
                db.expunge(obj)
        other = TestingSessionLocal()
        other.query(Document).filter(Document.id == gone_id).delete()
        other.commit()
        other.close()
        event.listen(engine, 'before_cursor_execute', record)
        return fused

    monkeypatch.setattr(search_service, 'rrf_fuse', fuse_then_withdraw)
    try:
        results, trace = search_service.search(db, SearchRequest(query=_HIT_TEXT), refresh=False)
    finally:
        event.remove(engine, 'before_cursor_execute', record)

    assert [(result.chunk_id, result.rank) for result in results] == [(kept_chunk.id, 1)]
    assert trace.returned == 1
    # One for the documents, one for their classification, dates and validity.
    assert len(document_selects) == 2


def _full_control_plane_payload() -> dict:
    """Every key Weave-Ingest's RetrievalProviderInternalResponse sends
    (services/ingest/backend/app/schemas/retrieval_provider.py)."""
    return {
        'embedding_provider': 'openai', 'embedding_base_url': 'http://emb.test', 'embedding_model': 'emb-3',
        'embedding_dimension': 768, 'embedding_batch_size': 32, 'embedding_api_key': 'CENTRAL-EMB-KEY',
        'rerank_provider': 'api', 'rerank_base_url': 'http://rr.test', 'rerank_model': 'rr-1',
        'rerank_max_documents': 50, 'rerank_batch_size': 16, 'rerank_threads': 2, 'rerank_api_key': 'CENTRAL-RR-KEY',
        'semantic_weight': 0.7, 'lexical_weight': 0.3, 'search_top_k': 40, 'search_final_k': 8,
        'updated_at': '2026-01-01T00:00:00Z',
    }


@pytest.fixture
def control_plane(monkeypatch):
    """Points the refresh at a fake Weave-Ingest and restores every setting
    the refresh may touch; returns a setter for the next response body."""
    import app.services.search as search_module

    touched = [name for group in search_module._CONTROL_PLANE_GROUPS for name in group]
    for name in (*touched, 'search_top_k', 'search_final_k'):
        monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(settings, 'chat_config_base_url', 'http://ingest')
    monkeypatch.setattr(settings, 'ingest_api_token', 'token')
    monkeypatch.setattr(settings, 'embedding_api_key', 'ENV-EMB-KEY')
    monkeypatch.setattr(settings, 'rerank_api_key', 'ENV-RR-KEY')
    monkeypatch.setattr(search_module, '_ENV_SEARCH_DEFAULTS', {'search_top_k': 20, 'search_final_k': 5})

    class _Response:
        status_code = 200

        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    def respond(body) -> None:
        monkeypatch.setattr(search_module.httpx, 'get', lambda *a, **k: _Response(body))

    return respond


def test_refresh_control_plane_applies_the_full_ingest_payload(control_plane):
    """rerank_max_documents (no field here) used to raise inside the loop and
    silently abort the refresh: keys, weights and hit counts never applied."""
    import app.services.search as search_module

    control_plane(_full_control_plane_payload())
    search_module.refresh_control_plane()

    assert settings.embedding_provider == 'openai'
    assert (settings.embedding_base_url, settings.embedding_model) == ('http://emb.test', 'emb-3')
    assert (settings.embedding_dimension, settings.embedding_batch_size) == (768, 32)
    assert settings.rerank_provider == 'api'
    assert (settings.rerank_base_url, settings.rerank_model) == ('http://rr.test', 'rr-1')
    assert (settings.embedding_api_key, settings.rerank_api_key) == ('CENTRAL-EMB-KEY', 'CENTRAL-RR-KEY')
    assert (settings.semantic_weight, settings.lexical_weight) == (0.7, 0.3)
    assert (settings.search_top_k, settings.search_final_k) == (40, 8)
    assert not hasattr(settings, 'rerank_max_documents')


def test_refresh_control_plane_skips_an_invalid_group_and_applies_the_rest(control_plane, caplog):
    """One invalid value keeps its whole provider group (URL, model and key
    change only together) and is logged by name; every other group still
    applies."""
    import app.services.search as search_module

    payload = _full_control_plane_payload()
    payload['embedding_dimension'] = None
    payload['semantic_weight'] = 'heavy'
    before = (settings.embedding_base_url, settings.embedding_dimension, settings.semantic_weight)
    control_plane(payload)
    with caplog.at_level('WARNING', logger='app.services.search'):
        search_module.refresh_control_plane()

    assert (settings.embedding_base_url, settings.embedding_dimension, settings.semantic_weight) == before
    assert settings.embedding_api_key == 'ENV-EMB-KEY'
    assert (settings.rerank_base_url, settings.rerank_api_key) == ('http://rr.test', 'CENTRAL-RR-KEY')
    assert settings.lexical_weight == 0.3
    assert settings.search_top_k == 40
    messages = ' '.join(record.getMessage() for record in caplog.records)
    assert 'embedding_dimension' in messages and 'semantic_weight' in messages
    # The value itself (it could be an API key) never reaches the log.
    assert 'heavy' not in messages

    # A payload that is not an object changes nothing and does not raise.
    control_plane(['not', 'an', 'object'])
    search_module.refresh_control_plane()
    assert settings.search_top_k == 40
