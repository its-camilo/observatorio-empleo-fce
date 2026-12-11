"""Fusionar ejecución extemporánea Economía al corte Final 2026-II (datos).

Revision ID: 0010_fusionar_extemporanea
Revises: 0009_agregados_analisis
Create Date: 2026-12-11

Idempotente: seguro ejecutar más de una vez.
"""
from __future__ import annotations

from alembic import op

revision = "0010_fusionar_extemporanea"
down_revision = "0009_agregados"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    from observatorio.db.sesion import fabrica_sesiones
    from observatorio.fusionar_extemporanea import fusionar_extemporanea_en_corte

    Session = fabrica_sesiones()
    with Session() as s:
        fusionar_extemporanea_en_corte(s)
        s.commit()


def downgrade() -> None:
    pass