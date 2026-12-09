FROM python:3.14-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# requirements.txt is a plain `pip freeze` (no --generate-hashes) for now --
# see requirements.in's header -- so this installs without --require-hashes,
# unlike Weave-Ingest's Dockerfile. Switch to --require-hashes once the lock
# is regenerated with pip-compile.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app /app/app
COPY alembic /app/alembic
COPY alembic.ini /app/alembic.ini
COPY entrypoint.sh /app/entrypoint.sh
RUN tr -d '\r' < /app/entrypoint.sh > /app/entrypoint.sh.tmp && mv /app/entrypoint.sh.tmp /app/entrypoint.sh && chmod +x /app/entrypoint.sh

# Non-root runtime user, same discipline as Weave-Ingest's Dockerfile.
RUN groupadd --gid 1000 weave-knowledge \
	&& useradd --uid 1000 --gid 1000 --home-dir /home/weave-knowledge --create-home weave-knowledge \
	&& chown -R weave-knowledge:weave-knowledge /app /home/weave-knowledge

# Release version, passed in by release.yml ("dev" for local builds). The
# service reports it so Weave-Ingest's status page can flag a deployment
# running mixed versions. Declared after the last RUN so a new version does
# not invalidate the cached install layers.
ARG WEAVE_VERSION=dev
ENV WEAVE_VERSION=$WEAVE_VERSION

USER weave-knowledge

EXPOSE 8000

CMD ["/app/entrypoint.sh"]
