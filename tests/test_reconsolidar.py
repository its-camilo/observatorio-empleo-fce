"""Reconsolidación de corte: conteos, confirmación y reproceso sin borrar crudas."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from observatorio import orquestador as orq
from observatorio.db.modelos import Oferta, OfertaCruda
from observatorio.reconsolidar import (
    _token_confirmacion,
    conteos_corte,
    ejecutar_reconsolidacion_corte,
    exportar_respaldo_corte,
    listar_ejecuciones_corte,
)
from tests.test_pipeline import BASE, crudas


def test_token_confirmacion():
    assert _token_confirmacion("2026-II", "final") == "2026-II|Final"


def test_reconsolidar_exige_confirmacion(sesion):
    orq.preparar(sesion, "2026-II", "final", "rc-x", fuentes=["linkedin"], limite_terminos=1, limite_ubicaciones=1, modo="prueba")
    sesion.commit()
    with pytest.raises(ValueError, match="Confirmación inválida"):
        ejecutar_reconsolidacion_corte(sesion, "2026-II", "final", "rc-x", confirmar="mal")


def test_dry_run_no_escribe(sesion):
    orq.preparar(sesion, "2026-II", "final", "rc-dry", fuentes=["linkedin"], limite_terminos=1, limite_ubicaciones=1, modo="prueba")
    sesion.commit()
    crudas(sesion, "rc-dry", BASE[:1])
    orq.consolidar(sesion, "rc-dry")
    n_antes = sesion.query(Oferta).filter_by(semestre="2026-II", corte="Final").count()
    _, info = ejecutar_reconsolidacion_corte(
        sesion,
        "2026-II",
        "final",
        "rc-dry",
        confirmar="2026-II|Final",
        solo_simular=True,
    )
    assert info["solo_simular"] is True
    assert info["antes"] == info["despues"]
    assert sesion.query(Oferta).filter_by(semestre="2026-II", corte="Final").count() == n_antes


def test_reconsolidar_dos_ejecuciones_mismo_corte(sesion, tmp_path: Path):
    orq.preparar(sesion, "2026-II", "final", "rc-e1", fuentes=["linkedin"], limite_terminos=1, limite_ubicaciones=1, modo="prueba")
    sesion.commit()
    crudas(sesion, "rc-e1", BASE[:1])
    orq.consolidar(sesion, "rc-e1")

    orq.preparar(sesion, "2026-II", "final", "rc-e2", fuentes=["linkedin"], limite_terminos=1, limite_ubicaciones=1, modo="prueba")
    sesion.commit()
    crudas(sesion, "rc-e2", [BASE[0]])
    orq.consolidar(sesion, "rc-e2")

    assert len(listar_ejecuciones_corte(sesion, "2026-II", "final")) == 2
    n_crudas = sesion.query(OfertaCruda).filter(OfertaCruda.id_ejecucion.in_(["rc-e1", "rc-e2"])).count()

    respaldo = tmp_path / "backup.json"
    _, info = ejecutar_reconsolidacion_corte(
        sesion,
        "2026-II",
        "final",
        "rc-e2",
        confirmar="2026-II|Final",
        respaldo_ruta=respaldo,
    )
    sesion.commit()

    assert respaldo.is_file()
    payload = json.loads(respaldo.read_text(encoding="utf-8"))
    assert payload["semestre"] == "2026-II" and payload["corte"] == "Final"
    assert n_crudas == sesion.query(OfertaCruda).filter(OfertaCruda.id_ejecucion.in_(["rc-e1", "rc-e2"])).count()
    assert info["antes"]["crudas"] == info["despues"]["crudas"] == n_crudas
    assert info["despues"]["crudas_procesadas"] == n_crudas
    ofertas_corte = sesion.query(Oferta).filter_by(semestre="2026-II", corte="Final").count()
    assert ofertas_corte >= 1
    for ej in listar_ejecuciones_corte(sesion, "2026-II", "final"):
        assert ej.total_corte == info["despues"]["ofertas_incluidas"]


def test_exportar_respaldo_corte(sesion, tmp_path: Path):
    orq.preparar(sesion, "2026-II", "mitad", "bk1", fuentes=["linkedin"], limite_terminos=1, limite_ubicaciones=1, modo="prueba")
    sesion.commit()
    crudas(sesion, "bk1", BASE[:1])
    orq.consolidar(sesion, "bk1")
    ruta = tmp_path / "r.json"
    exportar_respaldo_corte(sesion, "2026-II", "mitad", ruta)
    data = json.loads(ruta.read_text(encoding="utf-8"))
    assert data["conteos"]["ofertas_totales"] >= 1
    assert conteos_corte(sesion, "2026-II", "mitad").ofertas_totales == data["conteos"]["ofertas_totales"]