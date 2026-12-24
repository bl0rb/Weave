"""add client_certificates + technical_identities.auth_mode (mTLS for MCP)

Revision ID: 0075_mcp_client_certificates
Revises: 0074_benchmark_document_source

External MCP connections (technical identities) choose how they
authenticate on Weave-Tools' MCP surface: 'bearer' (the token, as before),
'mtls' (a centrally managed client certificate only) or 'bearer_mtls'
(both). client_certificates holds the public certificates (never a private
key); technical_identities gets auth_mode and the selected certificate.

auth_mode is NOT NULL with server_default 'bearer', so every existing row
keeps working exactly as before, and restoring an older backup archive
without the column still inserts. The certificate FK is RESTRICT: a
certificate in use cannot be deleted. sqlite-compatible on purpose:
batch_alter_table with named constraints (see 0050 / 0067).
"""

import sqlalchemy as sa
from alembic import op

revision = '0075_mcp_client_certificates'
down_revision = '0074_benchmark_document_source'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'client_certificates',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('certificate_pem', sa.Text(), nullable=False),
        sa.Column('fingerprint_sha256', sa.String(length=64), nullable=False),
        sa.Column('subject', sa.String(length=1024), nullable=False),
        sa.Column('issuer', sa.String(length=1024), nullable=False),
        sa.Column('serial_number', sa.String(length=64), nullable=False),
        sa.Column('not_before', sa.DateTime(timezone=True), nullable=False),
        sa.Column('not_after', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_by', sa.String(length=36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        'ix_client_certificates_fingerprint_sha256', 'client_certificates', ['fingerprint_sha256'], unique=True
    )
    op.create_index('ix_client_certificates_created_by', 'client_certificates', ['created_by'])

    with op.batch_alter_table('technical_identities') as batch:
        batch.add_column(sa.Column('auth_mode', sa.String(length=16), nullable=False, server_default='bearer'))
        batch.add_column(sa.Column('client_certificate_id', sa.String(length=36), nullable=True))
        batch.create_foreign_key(
            'fk_technical_identities_client_certificate_id',
            'client_certificates',
            ['client_certificate_id'],
            ['id'],
            ondelete='RESTRICT',
        )
        batch.create_index('ix_technical_identities_client_certificate_id', ['client_certificate_id'])
        batch.create_check_constraint(
            'ck_technical_identities_auth_mode', "auth_mode IN ('bearer', 'mtls', 'bearer_mtls')"
        )
        batch.create_check_constraint(
            'ck_technical_identities_client_certificate',
            "auth_mode = 'bearer' OR client_certificate_id IS NOT NULL",
        )


def downgrade() -> None:
    conn = op.get_bind()
    if conn.execute(sa.text(
        "SELECT 1 FROM technical_identities WHERE auth_mode <> 'bearer' AND revoked_at IS NULL LIMIT 1"
    )).first():
        # The previous release only knows bearer tokens: silently turning an
        # mTLS-only connection into a bearer one would widen access.
        raise RuntimeError(
            'technical identities still use mTLS; switch them to bearer or revoke them before downgrading'
        )
    with op.batch_alter_table('technical_identities') as batch:
        batch.drop_constraint('ck_technical_identities_client_certificate', type_='check')
        batch.drop_constraint('ck_technical_identities_auth_mode', type_='check')
        batch.drop_index('ix_technical_identities_client_certificate_id')
        batch.drop_constraint('fk_technical_identities_client_certificate_id', type_='foreignkey')
        batch.drop_column('client_certificate_id')
        batch.drop_column('auth_mode')
    op.drop_index('ix_client_certificates_created_by', table_name='client_certificates')
    op.drop_index('ix_client_certificates_fingerprint_sha256', table_name='client_certificates')
    op.drop_table('client_certificates')
