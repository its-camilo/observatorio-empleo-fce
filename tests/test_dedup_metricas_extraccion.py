"""Métricas: duplicados vs omitidas en extracción; consolidar acumula rondas."""
from __future__ import annotations

from datetime import date

import observatorio.orquestador as orq
from observatorio.db.modelos import Ejecucion, OfertaCruda, Particion
from observatorio.scraper.base import OfertaCrudaDatos


class _DosIds:
    def __init__(self, nombre: str):
        self.nombre = nombre
        self.llamadas = 0

    def extraer(self, c, ya_existe):
        self.llamadas += 1
        for idf in ("dup-1", "dup-1", "otro-2"):
            if ya_existe(idf):
                stats = c.opciones.setdefault("stats", {"omitidas": 0, "sin_detalle": 0})
                stats["omitidas"] += 1
                continue
            yield OfertaCrudaDatos(
                fuente=self.nombre,
                id_fuente=idf,
                url=f"https://example.com/{idf}",
                cargo="Analista",
                descripcion="texto",
                ubicacion="Bogotá, Colombia",
            )


def test_finalizar_separa_duplicados_de_omitidas_extraccion(sesion):
    ejec = Ejecucion(
        id_ejecucion="met-omit",
        semestre="2026-II",
        corte="Final",
        estado="en_curso",
        modo="completa",
        meta_ofertas=14000,
        duplicados_proceso=5,
    )
    sesion.add(ejec)
    sesion.add(
        Particion(
            id_ejecucion="met-omit",
            fuente="indeed",
            termino="x",
            ubicacion="Bogotá|Bogotá|false",
            carrera="Economía",
            estado="hecha",
            ofertas=3,
            omitidas=7,
        )
    )
    sesion.commit()
    orq.finalizar(sesion, ejec, proc=_ProcStub(duplicados=4, no_relevantes=2))
    assert ejec.duplicados_eliminados == 9
    assert ejec.duplicados_proceso == 9
    assert (ejec.parametros or {}).get("omitidas_extraccion") == 7


class _ProcStub:
    def __init__(self, duplicados=0, no_relevantes=0):
        from observatorio.pipeline.procesar import ResultadoProceso

        self.total = ResultadoProceso(duplicados=duplicados, no_relevantes=no_relevantes)


def test_extraccion_no_usa_historial_global_para_conocidos(monkeypatch, sesion):
    from observatorio.db.modelos import Oferta

    idx = "met-global"
    sesion.add(
        Ejecucion(
            id_ejecucion=idx,
            semestre="2026-II",
            corte="Final",
            estado="en_curso",
            fecha=date.today(),
            parametros={"presupuesto_fuentes": {"indeed": 50}},
        )
    )
    sesion.add(
        Particion(
            id_ejecucion=idx,
            fuente="indeed",
            termino="t0",
            ubicacion="Bogotá|Bogotá|false",
            carrera="Economía",
            estado="pendiente",
        )
    )
    sesion.add(
        Ejecucion(
            id_ejecucion="vieja",
            semestre="2026-I",
            corte="Inicio",
            estado="completada",
            fecha=date.today(),
        )
    )
    sesion.add(
        Oferta(
            id_oferta="IN-hist",
            fuente="Indeed",
            url="u",
            fecha_publicacion=date.today(),
            fecha_extraccion=date.today(),
            semestre="2026-I",
            corte="Inicio",
            cargo="x",
            ciudad="Bogotá",
            modalidad="Presencial",
            tipo_oferta="Tiempo completo",
            nivel_experiencia="Junior",
            carrera="Economía",
            termino_busqueda="x",
            descripcion="d",
            carrera_principal="Economía",
            id_ejecucion="vieja",
            id_fuente="hist-1",
            clave_dedup="k",
            clasificado_por="reglas",
        )
    )
    sesion.commit()

    ext = _DosIds("Indeed")

    def _crear(_f, _cfg):
        return ext

    monkeypatch.setattr(orq, "crear_extractor", _crear)
    orq.extraer(sesion, idx, "indeed", 0, 1, max_minutos=30)
    assert ext.llamadas == 1
    crudas = list(
        sesion.scalars(
            __import__("sqlalchemy").select(OfertaCruda).where(OfertaCruda.id_ejecucion == idx)
        )
    )
    assert {c.id_fuente for c in crudas} == {"dup-1", "otro-2"}


def test_consolidar_acumula_metricas_entre_rondas(sesion, monkeypatch):
    """Simula dos rondas de procesamiento en una sola consolidación."""
    from observatorio.pipeline.procesar import Procesador, ResultadoProceso

    orq.preparar(sesion, "2026-II", "inicio", "met-acum", fuentes=["linkedin"], limite_terminos=1, limite_ubicaciones=1, modo="prueba")
    sesion.commit()
    sesion.add(
        OfertaCruda(
            id_ejecucion="met-acum",
            fuente="LinkedIn",
            id_fuente="1",
            termino="x",
            datos=dict(
                fuente="LinkedIn",
                id_fuente="1",
                url="u",
                cargo="Auxiliar Contable",
                empresa="E",
                ubicacion="Bogotá, Colombia",
                fecha_publicacion=date.today().isoformat(),
                descripcion="Excel",
            ),
        )
    )
    sesion.commit()

    llamadas = {"n": 0}

    def fake_procesar_pendientes(self):
        llamadas["n"] += 1
        if llamadas["n"] == 1:
            self.total.sumar(ResultadoProceso(no_relevantes=10, duplicados=2))
        else:
            self.total.sumar(ResultadoProceso(no_relevantes=5, duplicados=1))
        return self.total

    monkeypatch.setattr(Procesador, "procesar_pendientes", fake_procesar_pendientes)
    monkeypatch.setattr(orq, "_ronda_extra_cupos_guardadas", lambda *a, **k: llamadas["n"] < 2)
    monkeypatch.setattr(Procesador, "guardar_no_catalogados", lambda self: 0)
    import observatorio.agregados as ag
    import observatorio.proporciones_finales as prop
    from observatorio import cache_respuesta as cr

    monkeypatch.setattr(prop, "aplicar_tras_consolidar", lambda *a, **k: None)
    monkeypatch.setattr(ag, "refrescar_agregados_corte", lambda *a, **k: None)
    monkeypatch.setattr(cr, "invalidar_caches_analitica", lambda: None)
    monkeypatch.setattr(orq, "extraer_cursos_corrida", lambda *a, **k: {})

    ej = orq.consolidar(sesion, "met-acum", permitir_mini=False)
    assert ej.no_relevantes == 15
    assert ej.duplicados_proceso == 3
    assert ej.duplicados_eliminados == 3


def test_run_consolidar_emite_warning_si_incompleta(monkeypatch, sesion, capsys):
    ejec = Ejecucion(
        id_ejecucion="warn-inc",
        semestre="2026-II",
        corte="Final",
        estado="incompleta",
        fase="terminada",
        errores_detalle=["Quedaron 2 consultas sin hacer"],
    )
    sesion.add(ejec)
    sesion.commit()

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(
        orq,
        "consolidar",
        lambda s, rid, permitir_mini=True: s.get(Ejecucion, rid),
    )

    from observatorio.run import main

    code = main(["consolidar", "--run-id", "warn-inc", "--sin-mini"])
    assert code == 0
    out = capsys.readouterr().out
    assert "::warning" in out and "incompleta" in out