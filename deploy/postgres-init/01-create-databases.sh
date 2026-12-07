#!/bin/sh
# Database roles and databases of the Compose stack.
#
# Runs automatically ONCE, the first time the postgres container starts
# against an empty $PGDATA (the official image executes every *.sh/*.sql
# under /docker-entrypoint-initdb.d/ only on a brand-new data directory).
# An EXISTING installation is never changed automatically: the operator
# runs this same script by hand once (deploy/README.md, "Database roles"):
#
#   docker compose -f deploy/docker-compose.weave.yml exec postgres \
#     sh /docker-entrypoint-initdb.d/01-create-databases.sh
#
# Every statement is idempotent, so a repeated run only re-applies the
# passwords and grants.
#
# Roles -- fixed names, one per service, none of them a superuser:
#   weave_ingest       owner of $POSTGRES_DB (weave_ingest)
#   weave_knowledge    owner of weave_knowledge
#   weave_api          owner of weave_api
#   weave_retrieval_ro CONNECT on weave_knowledge, SELECT on the contract
#                      tables of contracts/chunk-store.md only (ADR-0005)
# $POSTGRES_USER (the superuser) is used by this script and by nobody else.
#
# Passwords come from this container's environment (docker-compose.weave.yml,
# rendered from weave.yaml) and go in as psql variables (:'name' quotes them
# as literals), never by text substitution into the SQL.
set -eu

for var in INGEST_DB_PASSWORD KNOWLEDGE_DB_PASSWORD API_DB_PASSWORD RETRIEVAL_DB_PASSWORD; do
    eval "value=\${$var:-}"
    if [ -z "$value" ]; then
        echo "01-create-databases.sh: $var is empty -- refusing to create a role without a password." >&2
        exit 1
    fi
done

INGEST_DB="${POSTGRES_DB:-weave_ingest}"

psql_admin() {
    psql -v ON_ERROR_STOP=1 -qtAX --username "$POSTGRES_USER" "$@"
}

# --- Roles and databases (maintenance connection) ---------------------------
psql_admin --dbname postgres \
    -v ingest_pw="$INGEST_DB_PASSWORD" -v knowledge_pw="$KNOWLEDGE_DB_PASSWORD" \
    -v api_pw="$API_DB_PASSWORD" -v ro_pw="$RETRIEVAL_DB_PASSWORD" \
    -v ingest_db="$INGEST_DB" <<'SQL'
SELECT format('CREATE ROLE %I', r) FROM unnest(ARRAY['weave_ingest', 'weave_knowledge', 'weave_api', 'weave_retrieval_ro']) AS r
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r)\gexec
-- Re-applied on every run: a rotated password arrives, and a role that
-- existed before cannot keep a privilege it must not have.
SELECT format('ALTER ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L', r, pw)
FROM (VALUES ('weave_ingest', :'ingest_pw'), ('weave_knowledge', :'knowledge_pw'),
             ('weave_api', :'api_pw'), ('weave_retrieval_ro', :'ro_pw')) AS t(r, pw)\gexec

SELECT format('CREATE DATABASE %I OWNER %I', d, o)
FROM (VALUES ('weave_knowledge', 'weave_knowledge'), ('weave_api', 'weave_api')) AS t(d, o)
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = d)\gexec
SELECT format('ALTER DATABASE %I OWNER TO %I', d, o)
FROM (VALUES (:'ingest_db', 'weave_ingest'), ('weave_knowledge', 'weave_knowledge'), ('weave_api', 'weave_api')) AS t(d, o)\gexec

-- Nobody but the owner (and the read-only role on weave_knowledge) may
-- connect or create temporary tables; PUBLIC has both by default.
SELECT format('REVOKE CONNECT, TEMPORARY ON DATABASE %I FROM PUBLIC', d)
FROM unnest(ARRAY[:'ingest_db', 'weave_knowledge', 'weave_api']) AS d\gexec
GRANT CONNECT ON DATABASE weave_knowledge TO weave_retrieval_ro;
SQL

# --- Inside each database -----------------------------------------------------
# On a fresh cluster there is nothing to hand over yet (Alembic creates every
# table later as the service role). On an existing installation the tables
# still belong to the superuser that ran the old migrations; they move to the
# database owner here, except objects that belong to an extension (pgvector).
transfer_objects() {
    db="$1"
    owner="$2"
    psql_admin --dbname "$db" -v owner="$owner" <<'SQL'
SELECT format('ALTER %s %I.%I OWNER TO %I',
              CASE c.relkind WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW'
                             WHEN 'S' THEN 'SEQUENCE' WHEN 'f' THEN 'FOREIGN TABLE' ELSE 'TABLE' END,
              n.nspname, c.relname, :'owner')
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
  AND pg_get_userbyid(c.relowner) <> :'owner'
  -- sequences owned by a column follow their table
  AND NOT (c.relkind = 'S' AND EXISTS (SELECT FROM pg_depend d WHERE d.objid = c.oid AND d.deptype IN ('a', 'i')))
  AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e')\gexec
SELECT format('ALTER TYPE %I.%I OWNER TO %I', n.nspname, t.typname, :'owner')
FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
WHERE n.nspname = 'public' AND t.typtype IN ('e', 'd', 'r', 'm')
  AND pg_get_userbyid(t.typowner) <> :'owner'
  AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = t.oid AND d.deptype = 'e')\gexec
SELECT format('ALTER ROUTINE %s OWNER TO %I', p.oid::regprocedure, :'owner')
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public' AND p.prokind IN ('f', 'p')
  AND pg_get_userbyid(p.proowner) <> :'owner'
  AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')\gexec
SQL
}

transfer_objects "$INGEST_DB" weave_ingest
transfer_objects weave_api weave_api

# weave_knowledge: pgvector needs a superuser to install, so it is created
# here; Weave-Knowledge's own `CREATE EXTENSION IF NOT EXISTS vector` then
# finds it and does nothing. The read-only role gets SELECT on exactly the
# contract tables that exist (Weave-Knowledge migration 0014 grants them on
# a fresh install, where they do not exist yet) and nothing else; the old
# "every future table" default privilege is withdrawn.
psql_admin --dbname weave_knowledge -c 'CREATE EXTENSION IF NOT EXISTS vector'
transfer_objects weave_knowledge weave_knowledge
psql_admin --dbname weave_knowledge -v superuser="$POSTGRES_USER" <<'SQL'
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public REVOKE ALL ON TABLES FROM weave_retrieval_ro', :'superuser')\gexec
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM weave_retrieval_ro;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM weave_retrieval_ro;
GRANT USAGE ON SCHEMA public TO weave_retrieval_ro;
-- Contract tables (contracts/chunk-store.md "DB-Rolle"); same list as
-- Weave-Knowledge migration 0014 and the Helm db-bootstrap job.
SELECT format('GRANT SELECT ON public.%I TO weave_retrieval_ro', t)
FROM unnest(ARRAY['collections', 'documents', 'chunks', 'knowledge_memory', 'knowledge_cards']) AS t
WHERE to_regclass(format('public.%I', t)) IS NOT NULL\gexec
SQL

echo "01-create-databases.sh: roles weave_ingest, weave_knowledge, weave_api, weave_retrieval_ro and their databases are in place."
