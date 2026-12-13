"""Knowledge memory build task (ADR-0009, app/services/memory.py).

Enqueued only by the periodic collection_sync_tick through
`schedule_memory_builds()`, one run per collection whose memory is due --
the debounce state lives in the database, so no trigger is lost to a
restart and a bulk import still costs a single run per collection.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from app.core.db import SessionLocal
from app.services import memory
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

BUILD_TASK_NAME = 'weave.knowledge.build_memory'
# P3-11: the claim the tick took for this build (memory.claim_due_builds),
# as a message header -- an older worker ignores it, while a new task
# argument would fail there with a TypeError during a rollout.
CLAIM_HEADER = 'weave_memory_claimed_at'


@celery_app.task(name=BUILD_TASK_NAME, bind=True, acks_late=True, reject_on_worker_lost=True)
def build_memory(self, collection_slug: str) -> None:
    """Build one collection's memory. Runs on the background queue (P3-11),
    so it may wait behind a long reindex_all: with the claim from its header
    it does nothing once the tick has claimed the collection again. It stops
    before further model work at a deadline that leaves the claim margin
    free, and the per-message hard time limit (schedule_memory_builds) ends
    it before the claim could go stale and be handed to a second build."""
    claimed_at = getattr(self.request, CLAIM_HEADER, None)
    started_at = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        memory.build_collection_memory(db, collection_slug, claimed_at=claimed_at, started_at=started_at)
    except Exception:  # noqa: BLE001 - a failed build is claimable again later
        logger.exception('knowledge memory: build for collection %s failed', collection_slug)
    finally:
        db.close()


def schedule_memory_builds() -> int:
    """Enqueue a build for every due collection; returns how many. A send
    that never reaches the broker leaves the claim to go stale, after which
    the collection is due again."""
    db = SessionLocal()
    try:
        claims = memory.claim_due_builds(db)
    finally:
        db.close()
    for slug, claimed_at in claims:
        celery_app.send_task(
            BUILD_TASK_NAME, args=[slug], headers={CLAIM_HEADER: claimed_at},
            time_limit=memory._build_stale_seconds() - 60,
        )
    return len(claims)
