"""users.kind: people and technical identities

Revision ID: 0011_technical_principals
Revises: 0010_chat_channel_identity

A technical identity (Weave-Ingest, `wti_...` token) gets a `users` row of
kind 'technical' on its first call, so rate limits, conversations and
feedback hang on it as they do on a person. Every existing row is a person.

The downgrade only drops the column: without credentials those rows can do
nothing in the older release. A later upgrade recognises them again by their
name, `technical:<own id>` -- otherwise their ids would stay taken by
"people" and the identities locked out.
"""

from alembic import op
import sqlalchemy as sa


revision = '0011_technical_principals'
down_revision = '0010_chat_channel_identity'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('users', sa.Column('kind', sa.String(length=16), server_default='user', nullable=False))
    if op.get_context().as_sql:
        # `--sql` has no rows to look at. Only a database that was downgraded
        # from this release could hold any to mark.
        return

    users = sa.table(
        'users', sa.column('id', sa.Uuid(as_uuid=True)), sa.column('username', sa.String), sa.column('kind', sa.String)
    )
    bind = op.get_bind()
    rows = bind.execute(sa.select(users.c.id, users.c.username).where(users.c.username.like('technical:%'))).all()
    for user_id, username in rows:
        if username == f'technical:{user_id}':
            bind.execute(sa.update(users).where(users.c.id == user_id).values(kind='technical'))


def downgrade() -> None:
    op.drop_column('users', 'kind')
