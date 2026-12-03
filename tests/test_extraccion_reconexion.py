"""Reintento de extracción ante caída de conexión Neon (como consolidar)."""
from __future__ import annotations

from datetime import date

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from observatorio.db.modelos import Ejecucion, OfertaCruda, Particion
from observatorio.orquestador import extraer
from observatorio.scraper.base import OfertaCrudaDatos


class _ExtractorFalso:
    nombre = "Indeed"

    def extraer(self, c, ya_existe):
        yield OfertaCrudaDatos(
            fuente="Indeed",
            id_fuente="f1",
            url="https://example.com/1",
            cargo="Analista",
            descripcion="texto largo " * 10,
            ubicacion="Bogotá, Colombia",
            fecha_publicacion="2026-11-01",
        )


def test_extraer_reintenta_tras_ssl_en_commit(monkeypatch, sesion):
    idx = "extr-ssl-1"
    sesion.add(Ejecucion(id_ejecucion=idx, semestre="2026-II", corte="Mitad", estado="en_curso", fecha=date.today()))
    sesion.add(
        Particion(
            id_ejecucion=idx,
            fuente="indeed",
            termino="contador",
            ubicacion="Bogotá|Bogotá|false",
            carrera="Economía",
            estado="pendiente",
        )
    )
    sesion.commit()

    monkeypatch.setattr("observatorio.orquestador.crear_extractor", lambda *a, **k: _ExtractorFalso())

    import observatorio.orquestador as orq

    commits = {"n": 0}
    real = orq.commit_extraccion

    def commit_extraccion_con_fallo(s):
        commits["n"] += 1
        if commits["n"] == 1:
            try:
                s.commit()
            except Exception:
                pass
            raise OperationalError("stmt", {}, Exception("SSL connection has been closed unexpectedly"))
        return real(s)

    monkeypatch.setattr(orq, "commit_extraccion", commit_extraccion_con_fallo)

    r = extraer(sesion, idx, "indeed", 0, 1, max_minutos=5)
    assert r["ofertas"] >= 1
    assert r["hechas"] == 1
    n = sesion.scalar(select(func.count()).select_from(OfertaCruda).where(OfertaCruda.id_ejecucion == idx))
    assert n >= 1
    assert commits["n"] >= 2