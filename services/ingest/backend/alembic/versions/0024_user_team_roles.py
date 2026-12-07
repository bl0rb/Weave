"""add reader/member roles to team memberships"""

from alembic import op
import sqlalchemy as sa

revision = '0024_user_team_roles'
down_revision = '0023_managed_bot_kinds'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('user_teams', sa.Column('role', sa.String(16), nullable=False, server_default='member'))


def downgrade() -> None:
    # Without the column every membership is a full member again: refuse
    # instead of silently promoting readers.
    readers = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM user_teams WHERE role <> 'member'")).scalar()
    if readers:
        raise RuntimeError(
            f'{readers} team memberships are not plain member; downgrading below 0024_user_team_roles '
            'would promote them to members. Change or remove them first.'
        )
    op.drop_column('user_teams', 'role')
