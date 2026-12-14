FROM python:3.13-slim

WORKDIR /app

ARG TARGETARCH

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1

# Runtime libraries required by OpenCV/PaddleOCR inside slim images.
RUN apt-get update \
	&& apt-get install -y --no-install-recommends \
		build-essential \
		libglib2.0-0 \
		libsm6 \
		libxext6 \
		libxrender1 \
		libx11-6 \
		libxcb1 \
		libgl1 \
	&& rm -rf /var/lib/apt/lists/*

# --require-hashes rejects any artifact whose digest is not in the lock;
# regenerate the lock via the command documented in requirements.in.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /app/requirements.txt

# PaddlePaddle: the CPU wheel from PyPI by default, on every architecture --
# the published image is CPU-only. Build with --build-arg PADDLE_GPU=true to
# get the CUDA 12.9 wheel from Paddle's own index instead (amd64 only; no GPU
# wheel exists for aarch64). That index is outside our control and has been
# unreachable or missing the version, which must not break the release.
# The GPU wheel is ahead of the CPU one: 3.4.0 (pickle RCE / Zip Slip fixes)
# exists only on Paddle's own index, and only for cu129/cu130 -- the cu126
# index stops at 3.3.1. Bring the CPU pin up once 3.4.x reaches PyPI.
ARG PADDLE_GPU=false
RUN if [ "$PADDLE_GPU" = "true" ] && [ "$TARGETARCH" = "amd64" ]; then \
			pip install --no-cache-dir paddlepaddle-gpu==3.4.0 \
				--extra-index-url https://www.paddlepaddle.org.cn/packages/stable/cu129/; \
		else \
			pip install --no-cache-dir paddlepaddle==3.2.1; \
		fi

# Worker-only extras, version- and hash-locked (supply-chain hardening):
# - onnxruntime: PaddleOCR doc parser engines (PP-StructureV3)
# - pypdfium2: renders PDF pages to images for the OpenAI vision pipeline
# - paddleocr[doc-parser]: PP-StructureV3 and PaddleOCR-VL document parsing
# --require-hashes rejects any artifact not matching the recorded hashes; the
# lock is regenerated via the command documented in requirements-worker.in.
# Note: like the previous unpinned install, the paddleocr tree pins pyyaml to
# 6.0.2 via paddlex, overriding the 6.0.3 pin from requirements.txt.
COPY requirements-worker.txt /app/requirements-worker.txt
RUN pip install --no-cache-dir --require-hashes -r /app/requirements-worker.txt

COPY app /app/app
# Migrations are applied by the ingest backend only; the worker ships them to
# know the schema it needs (app/core/version.code_db_head) and to wait for
# it instead of failing documents (app/workers/schema_guard.py).
COPY alembic /app/alembic

# Non-root runtime user. UID/GID 1000 and the home directory match the Helm
# chart (podSecurityContext runAsUser/runAsGroup 1000, HOME=/home/weave-ingest),
# so the image behaves identically under compose and under Kubernetes instead
# of running as root in the one and as 1000 in the other.
RUN groupadd --gid 1000 weave-ingest \
	&& useradd --uid 1000 --gid 1000 --home-dir /home/weave-ingest --create-home weave-ingest \
	&& mkdir -p /app/backend/storage \
	&& chown -R weave-ingest:weave-ingest /app /home/weave-ingest

# Release version, passed in by release.yml ("dev" for local builds). The
# service reports it so Weave-Ingest's status page can flag a deployment
# running mixed versions. Declared after the last RUN so a new version does
# not invalidate the cached install layers.
ARG WEAVE_VERSION=dev
ENV WEAVE_VERSION=$WEAVE_VERSION

USER weave-ingest

# PaddleOCR downloads model weights at runtime into $HOME/.paddlex and
# $HOME/.paddleocr. Docker does not read the home directory from /etc/passwd,
# so HOME must be set explicitly or it would default to "/" (not writable for
# this user) and every model download would fail.
ENV HOME=/home/weave-ingest

# exec: celery replaces the shell as PID 1, so it receives the SIGTERM of a
# pod deletion or `docker stop` itself and runs its warm shutdown (finish the
# running task, then exit) within terminationGracePeriodSeconds /
# stop_grace_period. Without exec, whether sh forwards the signal is not
# guaranteed.
CMD ["sh", "-c", "exec celery -A app.workers.tasks worker --loglevel=${CELERY_LOG_LEVEL:-info} --pool=${CELERY_WORKER_POOL:-prefork} --queues=${CELERY_QUEUES:-weave.ingest.ocr,weave.ingest.ocr.interactive,weave.ingest.default} --concurrency=${CELERY_WORKER_CONCURRENCY:-1} --prefetch-multiplier=${CELERY_PREFETCH_MULTIPLIER:-1} -Ofair --max-tasks-per-child=${CELERY_MAX_TASKS_PER_CHILD:-5}"]
