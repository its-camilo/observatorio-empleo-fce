"""Reconsolidación de un corte completo (semestre+corte) con criterio de dedup actual.

No borra ofertas crudas. Reescribe ofertas procesadas del corte, recalcula proporciones y agregados.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, update

from observatorio.db.modelos import Ejecucion, Oferta, OfertaCruda
from observatorio.normas_corrida import normalizar_corte, normalizar_semestre
from observatorio.pipeline.procesar import ResultadoProceso

log = logging.getLogger("observatorio.reconsolidar")


@dataclass
class ConteosCorte:
    ofertas_incluidas: int
    ofertas_totales: int
    duplicados_proceso_suma: int
    crudas: int
    crudas_procesadas: int
    ejecuciones: int

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


def _token_confirmacion(semestre: str, corte: str) -> str:
    return f"{normalizar_semestre(semestre)}|{normalizar_corte(corte)}"


def listar_ejecuciones_corte(s, semestre: str, corte: str) -> list[Ejecucion]:
    semestre = normalizar_semestre(semestre)
    corte = normalizar_corte(corte)
    return list(
        s.scalars(
            select(Ejecucion)
            .where(Ejecucion.semestre == semestre, Ejecucion.corte == corte)
            .order_by(Ejecucion.creado_en.asc(), Ejecucion.id_ejecucion.asc())
        )
    )


def conteos_corte(s, semestre: str, corte: str) -> ConteosCorte:
    from observatorio.orquestador import total_corte

    semestre = normalizar_semestre(semestre)
    corte = normalizar_corte(corte)
    ejecs = listar_ejecuciones_corte(s, semestre, corte)
    ids = [e.id_ejecucion for e in ejecs]
    ofertas_incl = total_corte(s, semestre, corte)
    ofertas_tot = (
        s.scalar(select(func.count()).select_from(Oferta).where(Oferta.semestre == semestre, Oferta.corte == corte)) or 0
    )
    dup = sum(int(e.duplicados_proceso or 0) for e in ejecs)
    crudas = 0
    crudas_proc = 0
    if ids:
        crudas = s.scalar(select(func.count()).select_from(OfertaCruda).where(OfertaCruda.id_ejecucion.in_(ids))) or 0
        crudas_proc = (
            s.scalar(
                select(func.count())
                .select_from(OfertaCruda)
                .where(OfertaCruda.id_ejecucion.in_(ids), OfertaCruda.procesada.is_(True))
            )
            or 0
        )
    return ConteosCorte(ofertas_incl, ofertas_tot, dup, crudas, crudas_proc, len(ejecs))


def antes_desde_respaldo(ruta: Path) -> dict[str, int] | None:
    """Lee conteos ANTES desde un JSON de respaldo (p. ej. artefacto pre-reconsolidar)."""
    if not ruta.is_file():
        return None
    try:
        data = json.loads(ruta.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    conteos = data.get("conteos")
    if not isinstance(conteos, dict):
        return None
    return {k: int(conteos[k]) for k in ConteosCorte.__dataclass_fields__ if k in conteos}


def exportar_respaldo_corte(s, semestre: str, corte: str, ruta: Path) -> dict[str, Any]:
    semestre = normalizar_semestre(semestre)
    corte = normalizar_corte(corte)
    ofertas = list(
        s.scalars(select(Oferta).where(Oferta.semestre == semestre, Oferta.corte == corte).order_by(Oferta.id_oferta))
    )
    payload = {
        "semestre": semestre,
        "corte": corte,
        "exportado_en": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "conteos": conteos_corte(s, semestre, corte).as_dict(),
        "ofertas": [
            {
                "id_oferta": o.id_oferta,
                "fuente": o.fuente,
                "id_fuente": o.id_fuente,
                "url": o.url,
                "id_ejecucion": o.id_ejecucion,
                "cargo": o.cargo,
                "empresa": o.empresa,
                "ciudad": o.ciudad,
                "carrera_principal": o.carrera_principal,
                "excluida_resultado_corrida": o.excluida_resultado_corrida,
            }
            for o in ofertas
        ],
    }
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("Respaldo de %d ofertas del corte escrito en %s", len(ofertas), ruta)
    return payload


def _eliminar_ofertas_corte(s, semestre: str, corte: str) -> int:
    semestre = normalizar_semestre(semestre)
    corte = normalizar_corte(corte)
    n = s.scalar(select(func.count()).select_from(Oferta).where(Oferta.semestre == semestre, Oferta.corte == corte)) or 0
    s.execute(delete(Oferta).where(Oferta.semestre == semestre, Oferta.corte == corte))
    return n


def _resetear_crudas_corte(s, id_ejecuciones: list[str]) -> int:
    if not id_ejecuciones:
        return 0
    res = s.execute(
        update(OfertaCruda)
        .where(OfertaCruda.id_ejecucion.in_(id_ejecuciones))
        .values(procesada=False)
    )
    return res.rowcount or 0


def _resetear_metricas_proceso(ejecs: list[Ejecucion]) -> None:
    for ej in ejecs:
        ej.duplicados_proceso = 0
        ej.duplicados_eliminados = 0
        ej.no_relevantes = 0
        ej.ofertas_guardadas = 0
        ej.ofertas_relevantes = 0


class _ProcAgregado:
    total = ResultadoProceso()

    def guardar_no_catalogados(self) -> None:
        pass


def ejecutar_reconsolidacion_corte(
    s,
    semestre: str,
    corte: str,
    id_ejecucion_ancla: str,
    *,
    confirmar: str | None = None,
    respaldo_ruta: Path | None = None,
    solo_simular: bool = False,
    reanudar: bool = False,
    antes_respaldo_ruta: Path | None = None,
) -> tuple[Ejecucion, dict[str, Any]]:
    """Reconstruye ofertas del corte desde todas las crudas de sus ejecuciones."""
    from observatorio.parametros import leer_config
    from observatorio.proporciones_finales import aplicar_tras_consolidar
    from observatorio.agregados import refrescar_agregados_corte
    from observatorio.cache_respuesta import invalidar_caches_analitica
    from observatorio.db.crudas import commit_extraccion

    from observatorio.orquestador import _procesar_con_reintento, finalizar, total_corte

    semestre_n = normalizar_semestre(semestre)
    corte_n = normalizar_corte(corte)
    esperado = _token_confirmacion(semestre, corte)
    if confirmar != esperado:
        raise ValueError(f"Confirmación inválida. Use --confirmar {esperado!r}")

    ancla = s.get(Ejecucion, id_ejecucion_ancla)
    if ancla is None:
        raise ValueError(f"No existe la ejecución ancla {id_ejecucion_ancla}")
    if (ancla.semestre, ancla.corte) != (semestre_n, corte_n):
        raise ValueError("El run-id ancla no pertenece al semestre/corte indicado")

    ejecs = listar_ejecuciones_corte(s, semestre_n, corte_n)
    if not ejecs:
        raise ValueError(f"No hay ejecuciones para {semestre_n} · {corte_n}")

    antes = conteos_corte(s, semestre_n, corte_n)
    antes_informe = antes.as_dict()
    cargado = antes_desde_respaldo(antes_respaldo_ruta) if antes_respaldo_ruta else None
    if cargado:
        antes_informe = cargado
    informe: dict[str, Any] = {
        "semestre": semestre_n,
        "corte": corte_n,
        "id_ejecucion_ancla": id_ejecucion_ancla,
        "ejecuciones": [e.id_ejecucion for e in ejecs],
        "antes": antes_informe,
        "antes_bd_al_lanzar": antes.as_dict(),
        "solo_simular": solo_simular,
        "reanudar": reanudar,
    }
    if antes_respaldo_ruta and cargado:
        informe["antes_respaldo"] = str(antes_respaldo_ruta)
    log.info(
        "Reconsolidar %s · %s: ANTES ofertas_incluidas=%d duplicados_proceso(suma)=%d crudas=%d ejecuciones=%d",
        semestre_n,
        corte_n,
        antes_informe["ofertas_incluidas"],
        antes_informe["duplicados_proceso_suma"],
        antes_informe["crudas"],
        antes_informe["ejecuciones"],
    )
    if solo_simular:
        informe["despues"] = informe["antes"]
        return ancla, informe

    from observatorio.proporciones_finales import MODO_CARRERAS_IGUALES, capturar_piso_carreras_iguales, resolver_ajuste_config

    cfg_pre = leer_config(s)
    ajuste_ancla = resolver_ajuste_config(cfg_pre, ancla)
    params_ancla = dict(ancla.parametros or {})
    piso_prev = params_ancla.get("piso_carreras_iguales")
    piso_fijado = isinstance(piso_prev, dict) and piso_prev.get("fijado") is True
    if (
        ajuste_ancla.modo == MODO_CARRERAS_IGUALES
        and not piso_fijado
        and (not reanudar or not piso_prev)
    ):
        piso = capturar_piso_carreras_iguales(s, semestre_n, corte_n)
        params_ancla["piso_carreras_iguales"] = piso
        ancla.parametros = params_ancla
        s.flush()
        log.info(
            "Piso carreras iguales capturado: %d ofertas incluidas (%s)",
            piso["total"],
            piso.get("conteo_por_carrera"),
        )
        informe["piso_carreras_iguales"] = piso

    eliminadas = 0
    crudas_reset = 0
    if reanudar:
        log.info(
            "Reanudar reconsolidación: se conservan ofertas ya insertadas y crudas con procesada=true; "
            "solo se reprocesan crudas pendientes"
        )
    else:
        if respaldo_ruta:
            informe["respaldo"] = str(respaldo_ruta)
            exportar_respaldo_corte(s, semestre_n, corte_n, respaldo_ruta)
        eliminadas = _eliminar_ofertas_corte(s, semestre_n, corte_n)
        ids = [e.id_ejecucion for e in ejecs]
        crudas_reset = _resetear_crudas_corte(s, ids)
        _resetear_metricas_proceso(ejecs)
        s.flush()
        log.info("Eliminadas %d filas en ofertas del corte; %d crudas marcadas no procesadas", eliminadas, crudas_reset)

    cfg = leer_config(s)
    total_proc = ResultadoProceso()
    ancla.fase = "reconsolidando"
    ancla.estado = "en_curso"
    commit_extraccion(s)

    ultimo_proc = None
    for ej in ejecs:
        pendientes = s.scalar(
            select(func.count())
            .select_from(OfertaCruda)
            .where(OfertaCruda.id_ejecucion == ej.id_ejecucion, OfertaCruda.procesada.is_(False))
        ) or 0
        if reanudar and pendientes == 0:
            log.info("Ejecución %s sin crudas pendientes; se omite reproceso", ej.id_ejecucion)
            continue
        ej.fase = "procesando"
        log.info("Reprocesando crudas de ejecución %s (%d pendientes)", ej.id_ejecucion, pendientes)
        ultimo_proc = _procesar_con_reintento(s, ej, cfg)
        if reanudar:
            ej.duplicados_proceso = (ej.duplicados_proceso or 0) + ultimo_proc.total.duplicados
            ej.no_relevantes = (ej.no_relevantes or 0) + ultimo_proc.total.no_relevantes
        else:
            ej.duplicados_proceso = ultimo_proc.total.duplicados
            ej.no_relevantes = ultimo_proc.total.no_relevantes
        total_proc.sumar(ultimo_proc.total)
        commit_extraccion(s)
    if ultimo_proc is not None:
        ultimo_proc.guardar_no_catalogados()

    aplicar_tras_consolidar(s, ancla, cfg)
    invalidar_caches_analitica()
    refrescar_agregados_corte(s, semestre_n, corte_n)

    if reanudar:
        ancla.duplicados_proceso = sum(int(e.duplicados_proceso or 0) for e in ejecs)
        ancla.no_relevantes = sum(int(e.no_relevantes or 0) for e in ejecs)
    else:
        ancla.duplicados_proceso = total_proc.duplicados
        ancla.no_relevantes = total_proc.no_relevantes
    proc_final = _ProcAgregado()
    proc_final.total = total_proc
    finalizar(s, ancla, proc_final)

    total_sync = total_corte(s, semestre_n, corte_n)
    for ej in ejecs:
        ej.total_corte = total_sync
    s.flush()

    despues = conteos_corte(s, semestre_n, corte_n)
    informe["despues"] = despues.as_dict()
    informe["ofertas_eliminadas"] = eliminadas
    informe["crudas_reactivadas"] = crudas_reset
    log.info(
        "Reconsolidar %s · %s: DESPUÉS ofertas_incluidas=%d duplicados_proceso(suma)=%d crudas=%d",
        semestre_n,
        corte_n,
        despues.ofertas_incluidas,
        despues.duplicados_proceso_suma,
        despues.crudas,
    )
    return ancla, informe