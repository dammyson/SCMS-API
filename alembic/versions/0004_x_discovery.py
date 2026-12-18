"""X discovery: monitored accounts, discovered posts and the X API call log

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-10 19:26:51.210969
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = '0004'
down_revision: str | None = '0003'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    
    op.create_table('x_accounts',
    sa.Column('username', sa.String(length=15), nullable=False),
    sa.Column('username_key', sa.String(length=15), nullable=False),
    sa.Column('x_user_id', sa.String(length=32), nullable=True),
    sa.Column('display_name', sa.String(length=100), nullable=True),
    sa.Column('verified_type', sa.String(length=16), nullable=True),
    sa.Column('protected', sa.Boolean(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('verification_error', sa.Text(), nullable=True),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('source_id', sa.Uuid(), nullable=False),
    sa.Column('since_id', sa.String(length=32), nullable=True),
    sa.Column('last_polled_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('created_by', sa.Uuid(), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('version', sa.Integer(), server_default='1', nullable=False),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], name=op.f('fk_x_accounts_created_by_users')),
    sa.ForeignKeyConstraint(['source_id'], ['sources.id'], name=op.f('fk_x_accounts_source_id_sources')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_x_accounts')),
    sa.UniqueConstraint('username_key', name=op.f('uq_x_accounts_username_key')),
    sa.UniqueConstraint('x_user_id', name=op.f('uq_x_accounts_x_user_id'))
    )
    op.create_index(op.f('ix_x_accounts_source_id'), 'x_accounts', ['source_id'], unique=False)
    op.create_table('x_api_calls',
    sa.Column('endpoint', sa.String(length=64), nullable=False),
    sa.Column('trigger', sa.String(length=16), nullable=False),
    sa.Column('account_id', sa.Uuid(), nullable=True),
    sa.Column('requested_by', sa.Uuid(), nullable=True),
    sa.Column('status_code', sa.Integer(), nullable=True),
    sa.Column('ok', sa.Boolean(), nullable=False),
    sa.Column('posts_read', sa.Integer(), nullable=False),
    sa.Column('users_read', sa.Integer(), nullable=False),
    sa.Column('estimated_cost_usd', sa.Float(), nullable=False),
    sa.Column('rate_limit_remaining', sa.Integer(), nullable=True),
    sa.Column('rate_limit_reset_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('trace_id', sa.String(length=64), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['account_id'], ['x_accounts.id'], name=op.f('fk_x_api_calls_account_id_x_accounts'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['requested_by'], ['users.id'], name=op.f('fk_x_api_calls_requested_by_users')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_x_api_calls'))
    )
    op.create_index('ix_x_api_calls_created', 'x_api_calls', ['created_at'], unique=False)
    op.create_table('x_posts',
    sa.Column('post_id', sa.String(length=32), nullable=False),
    sa.Column('account_id', sa.Uuid(), nullable=True),
    sa.Column('source_item_id', sa.Uuid(), nullable=True),
    sa.Column('author_id', sa.String(length=32), nullable=False),
    sa.Column('author_name', sa.String(length=100), nullable=True),
    sa.Column('author_username', sa.String(length=15), nullable=False),
    sa.Column('text', sa.Text(), nullable=True),
    sa.Column('url', sa.Text(), nullable=False),
    sa.Column('lang', sa.String(length=8), nullable=True),
    sa.Column('media', sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'), nullable=False),
    sa.Column('has_media', sa.Boolean(), nullable=False),
    sa.Column('metrics', sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'), nullable=False),
    sa.Column('like_count', sa.Integer(), nullable=False),
    sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('discovered_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('retention_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('purged', sa.Boolean(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['account_id'], ['x_accounts.id'], name=op.f('fk_x_posts_account_id_x_accounts'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['source_item_id'], ['source_items.id'], name=op.f('fk_x_posts_source_item_id_source_items')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_x_posts')),
    sa.UniqueConstraint('post_id', name=op.f('uq_x_posts_post_id'))
    )
    op.create_index(op.f('ix_x_posts_account_id'), 'x_posts', ['account_id'], unique=False)
    op.create_index(op.f('ix_x_posts_author_username'), 'x_posts', ['author_username'], unique=False)
    op.create_index('ix_x_posts_published', 'x_posts', ['published_at'], unique=False)
    op.create_index(op.f('ix_x_posts_retention_until'), 'x_posts', ['retention_until'], unique=False)
    op.create_index(op.f('ix_x_posts_source_item_id'), 'x_posts', ['source_item_id'], unique=False)



def downgrade() -> None:
    
    op.drop_index(op.f('ix_x_posts_source_item_id'), table_name='x_posts')
    op.drop_index(op.f('ix_x_posts_retention_until'), table_name='x_posts')
    op.drop_index('ix_x_posts_published', table_name='x_posts')
    op.drop_index(op.f('ix_x_posts_author_username'), table_name='x_posts')
    op.drop_index(op.f('ix_x_posts_account_id'), table_name='x_posts')
    op.drop_table('x_posts')
    op.drop_index('ix_x_api_calls_created', table_name='x_api_calls')
    op.drop_table('x_api_calls')
    op.drop_index(op.f('ix_x_accounts_source_id'), table_name='x_accounts')
    op.drop_table('x_accounts')

