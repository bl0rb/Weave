"""The report of GET /v1/search/statistics, made of the rows
app/services/search_statistics.py keeps.

Everything starts from `_searches`: one row per search and space, only of the
spaces the caller may see, only of the period, and of people only where enough
of them searched and only over the whole retention period: of one day, their sum
can be the searches of a single person. Whatever else is read is joined to these rows, so no figure can
contain more. A search over several spaces gives an owner the rows of their own
spaces; the hits are cut down to these the same way.
"""

from datetime import date
from uuid import UUID

from sqlalchemy import CTE, ColumnElement, and_, case, distinct, func, literal, or_, select
from sqlalchemy.orm import Session

from app.models.models import SearchEvent, SearchEventHit, SearchEventSpace
from app.schemas.search_statistics import (
    FoundDocument,
    IdentityFigures,
    QuestionCount,
    ScoreDistribution,
    SearchFigures,
    SearchStatistics,
    SpaceFigures,
    UnfoundDocument,
    UnfoundDocuments,
)
from app.services.search_statistics import (
    NO_SPACE,
    RETENTION_DAYS,
    SCORE_BUCKET_SIZES,
    first_day,
    spaces_with_enough_people,
)

_MAX_LISTED = 50
_MAX_UNFOUND_LISTED = 100


def _searches(spaces: list[str] | None, collection: str | None, identity_id: UUID | None, days: int) -> CTE:
    """`spaces=None` is every space; an empty list is none."""
    countable = SearchEvent.identity_id.is_not(None)
    if days == RETENTION_DAYS:
        countable = or_(countable, SearchEventSpace.collection.in_(spaces_with_enough_people()))
    stmt = (
        select(
            SearchEvent.id, SearchEvent.day, SearchEvent.identity_id, SearchEvent.status, SearchEvent.degraded,
            SearchEvent.duration_ms, SearchEvent.result_count, SearchEventSpace.collection,
        )
        .join(SearchEventSpace, SearchEventSpace.event_id == SearchEvent.id)
        .where(SearchEvent.day >= first_day(days), countable)
    )
    if spaces is not None:
        stmt = stmt.where(SearchEventSpace.collection.in_(spaces))
    if collection is not None:
        stmt = stmt.where(SearchEventSpace.collection == collection)
    if identity_id is not None:
        stmt = stmt.where(SearchEvent.identity_id == identity_id)
    return stmt.cte('searches')


def _count(condition: ColumnElement[bool]) -> ColumnElement[int]:
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


def _figures(db: Session, rows, hits: CTE, key: str) -> dict[object, SearchFigures]:
    """The figures per value of the column `key`, which `rows` (one row per
    search and value) and `hits` both have. Searches are stored between the
    queries below: a value the first one did not see yet is left out."""
    group, hit_group = rows.c[key], hits.c[key]
    complete = and_(rows.c.status == 'ok', rows.c.degraded.is_(None))
    figures = {
        row.key: SearchFigures(
            searches=row.searches, errors=row.errors, rejected=row.rejected, degraded=row.degraded,
            without_hits=row.without_hits,
            error_rate=round(row.errors / row.searches, 4),
            without_hits_rate=round(row.without_hits / row.complete, 4) if row.complete else None,
        )
        for row in db.execute(
            select(
                group.label('key'), func.count().label('searches'),
                _count(rows.c.status == 'error').label('errors'), _count(rows.c.status == 'rejected').label('rejected'),
                _count(rows.c.degraded.is_not(None)).label('degraded'), _count(complete).label('complete'),
                _count(and_(complete, rows.c.result_count == 0)).label('without_hits'),
            ).group_by(group)
        )
    }
    # The smallest duration that half (95 %) of the searches do not exceed. Not
    # percentile_cont(): SQLite has none.
    ranked = (
        select(
            group.label('key'), rows.c.duration_ms,
            func.row_number().over(partition_by=group, order_by=rows.c.duration_ms).label('position'),
            func.count().over(partition_by=group).label('total'),
        )
        .where(rows.c.status == 'ok')
        .subquery()
    )
    for row in db.execute(
        select(
            ranked.c.key,
            func.min(case((ranked.c.position * 2 >= ranked.c.total, ranked.c.duration_ms))).label('median'),
            func.min(case((ranked.c.position * 20 >= ranked.c.total * 19, ranked.c.duration_ms))).label('p95'),
        ).group_by(ranked.c.key)
    ):
        if row.key in figures:
            figures[row.key].median_ms, figures[row.key].p95_ms = row.median, row.p95
    for row in db.execute(
        select(
            hit_group.label('key'), _count(hits.c.rating == 'useful').label('useful'),
            _count(hits.c.rating == 'not_useful').label('not_useful'),
        ).where(hits.c.rating.is_not(None)).group_by(hit_group)
    ):
        if row.key in figures:
            figures[row.key].useful, figures[row.key].not_useful = row.useful, row.not_useful
    return figures


def build_report(
    db: Session, *, spaces: list[str] | None, collection: str | None, identity_id: UUID | None, days: int
) -> tuple[SearchStatistics, set[str]]:
    """The report about `spaces` without what only Weave-Retrieval knows, and
    the lineage ids found in `collection` (empty without one)."""
    searches = _searches(spaces, collection, identity_id, days)
    all_of_it = literal('all').label('total')
    # Once per search, however many of the spaces it covered.
    once = select(SearchEvent, all_of_it).where(SearchEvent.id.in_(select(searches.c.id))).subquery()
    hits = (
        select(
            searches.c.id, searches.c.day, searches.c.identity_id, searches.c.collection, all_of_it,
            SearchEventHit.lineage_id, SearchEventHit.score_basis, SearchEventHit.score_bucket, SearchEventHit.rating,
        )
        .join(
            SearchEventHit,
            and_(SearchEventHit.event_id == searches.c.id, SearchEventHit.collection == searches.c.collection),
        )
        .cte('hits')
    )

    by_caller = _figures(db, once, hits, 'identity_id')
    people = by_caller.pop(None, None)
    names: dict[UUID, str | None] = {
        # The latest one last, so that it stays.
        row.identity_id: row.identity_name
        for row in db.execute(
            select(once.c.identity_id, once.c.identity_name, func.max(once.c.day).label('last'))
            .where(once.c.identity_id.is_not(None))
            .group_by(once.c.identity_id, once.c.identity_name).order_by('last')
        )
    }
    by_space = _figures(db, searches, hits, 'collection')

    number = func.count().label('number')
    questions = db.execute(
        select(once.c.question, number).where(once.c.question.is_not(None))
        .group_by(once.c.question).order_by(number.desc(), once.c.question).limit(_MAX_LISTED)
    )
    found = func.count(distinct(hits.c.id)).label('found')
    documents = db.execute(
        select(hits.c.collection, hits.c.lineage_id, found).where(hits.c.collection != NO_SPACE)
        .group_by(hits.c.collection, hits.c.lineage_id)
        .order_by(found.desc(), hits.c.collection, hits.c.lineage_id).limit(_MAX_LISTED)
    )
    scores: dict[tuple[date, str], list[int]] = {}
    for row in db.execute(
        # Per day, so without people.
        select(hits.c.day, hits.c.score_basis, hits.c.score_bucket, number)
        .where(hits.c.score_bucket.is_not(None), hits.c.identity_id.is_not(None))
        .group_by(hits.c.day, hits.c.score_basis, hits.c.score_bucket)
    ):
        scores.setdefault((row.day, row.score_basis), [0] * 10)[row.score_bucket] = row.number

    report = SearchStatistics(
        first_day=first_day(days), last_day=first_day(1),
        total=_figures(db, once, hits, 'total').get('all', SearchFigures()),
        spaces=[
            SpaceFigures(collection=slug or None, **figures.model_dump()) for slug, figures in sorted(by_space.items())
        ],
        identities=sorted(
            (
                IdentityFigures(identity_id=key, name=names.get(key), **figures.model_dump())
                for key, figures in by_caller.items()
            ),
            key=lambda identity: (-identity.searches, str(identity.identity_id)),
        ),
        people=people,
        questions_without_hits=[QuestionCount(question=row.question, searches=row.number) for row in questions],
        found_documents=[
            FoundDocument(collection=row.collection, lineage_id=row.lineage_id, searches=row.found) for row in documents
        ],
        unfound_documents=None,
        scores=[
            ScoreDistribution(day=day, score_basis=basis, bucket_size=SCORE_BUCKET_SIZES[basis], counts=counts)
            for (day, basis), counts in sorted(scores.items())
        ],
    )
    if collection is None:
        return report, set()
    return report, set(db.scalars(select(hits.c.lineage_id).distinct()))


def add_documents(report: SearchStatistics, documents: list[dict], complete: bool, found: set[str] | None) -> None:
    """Names the found documents from Weave-Retrieval's list and, with `found`,
    lists those of it that are not among them. The titles are not kept here, so
    a document withdrawn or moved away shows none."""
    known = {(entry['collection'], entry['lineage_id']): entry for entry in documents}
    for document in report.found_documents:
        entry = known.get((document.collection, document.lineage_id))
        if entry is not None:
            document.document_id, document.title = entry['document_id'], entry.get('title')
    if found is None:
        return
    unfound = [entry for entry in documents if entry['lineage_id'] not in found]
    report.unfound_documents = UnfoundDocuments(
        count=len(unfound) if complete else None,
        documents=[UnfoundDocument.model_validate(entry) for entry in unfound[:_MAX_UNFOUND_LISTED]],
    )
