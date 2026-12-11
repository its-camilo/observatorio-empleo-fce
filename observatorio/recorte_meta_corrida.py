"""Recorte final por meta de incluidas (corrida extemporánea): marca excedente sin borrar filas."""
from __future__ import annotations

import logging
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from observatorio.db.modelos import Ejecucion, Oferta
from observatorio.filtro_ofertas import oferta_incluida_en_resultados

log = logging.getLogger("observatorio.recorte_meta")

MOTIVO_RECORTE_META = "recorte_meta_corrida"


def _clave_orden(o: Oferta) -> tuple:
    """Prioriza ofertas más recientes y con mejor trazabilidad al recortar."""
    fp = o.fecha_publicacion or date.min
    fe = o.fecha_extraccion or date.min
    return (fp, fe, o.id_oferta or "")


def _metas_recorte(params: dict) -> dict[str, int] | None:
    raw = params.get("recorte_final_meta_por_carrera") or params.get("meta_por_carrera")
    if isinstance(raw, dict) and raw:
        out: dict[str, int] = {}
        for k, v in raw.items():
            c = str(k).strip()
            if c and int(v or 0) > 0:
                out[c] = int(v)
        return out or None
    return None


def _recortar_lista(ofertas: list[Oferta], meta: int) -> tuple[int, int]:
    n = len(ofertas)
    if n <= meta:
        return n, 0
    ordenadas = sorted(ofertas, key=_clave_orden, reverse=True)
    omitidas = 0
    for o in ordenadas[meta:]:
        o.excluida_resultado_corrida = True
        o.motivo_exclusion_corrida = MOTIVO_RECORTE_META
        omitidas += 1
    return meta, omitidas


def aplicar_recorte_meta_corrida(s: Session, ejec: Ejecucion) -> dict:
    """Si hay más incluidas que la meta, excluye solo el excedente de esta ejecución."""
    params = ejec.parametros or {}
    metas_carrera = _metas_recorte(params)

    q = select(Oferta).where(Oferta.id_ejecucion == ejec.id_ejecucion, oferta_incluida_en_resultados())
    ofertas = list(s.scalars(q))
    carreras_cfg = params.get("carreras_corrida")
    if carreras_cfg:
        permitidas = {str(c).strip() for c in carreras_cfg if str(c).strip()}
        ofertas = [o for o in ofertas if (o.carrera_principal or "").strip() in permitidas]

    if metas_carrera:
        por_c: dict[str, list[Oferta]] = {}
        for o in ofertas:
            cp = (o.carrera_principal or "").strip()
            if cp in metas_carrera:
                por_c.setdefault(cp, []).append(o)
        detalle: dict[str, dict] = {}
        omitidas_total = 0
        incl_antes = len(ofertas)
        incl_despues = 0
        aplicado = False
        for carrera, meta_c in metas_carrera.items():
            grupo = por_c.get(carrera, [])
            antes = len(grupo)
            despues, omit = _recortar_lista(grupo, meta_c)
            incl_despues += despues
            omitidas_total += omit
            if omit > 0:
                aplicado = True
            detalle[carrera] = {"meta": meta_c, "incluidas_antes": antes, "incluidas_despues": despues, "omitidas": omit}
        resumen = {
            "aplicado": aplicado,
            "modo": "por_carrera",
            "meta_por_carrera": metas_carrera,
            "por_carrera": detalle,
            "incluidas_antes": incl_antes,
            "incluidas_despues": incl_despues,
            "omitidas_recorte": omitidas_total,
            "motivo_exclusion": MOTIVO_RECORTE_META,
        }
        if not aplicado:
            resumen["motivo"] = "bajo_meta"
        params = dict(params)
        params["recorte_final"] = resumen
        ejec.parametros = params
        log.info(
            "Recorte meta por carrera %s: %d → %d incluidas (%d marcadas %s)",
            ejec.id_ejecucion,
            incl_antes,
            incl_despues,
            omitidas_total,
            MOTIVO_RECORTE_META,
        )
        return resumen

    meta_raw = params.get("recorte_final_meta_incluidas")
    if meta_raw is None:
        meta_raw = params.get("meta_ofertas_guardadas")
    if meta_raw is None or int(meta_raw) <= 0:
        return {"aplicado": False, "motivo": "sin_meta_recorte"}
    meta = int(meta_raw)

    n = len(ofertas)
    if n <= meta:
        resumen = {"aplicado": False, "incluidas": n, "meta": meta, "motivo": "bajo_meta"}
        params["recorte_final"] = resumen
        ejec.parametros = params
        return resumen

    despues, omitidas = _recortar_lista(ofertas, meta)

    resumen = {
        "aplicado": True,
        "meta": meta,
        "incluidas_antes": n,
        "incluidas_despues": despues,
        "omitidas_recorte": omitidas,
        "motivo_exclusion": MOTIVO_RECORTE_META,
    }
    params = dict(params)
    params["recorte_final"] = resumen
    ejec.parametros = params
    log.info(
        "Recorte meta corrida %s: %d → %d incluidas (%d marcadas %s)",
        ejec.id_ejecucion,
        n,
        despues,
        omitidas,
        MOTIVO_RECORTE_META,
    )
    return resumen