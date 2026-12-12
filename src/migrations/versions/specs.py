import sqlalchemy as sa
from alembic import op

revision = "specs_001"
down_revision = "review_chunks_001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "specs",
        sa.Column(
            "scope_id", sa.BigInteger(), sa.ForeignKey("scopes.id"), nullable=False
        ),
        sa.Column("id", sa.String(100), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("revision", sa.String(64), nullable=False),
        sa.Column(
            "approved_revision", sa.String(64), nullable=False, server_default=""
        ),
        sa.Column("approved_by", sa.String(255), nullable=False, server_default=""),
        sa.Column("approved_at", sa.String(40), nullable=False, server_default=""),
        sa.Column("updated_by", sa.String(255), nullable=False),
        sa.Column("updated_at", sa.String(40), nullable=False),
        sa.PrimaryKeyConstraint("scope_id", "id"),
    )
    op.create_table(
        "spec_revisions",
        sa.Column(
            "scope_id", sa.BigInteger(), sa.ForeignKey("scopes.id"), nullable=False
        ),
        sa.Column("spec_id", sa.String(100), nullable=False),
        sa.Column("revision", sa.String(64), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("compiled", sa.Text(), nullable=False),
        sa.Column("review", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("recorded_by", sa.String(255), nullable=False),
        sa.Column("recorded_at", sa.String(40), nullable=False),
        sa.PrimaryKeyConstraint("scope_id", "spec_id", "revision"),
    )
    op.create_index(
        "ix_spec_revisions_recorded",
        "spec_revisions",
        ["scope_id", "spec_id", "recorded_at"],
    )


def downgrade():
    op.drop_index("ix_spec_revisions_recorded", table_name="spec_revisions")
    op.drop_table("spec_revisions")
    op.drop_table("specs")
