"""Classification of knowledge spaces and documents, and the
`document.metadata` outbox that brings it and the review dates to Knowledge
(contracts/events/document.metadata.md): who may set it, which versions it
reaches, and that no change is lost on the way."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select, update

from app.core.config import settings
from app.models.models import (
    Collection,
    CollectionGrant,
    CollectionRole,
    DocumentRelease,
    Job,
    KnowledgeMetadataUpdate,
    KnowledgeWithdrawal,
    Tag,
    UserRole,
    normalize_tags,
)
from app.api import routes
from app.services import document_freshness, security
from app.services.backup import requeue_releases_for_index_rebuild
from app.workers import freshness_tasks, publication_tasks
from conftest import TestingSessionLocal, login_as
from test_document_freshness import _space, _user, document_freshness_pass, make_doc, release, _review_tasks, _set_due


@pytest.fixture(autouse=True)
def sent(monkeypatch):
    """Everything sent to Knowledge; `sent.answer` is its next answer."""
    class Sent(list):
        answer = (200, None)
        during = None

        def __call__(self, _url, payload, _secret, _hosts):
            self.append(payload)
            if self.during is not None:
                action, self.during = self.during, None
                action()
            return self.answer

    events = Sent()
    security.rate_limiter.reset()
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'portal_knowledge_webhook_secret', 'secret')
    monkeypatch.setattr(publication_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(freshness_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(publication_tasks, 'send_knowledge_event', events)
    monkeypatch.setattr(publication_tasks.deliver_release, 'delay', lambda *args: None)
    monkeypatch.setattr(publication_tasks.celery_app, 'send_task', lambda *args, **kwargs: None)
    with TestingSessionLocal() as db:
        before = set(db.scalars(select(DocumentRelease.id)).all())
        db.execute(delete(KnowledgeMetadataUpdate))
        db.commit()
    yield events
    # test.db is shared; see test_document_freshness.py.
    with TestingSessionLocal() as db:
        db.execute(delete(DocumentRelease).where(DocumentRelease.id.not_in(before)))
        db.execute(delete(KnowledgeMetadataUpdate))
        db.commit()


def _row(job_id: str) -> KnowledgeMetadataUpdate | None:
    with TestingSessionLocal() as db:
        return db.get(KnowledgeMetadataUpdate, job_id)


def _queued() -> set[str]:
    with TestingSessionLocal() as db:
        return set(db.scalars(select(KnowledgeMetadataUpdate.job_id)).all())


def _deliver(job_id: str) -> None:
    publication_tasks.deliver_document_metadata.run(job_id)


def _due_now(job_id: str) -> None:
    with TestingSessionLocal() as db:
        db.execute(update(KnowledgeMetadataUpdate).where(KnowledgeMetadataUpdate.job_id == job_id).values(next_attempt_at=None))
        db.commit()


def _classify(client, job_id: str, value):
    return client.put(f'/api/v1/portal/documents/{job_id}/classification', json={'classification': value})


def _classification(job_id: str) -> str | None:
    with TestingSessionLocal() as db:
        return db.get(Job, job_id).classification


def _mark_sent(job_id: str, status: str = 'sent') -> None:
    with TestingSessionLocal() as db:
        db.scalar(select(DocumentRelease).where(DocumentRelease.job_id == job_id)).status = status
        db.commit()


def _released(space, **kwargs) -> str:
    """Released, with everything about it delivered."""
    job_id = make_doc(space, **kwargs)
    release(login_as(space.owner.username), job_id)
    _mark_sent(job_id)
    with TestingSessionLocal() as db:
        db.execute(delete(KnowledgeMetadataUpdate).where(KnowledgeMetadataUpdate.job_id == job_id))
        db.commit()
    return job_id


# --- who may set it, and on which versions ------------------------------------


def test_only_owners_and_admins_set_the_exception_not_even_the_uploader():
    space = _space()
    job_id = _released(space)
    with TestingSessionLocal() as db:
        # A member who uploaded the document may review it, but not decide
        # that it may be told to customers.
        db.get(Job, job_id).owner_id = space.member.id
        db.commit()
    member = login_as(space.member.username)
    assert member.put(f'/api/v1/portal/documents/{job_id}/review', json={'review_due_at': None}).status_code == 200
    assert _classify(member, job_id, 'public').status_code == 403
    assert member.get(f'/api/v1/portal/documents/{job_id}').json()['classification'] == {
        'classification': None, 'space_classification': 'internal', 'can_edit': False,
    }
    for hidden in (space.reader, space.outsider):
        assert _classify(login_as(hidden.username), job_id, 'public').status_code == 404
    assert _classification(job_id) is None

    owner = login_as(space.owner.username)
    for invalid in ('secret', 'PUBLIC', ''):
        assert _classify(owner, job_id, invalid).status_code == 422
    assert owner.put(f'/api/v1/portal/documents/{job_id}/classification', json={}).status_code == 422
    # Looser or stricter than the space.
    for client, value in ((owner, 'public'), (login_as(_user('cadmin', UserRole.ADMIN).username), 'confidential')):
        response = _classify(client, job_id, value)
        assert response.status_code == 200, response.text
        expected = {'classification': value, 'space_classification': 'internal', 'can_edit': True}
        assert response.json() == expected
        assert client.get(f'/api/v1/portal/documents/{job_id}').json()['classification'] == expected
    assert _classify(owner, job_id, None).json()['classification'] is None
    assert _classification(job_id) is None


def test_an_uploader_without_a_role_on_the_space_is_refused():
    space = _space()
    job_id = _released(space)
    with TestingSessionLocal() as db:
        db.get(Job, job_id).owner_id = space.member.id
        db.execute(delete(CollectionGrant).where(
            CollectionGrant.collection_id == space.id, CollectionGrant.role == CollectionRole.MEMBER
        ))
        db.commit()
    assert _classify(login_as(space.member.username), job_id, 'public').status_code in (403, 404)
    assert _classification(job_id) is None


def test_the_exception_belongs_to_the_lineage_and_follows_new_versions():
    space = _space()
    owner = login_as(space.owner.username)
    v1 = _released(space)
    draft = make_doc(space, '# Neu\n', previous=v1, version=2)
    with TestingSessionLocal() as db:
        before = {job_id: db.get(Job, job_id).updated_at for job_id in (v1, draft)}
    # Set on the released version while a draft of the next one exists ...
    assert _classify(owner, v1, 'confidential').status_code == 200
    assert (_classification(v1), _classification(draft)) == ('confidential', 'confidential')
    with TestingSessionLocal() as db:
        assert {job_id: db.get(Job, job_id).updated_at for job_id in (v1, draft)} == before
    # ... and kept by every later version (re-upload, edit, sync, re-ingest).
    assert _classification(make_doc(space, '# Neuer\n', previous=draft, version=3)) == 'confidential'
    # Only the released version is known to Knowledge.
    assert _queued() == {v1}
    # Another document of the space is untouched.
    assert _classification(make_doc(space, filename='anderes.pdf')) is None


def test_versions_created_in_one_flush_inherit_through_the_chain():
    space = _space()
    v1 = make_doc(space)
    with TestingSessionLocal() as db:
        db.get(Job, v1).classification = 'public'
        db.commit()
        third, second = str(uuid.uuid4()), str(uuid.uuid4())
        db.add_all([
            Job(id=third, original_filename='a', upload_path='a', previous_job_id=second, document_version=3),
            Job(id=second, original_filename='a', upload_path='a', previous_job_id=v1, document_version=2),
        ])
        db.commit()
    assert (_classification(second), _classification(third)) == ('public', 'public')


def test_superseded_and_withdrawn_versions():
    space = _space()
    owner = login_as(space.owner.username)
    v1 = _released(space)
    v2 = make_doc(space, '# Neu\n', previous=v1, version=2)
    release(owner, v2)
    assert _classify(owner, v1, 'public').status_code == 409
    # v1 was delivered and stays searchable until v2 is indexed: it needs the
    # stricter value as well.
    assert _classify(owner, v2, 'confidential').status_code == 200
    assert _queued() == {v1, v2}

    with TestingSessionLocal() as db:
        db.execute(delete(KnowledgeMetadataUpdate))
        db.add(KnowledgeWithdrawal(job_id=v2, status='sent'))
        db.commit()
    assert _classify(owner, v2, 'public').status_code == 200
    assert _queued() == {v1}


# --- what is queued ------------------------------------------------------------


def test_a_release_accepted_by_an_older_knowledge_still_delivers_its_exception(sent):
    """It takes the release, ignores the fields it does not know and never
    gets that release again: without an event of its own, a confidential
    document of a public space would count as public for good."""
    space = _space()
    owner = login_as(space.owner.username)
    single, bulk = make_doc(space), make_doc(space, filename='b.pdf')
    for job_id in (single, bulk):
        assert _classify(owner, job_id, 'confidential').status_code == 200
    assert _queued() == set()
    release(owner, single)
    response = owner.post('/api/v1/portal/documents/bulk', json={'action': 'release', 'job_ids': [bulk]})
    assert response.status_code == 200 and response.json()['done'] == 1, response.text
    assert _queued() == {single, bulk}
    with TestingSessionLocal() as db:
        release_ids = db.scalars(select(DocumentRelease.id).where(DocumentRelease.job_id.in_((single, bulk)))).all()

    sent.answer = (202, None)
    for release_id in release_ids:
        publication_tasks.deliver_release.run(release_id)
    sent.answer = (204, None)
    for job_id in (single, bulk):
        _deliver(job_id)
        assert _row(job_id).attempts == 1
        _due_now(job_id)
    with TestingSessionLocal() as db:
        assert {db.get(DocumentRelease, release_id).status for release_id in release_ids} == {'sent'}

    sent.clear()
    sent.answer = (200, None)  # upgraded
    for job_id in (single, bulk):
        _deliver(job_id)
    assert [(event['event'], event['job_id'], event['classification']) for event in sent] == [
        ('document.metadata', job_id, 'confidential') for job_id in (single, bulk)
    ]
    assert _queued() == set()


def test_every_review_date_writer_queues_in_its_own_transaction():
    space = _space(interval=90)
    owner = login_as(space.owner.username)
    draft = make_doc(space, filename='entwurf.pdf')
    assert owner.put(f'/api/v1/portal/documents/{draft}/review', json={'review_due_at': '2030-01-01'}).status_code == 200
    assert _queued() == set()  # never released: the release will carry it

    job_id = _released(space)
    assert _queued() == set()
    for call in (
        lambda: owner.put(f'/api/v1/portal/documents/{job_id}/review', json={'review_due_at': '2030-01-01'}),
        lambda: owner.post(f'/api/v1/portal/documents/{job_id}/review/confirm'),
    ):
        assert call().status_code == 200
        assert _queued() == {job_id}
        _deliver(job_id)
        assert _queued() == set()

    _set_due(job_id, datetime.now(timezone.utc) - timedelta(days=1))
    document_freshness_pass()
    task_id = _review_tasks(job_id)[0].id
    assert owner.patch(f'/api/v1/portal/review-tasks/{task_id}', json={'status': 'done'}).status_code == 200
    assert _queued() == {job_id}


def test_a_rolled_back_change_queues_nothing():
    job_id = _released(_space())
    with TestingSessionLocal() as db:
        document_freshness.set_classification(db, db.get(Job, job_id), 'public')
        db.rollback()
    assert _classification(job_id) is None and _queued() == set()


def test_index_rebuild_and_restore_queue_every_current_release():
    space = _space()
    v1 = _released(space)
    v2 = make_doc(space, '# Neu\n', previous=v1, version=2)
    release(login_as(space.owner.username), v2)
    withdrawn = _released(space, filename='weg.pdf')
    with TestingSessionLocal() as db:
        db.add(KnowledgeWithdrawal(job_id=withdrawn))
        db.flush()
        requeue_releases_for_index_rebuild(db)
        queued = set(db.scalars(select(KnowledgeMetadataUpdate.job_id)).all())
        db.rollback()  # test.db holds releases of other modules
    assert v2 in queued and not queued & {v1, withdrawn}


# --- delivery ------------------------------------------------------------------


def test_delivery_sends_the_current_values_and_clears_the_row(sent):
    space = _space()
    owner = login_as(space.owner.username)
    job_id = _released(space)
    owner.put(f'/api/v1/portal/documents/{job_id}/review', json={'review_due_at': '2030-01-01'})
    _classify(owner, job_id, 'public')
    _deliver(job_id)
    with TestingSessionLocal() as db:
        reviewed = document_freshness.aware(db.get(Job, job_id).last_reviewed_at)
    assert sent == [{
        'event': 'document.metadata', 'job_id': job_id, 'classification': 'public',
        'last_reviewed_at': reviewed.isoformat(), 'review_due_at': '2030-01-01T00:00:00+00:00', 'tags': [],
    }]
    assert _row(job_id) is None
    _deliver(job_id)  # a second queue message is a no-op
    assert len(sent) == 1

    # Cleared values are sent as null, not left out.
    owner.put(f'/api/v1/portal/documents/{job_id}/review', json={'review_due_at': None})
    _classify(owner, job_id, None)
    _deliver(job_id)
    assert sent[1]['classification'] is None and sent[1]['review_due_at'] is None


def test_a_change_during_delivery_is_delivered_again_and_never_overtaken(sent):
    space = _space()
    owner = login_as(space.owner.username)
    job_id = _released(space)
    _classify(owner, job_id, 'public')

    def change():
        assert _classify(owner, job_id, 'confidential').status_code == 200
        # The old values are still on their way: a second worker waits.
        _deliver(job_id)
        assert len(sent) == 1
        assert publication_tasks.reconcile_due_releases() is not None

    sent.during = change
    _deliver(job_id)
    row = _row(job_id)
    assert row is not None and (row.lease_token, row.next_attempt_at, row.attempts) == (None, None, 0)
    _deliver(job_id)
    assert [event['classification'] for event in sent] == ['public', 'confidential']
    assert _row(job_id) is None


@pytest.mark.parametrize('answer', [
    (204, None),  # older Knowledge: the event is unknown there
    (202, None),
    (404, 'HTTP 404'),  # release still on its way
    (503, 'HTTP 503'),  # being indexed right now
    (0, 'connection refused'),
])
def test_only_200_counts_as_delivered(sent, monkeypatch, answer):
    monkeypatch.setattr(settings, 'publication_max_attempts', 1)
    space = _space()
    job_id = _released(space)
    _classify(login_as(space.owner.username), job_id, 'public')
    sent.answer = answer
    for attempt in (1, 2, 3):  # no last attempt
        _deliver(job_id)
        row = _row(job_id)
        assert row.attempts == attempt and row.lease_token is None and row.error_message
        assert document_freshness.aware(row.next_attempt_at) > datetime.now(timezone.utc)
        _deliver(job_id)  # not due yet
        assert len(sent) == attempt
        _due_now(job_id)
    sent.answer = (200, None)  # upgraded, or the document arrived
    _deliver(job_id)
    assert _row(job_id) is None


def test_unknown_document_that_will_never_arrive_is_given_up(sent):
    space = _space()
    owner = login_as(space.owner.username)
    failed = _released(space)
    _mark_sent(failed, 'failed')
    _classify(owner, failed, 'public')
    v1 = _released(space, filename='b.pdf')
    _classify(owner, v1, 'public')
    release(owner, make_doc(space, '# Neu\n', previous=v1, version=2, filename='b.pdf'))
    sent.answer = (404, 'HTTP 404')
    for job_id in (failed, v1):
        _deliver(job_id)
        assert _row(job_id) is None, job_id
    assert len(sent) == 2


def test_withdrawn_or_deleted_document_is_not_sent(sent):
    space = _space()
    job_id = _released(space)
    _classify(login_as(space.owner.username), job_id, 'public')
    gone = str(uuid.uuid4())
    with TestingSessionLocal() as db:
        db.add_all([KnowledgeWithdrawal(job_id=job_id), KnowledgeMetadataUpdate(job_id=gone)])
        db.commit()
    _deliver(job_id)
    _deliver(gone)
    assert sent == [] and _queued() == set()


def test_a_crashed_delivery_is_taken_over_when_its_lease_ends(sent, monkeypatch):
    space = _space()
    job_id = _released(space)
    _classify(login_as(space.owner.username), job_id, 'public')
    now = datetime.now(timezone.utc)
    enqueued: list[list] = []
    monkeypatch.setattr(
        publication_tasks.celery_app, 'send_task',
        lambda name, args=None, **kwargs: enqueued.append(args) if name == 'deliver_document_metadata' else None,
    )
    for lease_until, expected in ((now + timedelta(minutes=1), []), (now - timedelta(seconds=1), [[job_id]])):
        with TestingSessionLocal() as db:
            row = db.get(KnowledgeMetadataUpdate, job_id)
            row.lease_token, row.lease_until = 'crashed', lease_until
            db.commit()
        publication_tasks.reconcile_due_releases()
        assert enqueued == expected
    _deliver(job_id)
    assert len(sent) == 1 and _row(job_id) is None


def test_without_publication_settings_the_row_waits(sent, monkeypatch):
    space = _space()
    job_id = _released(space)
    _classify(login_as(space.owner.username), job_id, 'public')
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', '')
    _deliver(job_id)
    assert sent == [] and _row(job_id).error_message == 'Knowledge publication is not configured'


def test_the_tick_sends_a_new_change_before_a_backlog(monkeypatch):
    now = datetime.now(timezone.utc)
    with TestingSessionLocal() as db:
        db.add_all([
            KnowledgeMetadataUpdate(job_id='backlog', requested_at=now - timedelta(days=1)),
            KnowledgeMetadataUpdate(job_id='fresh', requested_at=now),
            KnowledgeMetadataUpdate(job_id='stuck', requested_at=now, attempts=3),
            KnowledgeMetadataUpdate(job_id='later', requested_at=now, next_attempt_at=now + timedelta(minutes=1)),
        ])
        db.commit()
    enqueued: list[str] = []
    monkeypatch.setattr(
        publication_tasks.celery_app, 'send_task',
        lambda name, args=None, **kwargs: enqueued.append(args[0]) if name == 'deliver_document_metadata' else None,
    )
    publication_tasks.reconcile_due_releases()
    assert enqueued == ['fresh', 'backlog', 'stuck']


def test_a_release_carries_the_values_at_send_time(sent):
    space = _space(interval=30)
    owner = login_as(space.owner.username)
    job_id = make_doc(space)
    release(owner, job_id)
    _classify(owner, job_id, 'confidential')
    owner.put(f'/api/v1/portal/documents/{job_id}/review', json={'review_due_at': '2030-01-01'})
    with TestingSessionLocal() as db:
        row = db.scalar(select(DocumentRelease).where(DocumentRelease.job_id == job_id))
        assert 'classification' not in row.payload  # the frozen payload stays as it was
        release_id = row.id
    publication_tasks.deliver_release.run(release_id)
    event = sent[0]
    assert event['event'] == 'document.released' and event['job_id'] == job_id
    assert event['classification'] == 'confidential'
    assert event['review_due_at'] == '2030-01-01T00:00:00+00:00' and event['last_reviewed_at']


# --- the space's own value ------------------------------------------------------


def test_space_classification_is_internal_until_an_owner_changes_it():
    space = _space()
    owner = login_as(space.owner.username)
    url = f'/api/v1/collections/{space.id}'
    assert owner.get(url).json()['classification'] == 'internal'
    assert owner.patch(url, json={'classification': 'public'}).json()['classification'] == 'public'
    assert owner.patch(url, json={'name': 'Neu'}).json()['classification'] == 'public'
    assert owner.patch(url, json={'classification': None}).json()['classification'] == 'public'
    # Not the space's visibility, in neither direction.
    assert owner.get(url).json()['visibility'] == 'restricted'
    assert owner.patch(url, json={'visibility': 'public'}).json()['classification'] == 'public'
    assert owner.patch(url, json={'classification': 'geheim'}).status_code == 422
    assert login_as(space.member.username).patch(url, json={'classification': 'internal'}).status_code == 403
    with TestingSessionLocal() as db:
        assert db.get(Collection, space.id).classification == 'public'

    created = owner.post('/api/v1/collections', json={
        'name': f'Handbuch {uuid.uuid4().hex[:6]}', 'description': 'Zweck', 'classification': 'confidential',
    })
    assert created.status_code == 200 and created.json()['classification'] == 'confidential', created.text


# --- tags ----------------------------------------------------------------------


def _tag(client, job_id: str, tags):
    return client.put(f'/api/v1/portal/documents/{job_id}/tags', json={'tags': tags})


def _tags(job_id: str) -> list[str]:
    with TestingSessionLocal() as db:
        return sorted(tag.name for tag in db.get(Job, job_id).tags)


def _attach(job_id: str, *names: str) -> None:
    """Tags on one version only, as an older version may have them."""
    with TestingSessionLocal() as db:
        routes._attach_tags(db, db.get(Job, job_id), list(names))
        db.commit()


def test_normalize_tags_drops_characters_the_database_refuses():
    assert normalize_tags(['a\0b', 'c\ud800d', '\0']) == ['ab', 'cd']


def test_normalize_tags_trims_lowercases_cuts_and_deduplicates():
    assert normalize_tags([' Vertrag ', 'vertrag', '', '  ', 'ARBEITSRECHT', 'X' * 70, 'x' * 64 + 'y']) == [
        'vertrag', 'arbeitsrecht', 'x' * 64,
    ]
    # One function for the upload form as well.
    assert routes._parse_tags('Vertrag, vertrag\nArbeitsrecht,,') == ['vertrag', 'arbeitsrecht']


def test_everyone_who_operates_the_document_sets_its_tags():
    space = _space()
    job_id = _released(space)
    expected = {'tags': ['arbeitsrecht', 'vertrag'], 'can_edit': True}
    # A member of the space who did not upload it (unlike the classification).
    member = login_as(space.member.username)
    response = _tag(member, job_id, [' Vertrag ', 'vertrag', 'Arbeitsrecht', ''])
    assert response.status_code == 200, response.text
    assert response.json() == expected
    assert member.get(f'/api/v1/portal/documents/{job_id}').json()['tags'] == expected
    assert _tags(job_id) == ['arbeitsrecht', 'vertrag']
    for client in (login_as(space.owner.username), login_as(_user('tadmin', UserRole.ADMIN).username)):
        assert _tag(client, job_id, ['Vertrag']).json() == {'tags': ['vertrag'], 'can_edit': True}
    for hidden in (space.reader, space.outsider):
        assert _tag(login_as(hidden.username), job_id, ['fremd']).status_code in (403, 404)
    assert _tags(job_id) == ['vertrag']
    assert _tag(member, str(uuid.uuid4()), ['x']).status_code == 404


def test_an_uploader_without_a_role_on_the_space_may_still_tag_it_like_review():
    space = _space()
    job_id = _released(space)
    with TestingSessionLocal() as db:
        db.get(Job, job_id).owner_id = space.member.id
        db.execute(delete(CollectionGrant).where(
            CollectionGrant.collection_id == space.id, CollectionGrant.role == CollectionRole.MEMBER
        ))
        db.commit()
    member = login_as(space.member.username)
    review = member.put(f'/api/v1/portal/documents/{job_id}/review', json={'review_due_at': None}).status_code
    assert _tag(member, job_id, ['eigen']).status_code == review


def test_tags_are_validated_before_they_are_normalized():
    space = _space()
    owner = login_as(space.owner.username)
    job_id = _released(space)
    assert _tag(owner, job_id, [f't{index}' for index in range(201)]).status_code == 422
    assert _tag(owner, job_id, ['x' * 201]).status_code == 422
    assert _tag(owner, job_id, [1]).status_code == 422
    assert owner.put(f'/api/v1/portal/documents/{job_id}/tags', json={}).status_code == 422
    assert _tags(job_id) == []
    assert _tag(owner, job_id, [f't{index}' for index in range(200)]).status_code == 200
    assert _tag(owner, job_id, ['X' * 200]).json()['tags'] == ['x' * 64]
    assert _tag(owner, job_id, []).json() == {'tags': [], 'can_edit': True}
    assert _tags(job_id) == []


def test_tags_belong_to_the_lineage_and_reach_knowledge_without_indexing(sent):
    space = _space()
    owner = login_as(space.owner.username)
    v1 = _released(space)
    draft = make_doc(space, '# Neu\n', previous=v1, version=2)
    other = _released(space, filename='anderes.pdf')
    with TestingSessionLocal() as db:
        before = {job_id: db.get(Job, job_id).updated_at for job_id in (v1, draft)}
    assert _tag(owner, v1, ['Vertrag', 'arbeitsrecht']).status_code == 200
    assert _tags(v1) == _tags(draft) == ['arbeitsrecht', 'vertrag']
    with TestingSessionLocal() as db:
        assert {job_id: db.get(Job, job_id).updated_at for job_id in (v1, draft)} == before
    assert _tags(other) == []
    # Only the released version is known to Knowledge.
    assert _queued() == {v1}
    _deliver(v1)
    assert sent[-1]['event'] == 'document.metadata' and sent[-1]['tags'] == ['arbeitsrecht', 'vertrag']
    assert _queued() == set()

    # Replaced, not added; set on any version of the lineage.
    assert _tag(owner, draft, ['neu']).status_code == 200
    assert _tags(v1) == _tags(draft) == ['neu']
    assert _queued() == {v1}
    # The preview (and so the snapshot) shows the tags of job_tags.
    preview = owner.get(f'/api/v1/portal/documents/{draft}').json()
    assert preview['tags'] == {'tags': ['neu'], 'can_edit': True}
    assert '\ntags:\n- neu\n' in preview['markdown']

    release(owner, draft)
    with TestingSessionLocal() as db:
        row = db.scalar(select(DocumentRelease).where(DocumentRelease.job_id == draft))
        assert row.payload['frontmatter']['tags'] == ['neu']
        release_id = row.id
    assert _tag(owner, draft, ['später']).status_code == 200
    publication_tasks.deliver_release.run(release_id)
    event = sent[-1]
    # Live at send time, like the classification.
    assert event['event'] == 'document.released' and event['tags'] == ['später']

    # The superseded version is read-only.
    assert _tag(owner, v1, ['alt']).status_code == 409
    assert owner.get(f'/api/v1/portal/documents/{v1}').json()['tags'] == {'tags': ['später'], 'can_edit': False}


def test_a_rolled_back_tag_change_queues_nothing():
    job_id = _released(_space())
    with TestingSessionLocal() as db:
        document_freshness.set_tags(db, db.get(Job, job_id), ['zurück'])
        db.rollback()
    assert _tags(job_id) == [] and _queued() == set()


def test_set_tags_refreshes_the_loaded_versions_and_reuses_tag_rows():
    space = _space()
    v1 = _released(space)
    v2 = make_doc(space, '# Neu\n', previous=v1, version=2)
    shared = f'geteilt-{uuid.uuid4().hex[:6]}'
    _attach(make_doc(space, filename='andere.pdf'), shared)
    with TestingSessionLocal() as db:
        jobs = [db.get(Job, v1), db.get(Job, v2)]
        assert [job.tags for job in jobs] == [[], []]  # loaded before the change
        document_freshness.set_tags(db, jobs[0], [shared, 'eins'])
        assert [sorted(tag.name for tag in job.tags) for job in jobs] == [sorted([shared, 'eins'])] * 2
        db.commit()
        assert db.scalar(select(func.count(Tag.id)).where(Tag.name == shared)) == 1


def test_collection_tags_count_the_newest_version_of_every_document():
    space = _space()
    owner = login_as(space.owner.username)
    old = make_doc(space)
    make_doc(space, '# Neu\n', previous=old, version=2, frontmatter='tags:\n- yaml\n')
    _attach(old, 'veraltet')  # only on the older version
    first = make_doc(space, filename='a.pdf')
    second = make_doc(space, filename='b.pdf')
    withdrawn = _released(space, filename='weg.pdf')
    assert _tag(owner, first, ['vertrag', 'zeit']).status_code == 200
    assert _tag(owner, second, ['vertrag', 'arbeit']).status_code == 200
    assert _tag(owner, withdrawn, ['geheim']).status_code == 200
    with TestingSessionLocal() as db:
        db.add(KnowledgeWithdrawal(job_id=withdrawn, status='sent'))
        db.commit()
    elsewhere = _space()
    _attach(make_doc(elsewhere), 'fremd')

    expected = {'items': [
        {'name': 'vertrag', 'count': 2}, {'name': 'arbeit', 'count': 1}, {'name': 'zeit', 'count': 1},
    ]}
    for user in (space.owner, space.member):
        response = login_as(user.username).get(f'/api/v1/portal/collections/{space.id}/tags')
        assert response.status_code == 200, response.text
        assert response.json() == expected
    assert login_as(space.outsider.username).get(f'/api/v1/portal/collections/{space.id}/tags').status_code == 404
    assert owner.get(f'/api/v1/portal/collections/{uuid.uuid4()}/tags').status_code == 404
