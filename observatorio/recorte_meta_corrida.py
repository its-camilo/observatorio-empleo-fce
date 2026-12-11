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


def aplicar_recorte_meta_corrida(s: Session, ejec: Ejecucion) -> dict:
    """Si hay más incluidas que la meta, excluye solo el excedente de esta ejecución."""
    params = ejec.parametros or {}
    meta_raw = params.get("recorte_final_meta_incluidas")
    if meta_raw is None:
        meta_raw = params.get("meta_ofertas_guardadas")
    if meta_raw is None or int(meta_raw) <= 0:
        return {"aplicado": False, "motivo": "sin_meta_recorte"}
    meta = int(meta_raw)

    q = select(Oferta).where(Oferta.id_ejecucion == ejec.id_ejecucion, oferta_incluida_en_resultados())
    ofertas = list(s.scalars(q))
    carreras = params.get("carreras_corrida")
    if carreras:
        permitidas = {str(c).strip() for c in carreras if str(c).strip()}
        ofertas = [o for o in ofertas if (o.carrera_principal or "").strip() in permitidas]

    n = len(ofertas)
    if n <= meta:
        resumen = {"aplicado": False, "incluidas": n, "meta": meta, "motivo": "bajo_meta"}
        params["recorte_final"] = resumen
        ejec.parametros = params
        return resumen

    ordenadas = sorted(ofertas, key=_clave_orden, reverse=True)
    mantener = {o.id_oferta for o in ordenadas[:meta]}
    omitidas = 0
    for o in ordenadas[meta:]:
        o.excluida_resultado_corrida = True
        o.motivo_exclusion_corrida = MOTIVO_RECORTE_META
        omitidas += 1

    resumen = {
        "aplicado": True,
        "meta": meta,
        "incluidas_antes": n,
        "incluidas_despues": meta,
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
        meta,
        omitidas,
        MOTIVO_RECORTE_META,
    )
    return resumen