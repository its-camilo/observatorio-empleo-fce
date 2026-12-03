"""Consolidación tolera ofertas LinkedIn sin descripción (solo listado)."""
from __future__ import annotations

from observatorio.pipeline.valor_formativo import tiene_descripcion_util


def test_descripcion_vacia_no_cuenta_como_util():
    assert not tiene_descripcion_util("")
    assert not tiene_descripcion_util("   ")