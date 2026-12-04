"""Consultas pendientes por cupo de fuente deben quedar omitidas, no pendientes."""
from __future__ import annotations

from datetime import date

import observatorio.orquestador as orq
from observatorio.db.modelos import Ejecucion, Oferta, Particion
from observatorio.scraper.base import OfertaCrudaDatos


class _UnaOferta:
    def __init__(self, nombre):
        self.nombre = nombre

    def extraer(self, c, ya_existe):
        yield OfertaCrudaDatos(
            fuente=self.nombre,
            id_fuente="u1",
            url="https://example.com/u1",
            cargo="Analista",
            descripcion="texto",
            ubicacion="Bogotá, Colombia",
        )


def test_cupo_fuente_marca_restantes_como_omitidas(monkeypatch, sesion):
    idx = "cupo-omit-1"
    ejec = Ejecucion(
        id_ejecucion=idx,
        semestre="2026-II",
        corte="Final",
        estado="en_curso",
        fecha=date.today(),
        parametros={"presupuesto_fuentes": {"computrabajo": 1}, "presupuesto_fuentes_carrera": {}},
    )
    sesion.add(ejec)
    for i in range(3):
        sesion.add(
            Particion(
                id_ejecucion=idx,
                fuente="computrabajo",
                termino=f"t{i}",
                ubicacion="Bogotá|Bogotá|false",
                carrera="Economía",
                estado="pendiente",
            )
        )
    sesion.commit()
    monkeypatch.setattr(orq, "crear_extractor", lambda f, cfg: _UnaOferta("Computrabajo"))

    r = orq.extraer(sesion, idx, "computrabajo", 0, 1, max_minutos=30)
    assert r.get("cupo_fuente_alcanzado")
    estados = {p.termino: p.estado for p in sesion.scalars(
        __import__("sqlalchemy").select(Particion).where(Particion.id_ejecucion == idx)
    )}
    assert estados["t0"] == "hecha"
    assert estados["t1"] == "omitida"
    assert estados["t2"] == "omitida"


def test_finalizar_no_cuenta_omitidas_cupo_como_pendientes(monkeypatch, sesion):
    from observatorio import orquestador as orq_mod
    from observatorio.db.modelos import Ejecucion

    ejec = Ejecucion(id_ejecucion="cupo-fin", semestre="2026-II", corte="Final", estado="en_curso", modo="completa", meta_ofertas=14000)
    sesion.add(ejec)
    for i in range(5):
        sesion.add(
            Particion(
                id_ejecucion="cupo-fin",
                fuente="indeed",
                termino=f"o{i}",
                ubicacion="Bogotá|Bogotá|false",
                carrera="Economía",
                estado="omitida" if i else "hecha",
                ofertas=10 if i == 0 else 0,
            )
        )
    sesion.add(
        Oferta(
            id_oferta="IN-1",
            fuente="Indeed",
            url="u",
            fecha_publicacion=date.today(),
            fecha_extraccion=date.today(),
            semestre="2026-II",
            corte="Final",
            cargo="x",
            ciudad="Bogotá",
            modalidad="Presencial",
            tipo_oferta="Tiempo completo",
            nivel_experiencia="Junior",
            carrera="Economía",
            termino_busqueda="x",
            descripcion="d",
            carrera_principal="Economía",
            id_ejecucion="cupo-fin",
            id_fuente="1",
            clave_dedup="k",
            clasificado_por="reglas",
        )
    )
    sesion.commit()
    orq_mod.finalizar(sesion, ejec)
    assert not any("sin hacer" in (x or "").lower() for x in (ejec.errores_detalle or []))
    assert any("omitieron" in (x or "").lower() for x in (ejec.errores_detalle or []))