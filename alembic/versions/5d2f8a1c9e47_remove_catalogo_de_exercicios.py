"""remove o catálogo de exercícios (apelidos e grupo muscular)

Nada no código lia ou gravava a tabela exercise_aliases nem a coluna exercises.muscle_group.
A tabela exercises continua: é ela que liga os itens dos planos às séries registradas.

Revision ID: 5d2f8a1c9e47
Revises: e9a3c6d04b51
Create Date: 2026-12-31 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '5d2f8a1c9e47'
down_revision: Union[str, Sequence[str], None] = 'e9a3c6d04b51'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_table('exercise_aliases')
    with op.batch_alter_table('exercises', schema=None) as batch_op:
        batch_op.drop_column('muscle_group')


def downgrade() -> None:
    """Downgrade schema. Recria a estrutura vazia: os dados apagados não voltam."""
    with op.batch_alter_table('exercises', schema=None) as batch_op:
        batch_op.add_column(sa.Column('muscle_group', sa.String(), nullable=True))
    op.create_table('exercise_aliases',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('exercise_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('alias', sa.String(), nullable=False),
    sa.ForeignKeyConstraint(['exercise_id'], ['exercises.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('ALTER TABLE exercise_aliases ENABLE ROW LEVEL SECURITY')
