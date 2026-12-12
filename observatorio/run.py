"""Línea de comandos del Observatorio.

Uso local (corrida completa en un computador, p. ej. si la IP del servidor está bloqueada):
    python -m observatorio.run --semestre 2026-II --corte inicio

Prueba pequeña (1 término por carrera, 1 ciudad, ~20 ofertas por consulta, sin mini corrida):
    python -m observatorio.run --semestre 2026-II --corte inicio --prueba

Pasos sueltos (los usa GitHub Actions):
    python -m observatorio.run preparar   --semestre 2026-II --corte inicio --run-id ID
    python -m observatorio.run extraer    --run-id ID --fuente linkedin --fragmento 0 --fragmentos 4
    python -m observatorio.run cursos     --run-id ID
    python -m observatorio.run consolidar --run-id ID
    python -m observatorio.run reconsolidar --semestre 2026-II --corte final --run-id ID --confirmar '2026-II|Final' [--respaldo respaldo.json]
    python -m observatorio.run reporte    --run-id ID
    python -m observatorio.run exportar   --semestre 2026-II --corte inicio --salida observatorio.xlsx
    python -m observatorio.run migrar     (crea/actualiza tablas con Alembic) | semilla
    python -m observatorio.run purga-operativa | purga-reglas [--purgar --aplicar]  (borrado solo con ambos flags)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys

ACCIONES = (
    "completa", "preparar", "extraer", "extraer-fuente", "extraer-secuencial", "cursos", "consolidar", "reporte",
    "exportar", "migrar", "semilla", "purga-operativa", "purga-reglas", "cerrar-corrida", "cerrar-colgadas",
    "ajustar-proporciones", "backfill-habilidades", "backfill-sector", "refrescar-agregados",
    "reconsolidar",
    "fusionar-extemporanea-final",
)

# Comandos de mantenimiento / export que no requieren id de ejecución de corrida.
ACCIONES_SIN_RUN_ID = frozenset({
    "exportar",
    "purga-operativa",
    "purga-reglas",
    "cerrar-colgadas",
    "backfill-habilidades",
    "backfill-sector",
    "refrescar-agregados",
    "reconsolidar",
    "fusionar-extemporanea-final",
})


def configurar_logs() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S", stream=sys.stdout)
    for ruidoso in ("urllib3", "httpx", "JobSpy", "jobspy"):
        logging.getLogger(ruidoso).setLevel(logging.WARNING)


def migrar() -> None:
    """Aplica las migraciones de Alembic (o crea las tablas en SQLite)."""
    from observatorio.config import ajustes

    url = ajustes().database_url
    raiz = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ini = os.path.join(raiz, "alembic.ini")
    if os.path.exists(ini):
        from alembic import command
        from alembic.config import Config

        cfg = Config(ini)
        cfg.set_main_option("script_location", os.path.join(raiz, "alembic"))
        cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        command.upgrade(cfg, "head")
    else:  # instalación sin carpeta alembic
        from observatorio.db.sesion import crear_tablas

        crear_tablas(url)


def imprimir_reporte(e) -> None:
    """Reporte de ejecución en lenguaje sencillo (RF-15)."""
    print("\n================ REPORTE DE EJECUCIÓN ================")
    print(f"Ejecución: {e.id_ejecucion}  ({e.semestre} · corte {e.corte})  estado: {e.estado}")
    print(f"Fuentes: {e.fuentes}")
    print(f"Ofertas encontradas: {e.ofertas_encontradas}  ·  guardadas (relevantes y nuevas): {e.ofertas_guardadas}")
    omit_ext = (e.parametros or {}).get("omitidas_extraccion") or 0
    print(
        f"Duplicados eliminados: {e.duplicados_eliminados}  ·  reencontradas al extraer (id ya visto): {omit_ext}"
        f"  ·  no relevantes descartadas: {e.no_relevantes}"
    )
    print(f"Total del corte: {e.total_corte} (meta {e.meta_ofertas})  ·  mini corrida: {'sí' if e.mini_corrida else 'no'}")
    print("Por fuente:", json.dumps(e.conteo_por_fuente or {}, ensure_ascii=False))
    print("Por carrera:", json.dumps(e.conteo_por_carrera or {}, ensure_ascii=False))
    logro = (e.parametros or {}).get("logro_extraccion")
    presu_f = (e.parametros or {}).get("presupuesto_fuentes") or {}
    presu_c = (e.parametros or {}).get("presupuesto_carreras") or {}
    if logro or presu_f or presu_c:
        print("Extracción (crudas) — objetivo vs logrado:")
        obj = logro.get("objetivo") if logro else (e.parametros or {}).get("objetivo_ofertas_corrida")
        if obj:
            print(f"  Objetivo global: {obj}")
        por_f = (logro or {}).get("por_fuente") or {}
        for f, meta in sorted(presu_f.items()):
            nom = {"linkedin": "LinkedIn", "indeed": "Indeed", "computrabajo": "Computrabajo"}.get(f, f)
            hecho = por_f.get(nom, por_f.get(f, 0))
            print(f"  · {nom}: meta {meta}, logrado {hecho}")
        por_c = (logro or {}).get("por_carrera") or {}
        for c, meta in sorted(presu_c.items()):
            print(f"  · {c}: meta {meta}, logrado {por_c.get(c, 0)}")
    if e.uso_llm:
        print("Resumen clasificación:", json.dumps(e.uso_llm, ensure_ascii=False))
    recorte = (e.parametros or {}).get("recorte_final")
    if recorte:
        print("Recorte final a meta:", json.dumps(recorte, ensure_ascii=False))
    if (e.parametros or {}).get("objetivo_crudas_holgura"):
        print(f"Objetivo crudas (holgura): {(e.parametros or {}).get('objetivo_crudas_holgura')}")
    m, sg = divmod(e.duracion_segundos or 0, 60)
    print(f"Duración: {m // 60} h {m % 60} min {sg} s")
    if e.errores_detalle:
        print("Avisos y errores:")
        for x in e.errores_detalle:
            print("  -", x)
    print("======================================================\n")


def main(argv: list[str] | None = None) -> int:
    configurar_logs()
    p = argparse.ArgumentParser(prog="python -m observatorio.run", description="Observatorio de Empleo FCE")
    p.add_argument("accion", nargs="?", default="completa", choices=ACCIONES)
    p.add_argument("--semestre")
    p.add_argument(
        "--corte",
        choices=["inicio", "mitad", "final", "extemporanea", "Inicio", "Mitad", "Final", "Extemporánea"],
    )
    p.add_argument("--carreras", help="Override: carreras separadas por coma (p. ej. Economía)")
    p.add_argument("--ventana-dias", type=int, dest="ventana_dias", help="Override: ventana de publicación en días")
    p.add_argument("--meta-guardadas", type=int, dest="meta_guardadas", help="Meta de ofertas nuevas incluidas (guardadas)")
    p.add_argument(
        "--meta-por-carrera",
        dest="meta_por_carrera",
        help="Meta por carrera: 'Contaduría Pública:1000,Economía:1000'",
    )
    p.add_argument(
        "--extemporanea",
        action="store_true",
        help="Naturaleza extemporánea: la corrida suma al corte indicado (p. ej. final) sin crear corte aparte",
    )
    p.add_argument("--run-id", dest="run_id")
    p.add_argument("--fuente", help="linkedin | indeed | computrabajo")
    p.add_argument("--fuentes", help="Lista separada por comas para limitar las fuentes")
    p.add_argument("--fragmento", type=int, default=0)
    p.add_argument("--fragmentos", type=int, default=1)
    p.add_argument("--max-minutos", type=float)
    p.add_argument("--modo", choices=["completa", "prueba"], default="completa")
    p.add_argument("--prueba", action="store_true", help="Corrida pequeña de prueba")
    p.add_argument("--terminos", type=int, help="Máximo de términos (prueba)")
    p.add_argument("--ubicaciones", type=int, help="Máximo de ciudades (prueba)")
    p.add_argument("--max", type=int, dest="max_por_particion", help="Máximo de ofertas por término y ciudad")
    p.add_argument("--sin-mini", action="store_true", help="No lanzar mini corrida al consolidar")
    p.add_argument("--solo-consolidar", action="store_true", help="Solo re-procesar crudas existentes (sin nueva extracción)")
    p.add_argument("--reconsolidar", action="store_true", help="Preparar ancla para reconsolidación de corte (workflow fase=reconsolidar)")
    p.add_argument("--confirmar", help="Token semestre|corte obligatorio para reconsolidar (p. ej. 2026-II|Final)")
    p.add_argument("--respaldo", help="Ruta JSON para respaldo de ofertas del corte antes de reescribir")
    p.add_argument(
        "--reanudar",
        action="store_true",
        help="reconsolidar: continúa un corte a medias sin borrar ofertas ni resetear crudas ya procesadas",
    )
    p.add_argument(
        "--antes-respaldo",
        help="reconsolidar: JSON de respaldo previo para conteos ANTES en el informe (p. ej. artefacto GHA)",
    )
    p.add_argument("--dry-run", action="store_true", help="reconsolidar: solo imprime conteos, sin escribir")
    p.add_argument("--sin-cursos", action="store_true")
    p.add_argument("--ejecutado-por")
    p.add_argument("--salida", default="observatorio.xlsx")
    p.add_argument("--github-output", help="Archivo donde escribir la matriz (GitHub Actions)")
    p.add_argument(
        "--aplicar",
        action="store_true",
        help="Backfills: escribe en BD. Purga: parte del par borrado (requiere también --purgar).",
    )
    p.add_argument("--purgar", action="store_true", help="Purga: permite borrar ofertas solo junto con --aplicar")
    p.add_argument("--motivo", help="Motivo del cierre (cerrar-corrida)")
    p.add_argument("--conclusion", help="Conclusión de GitHub (failure, cancelled, timed_out)")
    p.add_argument("--ids", help="Ids de ejecución separados por comas (cerrar-colgadas)")
    p.add_argument("--forzar", action="store_true", help="Con cerrar-colgadas: cierra los --ids sin esperar umbral de horas")
    p.add_argument("--limite", type=int, help="Máximo de ofertas (backfill-habilidades)")
    a = p.parse_args(argv)

    if a.accion == "migrar":
        migrar()
        print("Base de datos actualizada.")
        return 0

    from observatorio import orquestador as orq
    from observatorio.config import ajustes
    from observatorio.db.modelos import Ejecucion
    from observatorio.db.sesion import crear_tablas, fabrica_sesiones

    if ajustes().database_url.startswith("sqlite"):
        crear_tablas()  # modo local sin Postgres
        logging.info("Usando base local SQLite (%s). Configure DATABASE_URL para Postgres.", ajustes().database_url)

    if a.prueba:
        a.modo = "prueba"
        a.terminos = a.terminos or 3
        a.ubicaciones = a.ubicaciones or 1
        a.max_por_particion = a.max_por_particion or 20
    fuentes = [x.strip() for x in a.fuentes.split(",")] if a.fuentes else None
    from observatorio.overrides_corrida import parse_carreras_csv

    carreras_override = parse_carreras_csv(a.carreras) if getattr(a, "carreras", None) else None
    from observatorio.overrides_corrida import parse_meta_por_carrera_csv

    meta_por_carrera_override = (
        parse_meta_por_carrera_csv(a.meta_por_carrera) if getattr(a, "meta_por_carrera", None) else None
    )

    with fabrica_sesiones()() as s:
        if a.accion == "semilla":
            from observatorio.db.semilla import sembrar_todo

            print(sembrar_todo(s))
            s.commit()
            return 0
        if a.accion in ("completa", "preparar") and not (a.semestre and a.corte):
            p.error("Indique --semestre (p. ej. 2026-II) y --corte (inicio, mitad o final)")
        if a.accion == "completa":
            e = orq.correr_completa(
                s,
                a.semestre,
                a.corte,
                a.run_id,
                a.ejecutado_por,
                a.modo,
                fuentes,
                a.terminos,
                a.ubicaciones,
                a.max_por_particion,
                cursos=not a.sin_cursos,
                ejecutor="local",
                carreras_override=carreras_override,
                ventana_dias_override=a.ventana_dias,
                meta_guardadas_override=a.meta_guardadas,
                meta_por_carrera_override=meta_por_carrera_override,
                extemporanea=a.extemporanea,
            )
            imprimir_reporte(e)
            if os.getenv("GITHUB_ACTIONS") and e.estado != "completada":
                # Que GitHub Actions muestre lo mismo que el front (aviso amarillo en el resumen del run)
                for err in (e.errores_detalle or [])[:10]:
                    print(f"::warning title=Corrida {e.estado}::{str(err).replace(chr(10), ' ')}")
                if not e.errores_detalle:
                    print(f"::warning title=Corrida {e.estado}::La corrida terminó en estado {e.estado}.")
            return 0 if e.estado in ("completada", "incompleta") else 1
        if a.accion == "preparar":
            e = orq.preparar(
                s,
                a.semestre,
                a.corte,
                a.run_id,
                a.ejecutado_por,
                a.modo,
                fuentes,
                a.terminos,
                a.ubicaciones,
                a.max_por_particion,
                ejecutor="github" if os.getenv("GITHUB_ACTIONS") else "local",
                solo_consolidar=a.solo_consolidar,
                reconsolidar=a.reconsolidar,
                carreras_override=carreras_override,
                ventana_dias_override=a.ventana_dias,
                meta_guardadas_override=a.meta_guardadas,
                meta_por_carrera_override=meta_por_carrera_override,
                extemporanea=a.extemporanea,
            )
            s.commit()
            max_m = float(os.getenv("OBSERVATORIO_MAX_MINUTOS_EXTRACCION", "320") or 320)
            filtro = [x.strip() for x in a.fuentes.split(",")] if a.fuentes else None
            m_fuentes = [] if (a.solo_consolidar or a.reconsolidar) else orq.matriz_extraccion_fuentes(s, e.id_ejecucion, max_m, filtro)
            m = orq.matriz(s, e.id_ejecucion)
            print(json.dumps({"id_ejecucion": e.id_ejecucion, "matriz_fuentes": m_fuentes, "matriz": m}, ensure_ascii=False))
            if a.github_output:
                with open(a.github_output, "a", encoding="utf-8") as f:
                    f.write(f"run_id={e.id_ejecucion}\n")
                    f.write(f"matriz_fuentes={json.dumps({'include': m_fuentes})}\n")
                    f.write(f"matriz={json.dumps({'include': m})}\n")
            return 0
        if not a.run_id and a.accion not in ACCIONES_SIN_RUN_ID:
            p.error("Indique --run-id")
        if a.accion == "extraer-secuencial":
            filtro = [x.strip() for x in a.fuentes.split(",")] if a.fuentes else None
            resumenes = orq.extraer_secuencial(s, a.run_id, a.max_minutos, filtro)
            print(json.dumps(resumenes, ensure_ascii=False))
            return 0
        if a.accion == "extraer-fuente":
            if not a.fuente:
                p.error("Indique --fuente")
            resumenes = orq.extraer_fuente(s, a.run_id, a.fuente, max_minutos=a.max_minutos)
            print(json.dumps(resumenes, ensure_ascii=False))
            return 0
        if a.accion == "extraer":
            if not a.fuente:
                p.error("Indique --fuente")
            r = orq.extraer(s, a.run_id, a.fuente, a.fragmento, a.fragmentos, a.max_minutos)
            print(json.dumps(r, ensure_ascii=False))
            return 0
        if a.accion == "cursos":
            e = s.get(Ejecucion, a.run_id)
            lim = (e.parametros or {}).get("max_por_particion") if e else None
            print(json.dumps(orq.extraer_cursos_corrida(s, a.run_id, max_por_termino=lim), ensure_ascii=False))
            return 0
        if a.accion == "consolidar":
            try:
                e = orq.consolidar(
                    s,
                    a.run_id,
                    permitir_mini=not a.sin_mini,
                )
            except Exception:
                logging.exception("Consolidación falló para %s", a.run_id)
                return 1
            imprimir_reporte(e)
            if os.getenv("GITHUB_ACTIONS") and e.estado != "completada":
                for err in (e.errores_detalle or [])[:10]:
                    print(f"::warning title=Corrida {e.estado}::{str(err).replace(chr(10), ' ')}")
                if not e.errores_detalle:
                    print(f"::warning title=Corrida {e.estado}::La corrida terminó en estado {e.estado}.")
            if e.fase == "terminada":
                return 0
            return 0 if e.estado in ("completada", "incompleta") else 1
        if a.accion == "reconsolidar":
            if not (a.semestre and a.corte and a.run_id):
                p.error("reconsolidar requiere --semestre, --corte y --run-id (ejecución ancla del corte)")
            from pathlib import Path

            from observatorio.reconsolidar import ejecutar_reconsolidacion_corte

            try:
                e, informe = ejecutar_reconsolidacion_corte(
                    s,
                    a.semestre,
                    a.corte,
                    a.run_id,
                    confirmar=a.confirmar,
                    respaldo_ruta=Path(a.respaldo) if a.respaldo else None,
                    solo_simular=a.dry_run,
                    reanudar=a.reanudar,
                    antes_respaldo_ruta=Path(a.antes_respaldo) if a.antes_respaldo else None,
                )
                s.commit()
            except Exception:
                logging.exception("Reconsolidación falló para %s · %s", a.semestre, a.corte)
                return 1
            print(json.dumps(informe, ensure_ascii=False, indent=2))
            imprimir_reporte(e)
            return 0 if e.estado in ("completada", "incompleta") else 1
        if a.accion == "cerrar-corrida":
            motivo = a.motivo or os.getenv("CORRIDA_CIERRE_MOTIVO") or "Workflow de GitHub Actions terminó con errores."
            e = orq.cerrar_corrida_workflow(s, a.run_id, motivo, conclusion_github=a.conclusion or os.getenv("CORRIDA_CIERRE_CONCLUSION"))
            print(json.dumps({"id_ejecucion": e.id_ejecucion, "estado": e.estado, "fase": e.fase}, ensure_ascii=False))
            return 0
        if a.accion == "cerrar-colgadas":
            from observatorio.corridas import cerrar_corridas_colgadas

            ids = [x.strip() for x in a.ids.split(",")] if a.ids else None
            res = cerrar_corridas_colgadas(s, ids=ids, consultar_github=True, forzar_ids=a.forzar)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        if a.accion == "ajustar-proporciones":
            if not a.run_id:
                p.error("Indique --run-id")
            e = orq.ajustar_proporciones_corrida(s, a.run_id)
            imprimir_reporte(e)
            print(json.dumps((e.parametros or {}).get("ajuste_proporcion") or {}, ensure_ascii=False, indent=2))
            return 0
        if a.accion == "reporte":
            e = s.get(Ejecucion, a.run_id)
            if e is None:
                p.error("No existe esa ejecución")
            imprimir_reporte(e)
            return 0
        if a.accion == "exportar":
            from observatorio.exportar import a_excel
            from observatorio.normas_corrida import normalizar_corte, normalizar_semestre

            sem = normalizar_semestre(a.semestre) if a.semestre else None
            cor = normalizar_corte(a.corte) if a.corte else None
            with open(a.salida, "wb") as f:
                f.write(a_excel(s, sem, cor))
            print(f"Archivo guardado: {a.salida}")
            return 0
        if a.accion == "backfill-habilidades":
            from observatorio.pipeline.backfill_habilidades import backfill_habilidades_idiomas
            from observatorio.normas_corrida import normalizar_corte, normalizar_semestre

            sem = normalizar_semestre(a.semestre) if a.semestre else None
            cor = normalizar_corte(a.corte) if a.corte else None
            print(json.dumps(backfill_habilidades_idiomas(s, sem, cor, a.limite), ensure_ascii=False))
            s.commit()
            return 0
        if a.accion == "backfill-sector":
            from observatorio.pipeline.sector import backfill_sectores
            from observatorio.normas_corrida import normalizar_corte, normalizar_semestre

            sem = normalizar_semestre(a.semestre) if a.semestre else None
            cor = normalizar_corte(a.corte) if a.corte else None
            print(json.dumps(backfill_sectores(s, sem, cor, a.limite, aplicar=a.aplicar), ensure_ascii=False))
            if a.aplicar:
                from observatorio.agregados import refrescar_agregados_corte

                if sem and cor:
                    refrescar_agregados_corte(s, sem, cor)
                s.commit()
            return 0
        if a.accion == "fusionar-extemporanea-final":
            from observatorio.fusionar_extemporanea import fusionar_extemporanea_en_corte

            informe = fusionar_extemporanea_en_corte(
                s,
                id_ejecucion=a.run_id or "2026-II-extemporánea-23423e",
                semestre=a.semestre or "2026-II",
                corte_destino=a.corte or "final",
                id_ejecucion_ancla="2026-II-final-98e7af",
                dry_run=a.dry_run,
            )
            if not a.dry_run:
                s.commit()
            print(json.dumps(informe, ensure_ascii=False, indent=2))
            return 0
        if a.accion == "refrescar-agregados":
            from observatorio.agregados import backfill_agregados_existentes, refrescar_agregados_corte
            from observatorio.normas_corrida import normalizar_corte, normalizar_semestre

            if a.semestre and a.corte:
                sem = normalizar_semestre(a.semestre)
                cor = normalizar_corte(a.corte)
                out = [refrescar_agregados_corte(s, sem, cor)]
            else:
                out = backfill_agregados_existentes(s)
            s.commit()
            print(json.dumps(out, ensure_ascii=False))
            return 0
        if a.accion in ("purga-operativa", "purga-reglas"):
            from sqlalchemy import func, select

            from observatorio.db.modelos import TerminoBusqueda
            from observatorio.mantenimiento import (
                TERMINOS_BUSQUEDA_RETIRADOS,
                desactivar_terminos_retirados,
                purgar_por_reglas,
            )

            n_terms_activos = s.scalar(
                select(func.count())
                .select_from(TerminoBusqueda)
                .where(TerminoBusqueda.termino.in_(TERMINOS_BUSQUEDA_RETIRADOS), TerminoBusqueda.activo.is_(True))
            ) or 0
            res = purgar_por_reglas(s, aplicar=a.aplicar, purgar=a.purgar)
            ejecutar = a.aplicar and a.purgar
            n_desactivados = desactivar_terminos_retirados(s) if ejecutar else 0
            print(
                json.dumps(
                    {
                        "modo": "aplicar" if ejecutar else "vista_previa",
                        "accion": a.accion,
                        "terminos_retirados_activos": n_terms_activos,
                        "terminos_desactivados": n_desactivados,
                        **res,
                    },
                    ensure_ascii=False,
                )
            )
            if ejecutar:
                s.commit()
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
