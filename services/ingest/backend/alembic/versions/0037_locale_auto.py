"""reset users.locale: language now follows the browser by default

Revision ID: 0037_locale_auto
Revises: 0036_bot_grants
Create Date: 2026-09-29

The language switch gains an Auto option (browser language via
Accept-Language) and Auto becomes the default. A stored account locale
still beats the browser wherever the account is used (weave-api mirrors
it), so this clears every stored choice once -- together with the cookie
rename in frontend/src/i18n/config.ts everyone starts on Auto and can
re-pick DE/EN explicitly.

The previous choices are not recorded, so downgrade() cannot restore
them. It refuses while any account holds a locale picked after this
reset: a later re-upgrade would run the reset again and
wipe those choices a second time. Clearing them is the operator's
decision, never the migration's.
"""

from alembic import op
import sqlalchemy as sa


revision = '0037_locale_auto'
down_revision = '0036_bot_grants'
branch_labels = None
depends_on = None


_users = sa.table('users', sa.column('locale', sa.String))


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(_users.update().values(locale=None))


def downgrade() -> None:
    # The pre-reset choices are not recoverable (see the module docstring).
    # Choices made since then would be wiped by the next upgrade: refuse.
    bind = op.get_bind()
    stored = bind.execute(
        sa.select(sa.func.count()).select_from(_users).where(_users.c.locale.is_not(None))
    ).scalar_one()
    if stored:
        raise RuntimeError(
            f'{stored} accounts have a stored language choice; downgrading below 0037_locale_auto '
            'would let the next upgrade reset them again. Keep this revision or clear users.locale '
            'yourself first.'
        )
