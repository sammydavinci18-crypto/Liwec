"""teacher timetable colour

Revision ID: a1c4e9f07b32
Revises: c8f2a1d7e405
"""
from alembic import op
import sqlalchemy as sa

revision = 'a1c4e9f07b32'
down_revision = 'c8f2a1d7e405'
branch_labels = None
depends_on = None


def upgrade():
    # The app's startup repair may already have added it.
    columns = [c['name'] for c in sa.inspect(op.get_bind()).get_columns('teacher_profiles')]
    if 'colour' not in columns:
        op.add_column('teacher_profiles', sa.Column('colour', sa.String(length=7), nullable=True))


def downgrade():
    op.drop_column('teacher_profiles', 'colour')
