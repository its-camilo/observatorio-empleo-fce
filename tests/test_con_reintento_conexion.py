"""Rollback y reintento ante desconexión Neon durante extracción."""
from __future__ import annotations

from datetime import date

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError, PendingRollbackError

from observatorio.db.crudas import con_reintento_conexion, recuperar_sesion_db
from observatorio.db.modelos import Ejecucion, OfertaCruda, Particion
from observatorio.orquestador import contar_crudas_ejecucion, extraer
from observatorio.scraper.base import OfertaCrudaDatos


def test_con_reintento_hace_rollback_antes_de_reintentar(sesion):
    intentos = {"n": 0}

    def operacion():
        intentos["n"] += 1
        if intentos["n"] == 1:
            sesion.execute(select(func.count()).select_from(Ejecucion))
            raise OperationalError("stmt", {}, Exception("SSL connection has been closed unexpectedly"))
        return "ok"

    assert con_reintento_conexion(sesion, operacion) == "ok"
    assert intentos["n"] == 2


def test_con_reintento_recupera_pending_rollback(sesion):
    intentos = {"n": 0}

    def operacion():
        intentos["n"] += 1
        if intentos["n"] == 1:
            try:
                sesion.execute(select(func.count()).select_from(Ejecucion))
            except OperationalError:
                pass
            raise PendingRollbackError(
                "Can't reconnect until invalid transaction is rolled back.",
                None,
                None,
            )
        return sesion.scalar(select(func.count()).select_from(Ejecucion))

    con_reintento_conexion(sesion, operacion)
    assert intentos["n"] == 2


class _ExtractorLento:
    nombre = "LinkedIn"

    def __init__(self, http):
        self.http = http

    def extraer(self, c, ya_existe):
        self.http._dormir(25.0)
        yield OfertaCrudaDatos(
            fuente="LinkedIn",
            id_fuente="slow-1",
            url="https://example.com/j",
            cargo="Analista",
            descripcion="",
            ubicacion="Bogotá, Colombia",
        )


def test_extraer_libera_bd_antes_espera_larga(monkeypatch, sesion):
    idx = "extr-wait-1"
    sesion.add(Ejecucion(id_ejecucion=idx, semestre="2026-II", corte="Final", estado="en_curso", fecha=date.today()))
    sesion.add(
        Particion(
            id_ejecucion=idx,
            fuente="linkedin",
            termino="economista",
            ubicacion="Colombia|Colombia|false",
            carrera="Economía",
            estado="pendiente",
        )
    )
    sesion.commit()
    liberados = {"n": 0}
    monkeypatch.setattr(
        "observatorio.orquestador.liberar_conexion_para_espera",
        lambda s: liberados.__setitem__("n", liberados["n"] + 1),
    )

    class _Http:
        _umbral_espera_larga_seg = 20.0
        on_espera_larga = None

        def _dormir(self, seg):
            if seg >= self._umbral_espera_larga_seg and self.on_espera_larga:
                self.on_espera_larga()

    def _factory(*a, **k):
        ext = _ExtractorLento(_Http())
        return ext

    monkeypatch.setattr("observatorio.orquestador.crear_extractor", _factory)

    r = extraer(sesion, idx, "linkedin", 0, 1, max_minutos=5)
    assert r["ofertas"] >= 1
    assert liberados["n"] >= 1
    n = sesion.scalar(select(func.count()).select_from(OfertaCruda).where(OfertaCruda.id_ejecucion == idx))
    assert n >= 1


def test_extraer_continua_si_fallo_bd_en_una_particion(monkeypatch, sesion):
    idx = "extr-bd-dead"
    sesion.add(Ejecucion(id_ejecucion=idx, semestre="2026-II", corte="Final", estado="en_curso", fecha=date.today()))
    for i in range(2):
        sesion.add(
            Particion(
                id_ejecucion=idx,
                fuente="indeed",
                termino=f"t{i}",
                ubicacion="Bogotá|Bogotá|false",
                carrera="Economía",
                estado="pendiente",
            )
        )
    sesion.commit()

    class _Ext:
        nombre = "Indeed"

        def extraer(self, c, ya_existe):
            return
            yield  # noqa: B901

    monkeypatch.setattr("observatorio.orquestador.crear_extractor", lambda *a, **k: _Ext())

    original = con_reintento_conexion

    def selective_retry(s, op, *, intentos=3):
        if op.__name__ == "_trabajo_particion" and op.__closure__:
            raise PendingRollbackError("sim", None, None)
        return original(s, op, intentos=intentos)

    monkeypatch.setattr("observatorio.orquestador.con_reintento_conexion", selective_retry)

    r = extraer(sesion, idx, "indeed", 0, 1, max_minutos=5)
    assert r["errores"] >= 2