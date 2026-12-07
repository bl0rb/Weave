from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool, text

from app.core.config import settings
from app.database.base import Base
from app.models import models  # noqa: F401

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

# Keep Alembic bound to the same resolved URL as the app runtime.
# This avoids auth drift when compose provides POSTGRES_* vars instead of
# a raw DATABASE_URL.
# '%%': the ini parser behind set_main_option interpolates '%', and a
# URL-encoded password character (%40, %23, ...) would abort the migration.
config.set_main_option('sqlalchemy.url', settings.database_url.replace('%', '%%'))


def run_migrations_offline() -> None:
    url = config.get_main_option('sqlalchemy.url')
    context.configure(
        url=url, target_metadata=target_metadata, literal_binds=True,
        compare_type=True, transaction_per_migration=True,
    )

    with context.begin_transaction():
        context.run_migrations()


# Serializes concurrent `alembic upgrade` runs, e.g. several replicas
# starting at once. Session-level on purpose: it spans every migration
# transaction and is released when the connection closes.
_MIGRATION_LOCK_KEY = 7302000001


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix='sqlalchemy.',
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        if connection.dialect.name == 'postgresql':
            connection.execute(text('SELECT pg_advisory_lock(:key)'), {'key': _MIGRATION_LOCK_KEY})
            connection.commit()
        context.configure(
            connection=connection, target_metadata=target_metadata,
            compare_type=True, transaction_per_migration=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
