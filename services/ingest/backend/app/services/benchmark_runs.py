"""Clean-up of profile comparisons ('Profile vergleichen',
app/api/portal_benchmark.py).

benchmark_runs.source_job_id has no foreign key (see migration
0074_benchmark_document_source), so nothing cascades from the document:
whoever deletes a document or replaces a run deletes the variant jobs here,
before the run row. Deleting the run first would SET NULL the variants'
benchmark_run_id and turn them into ordinary-looking documents.
"""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, defer

from app.models.models import BenchmarkRun, Job, JobArtifact


def delete_variant_jobs(db: Session, run: BenchmarkRun, *, keep_job_id: str | None = None) -> int:
    """Delete the run's variant jobs (all, or all but `keep_job_id`).
    Returns how many were deleted. A variant still running is deleted too:
    the worker only writes its result while it owns the claim on the row."""
    query = select(Job).where(Job.benchmark_run_id == run.id).options(defer(Job._result_markdown))
    if keep_job_id is not None:
        query = query.where(Job.id != keep_job_id)
    jobs = db.scalars(query).all()
    if not jobs:
        return 0
    # Artifact rows first, so the ORM cascade never loads their payloads.
    db.execute(delete(JobArtifact).where(JobArtifact.job_id.in_([job.id for job in jobs])))
    for job in jobs:
        db.delete(job)
    return len(jobs)


def delete_run(db: Session, run: BenchmarkRun) -> None:
    delete_variant_jobs(db, run)
    db.flush()  # the variants go before the run (jobs.benchmark_run_id is SET NULL)
    db.delete(run)


def delete_runs_for_document(db: Session, job_id: str) -> None:
    """Every comparison of the document `job_id`, with its variant jobs."""
    for run in db.scalars(select(BenchmarkRun).where(BenchmarkRun.source_job_id == job_id)).all():
        delete_run(db, run)
