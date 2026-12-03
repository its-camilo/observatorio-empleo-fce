"""Regresión uq_oferta_habilidad: re-procesar oferta sin idiomas no debe duplicar."""
from __future__ import annotations

from datetime import date

from sqlalchemy import func, select

from observatorio.db.modelos import Ejecucion, Oferta, OfertaCruda, OfertaHabilidad
from observatorio.parametros import leer_config
from observatorio.pipeline.procesar import Procesador


def _cruda(idx: str, oid: str, desc: str) -> OfertaCruda:
    return OfertaCruda(
        id_ejecucion=idx,
        fuente="LinkedIn",
        id_fuente=oid,
        termino="economía",
        carrera_termino="Economía",
        datos={
            "cargo": "Analista",
            "descripcion": desc,
            "ubicacion": "Bogotá, Colombia",
            "empresa": "Acme",
        },
    )


def test_reprocesar_oferta_sin_idiomas_no_duplica_habilidad(sesion):
    idx = "hab-dup-1"
    oid = "IN-5f8917733600988a"
    sesion.add(Ejecucion(id_ejecucion=idx, semestre="2026-II", corte="Mitad", estado="en_curso", fecha=date.today()))
    sesion.add(
        Oferta(
            id_oferta=oid,
            fuente="LinkedIn",
            fecha_extraccion=date.today(),
            semestre="2026-II",
            corte="Mitad",
            cargo="Analista",
            ciudad="Bogotá",
            carrera="Economía",
            carrera_principal="Economía",
            descripcion="Buscamos comunicación efectiva y liderazgo",
            clave_dedup="acme|analista|bogota",
            id_fuente=oid,
        )
    )
    sesion.add(OfertaHabilidad(id_oferta=oid, habilidad="Comunicación", texto_encontrado="comunicación", carrera="Economía", semestre="2026-II", corte="Mitad"))
    sesion.add(_cruda(idx, oid, "Texto actualizado con comunicación efectiva, liderazgo y pensamiento analítico " * 3))
    sesion.commit()

    ejec = sesion.get(Ejecucion, idx)
    proc = Procesador(sesion, ejec, leer_config(sesion))
    proc.procesar_pendientes()

    n = sesion.scalar(
        select(func.count())
        .select_from(OfertaHabilidad)
        .where(OfertaHabilidad.id_oferta == oid, OfertaHabilidad.habilidad == "Comunicación")
    )
    assert n == 1