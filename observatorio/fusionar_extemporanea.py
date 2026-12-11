"""Fusionar ofertas de una ejecución extemporánea al corte oficial (p. ej. Final 2026-II).

Idempotente: si la ejecución ya está en el corte destino, solo refresca piso/agregados.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update

from observatorio.agregados import refrescar_agregados_corte
from observatorio.db.modelos import (
    Curso,
    Ejecucion,
    Oferta,
    OfertaHabilidad,
    OfertaIdioma,
    OfertaSoftware,
)
from observatorio.normas_corrida import normalizar_corte, normalizar_semestre
from observatorio.proporciones_finales import capturar_piso_carreras_iguales

log = logging.getLogger("observatorio.fusionar_extemporanea")

ID_EJECUCION_EXT = "2026-II-extemporánea-23423e"
ID_EJECUCION_ANCLA_FINAL = "2026-II-final-98e7af"


def _conteos_incluidos_corte(s, semestre: str, corte: str) -> dict[str, int]:
    filas = s.execute(
        select(Oferta.carrera_principal, func.count())
        .where(
            Oferta.semestre == semestre,
            Oferta.corte == corte,
            Oferta.excluida_resultado_corrida.is_not(True),
        )
        .group_by(Oferta.carrera_principal)
    )
    return {str(c or ""): int(n) for c, n in filas if c}


def _actualizar_corte_tablas_hijas(s, semestre: str, corte_dest: str, corte_orig: str, ids_oferta: list[str]) -> dict[str, int]:
    if not ids_oferta:
        return {}
    cambios: dict[str, int] = {}
    for modelo, nombre in (
        (OfertaSoftware, "oferta_software"),
        (OfertaHabilidad, "oferta_habilidades"),
        (OfertaIdioma, "oferta_idiomas"),
    ):
        r = s.execute(
            update(modelo)
            .where(
                modelo.id_oferta.in_(ids_oferta),
                modelo.semestre == semestre,
                modelo.corte == corte_orig,
            )
            .values(corte=corte_dest)
        )
        cambios[nombre] = int(r.rowcount or 0)
    return cambios


def reportar_duplicados_dedup_global(
    s,
    id_ejecucion_ext: str,
    semestre: str,
    corte_final: str,
) -> list[dict[str, Any]]:
    """Ofertas incluidas de la ext. que comparten clave_dedup con otra incluida del mismo corte (sin borrar)."""
    ext = (
        select(Oferta.clave_dedup, Oferta.id_oferta)
        .where(
            Oferta.id_ejecucion == id_ejecucion_ext,
            Oferta.excluida_resultado_corrida.is_not(True),
            Oferta.clave_dedup.isnot(None),
        )
        .subquery()
    )
    q = (
        select(ext.c.clave_dedup, ext.c.id_oferta, func.count())
        .select_from(ext)
        .join(
            Oferta,
            (Oferta.clave_dedup == ext.c.clave_dedup)
            & (Oferta.semestre == semestre)
            & (Oferta.corte == corte_final)
            & (Oferta.id_ejecucion != id_ejecucion_ext)
            & (Oferta.excluida_resultado_corrida.is_not(True)),
        )
        .group_by(ext.c.clave_dedup, ext.c.id_oferta)
    )
    out: list[dict[str, Any]] = []
    for clave, id_ext, n in s.execute(q):
        out.append({"clave_dedup": clave, "id_oferta_ext": id_ext, "coincidencias_final_otras": int(n)})
    return out


def fusionar_extemporanea_en_corte(
    s,
    *,
    id_ejecucion: str = ID_EJECUCION_EXT,
    semestre: str = "2026-II",
    corte_destino: str = "Final",
    id_ejecucion_ancla: str = ID_EJECUCION_ANCLA_FINAL,
    dry_run: bool = False,
) -> dict[str, Any]:
    semestre_n = normalizar_semestre(semestre)
    corte_n = normalizar_corte(corte_destino)
    ejec = s.get(Ejecucion, id_ejecucion)
    if ejec is None:
        raise ValueError(f"No existe la ejecución {id_ejecucion}")

    informe: dict[str, Any] = {
        "id_ejecucion": id_ejecucion,
        "semestre": semestre_n,
        "corte_destino": corte_n,
        "id_ejecucion_ancla": id_ejecucion_ancla,
        "dry_run": dry_run,
    }
    informe["conteos_final_antes"] = _conteos_incluidos_corte(s, semestre_n, corte_n)

    corte_orig = ejec.corte
    ids_oferta = list(
        s.scalars(select(Oferta.id_oferta).where(Oferta.id_ejecucion == id_ejecucion))
    )
    informe["ofertas_ejecucion"] = len(ids_oferta)

    if corte_orig == corte_n and ejec.semestre == semestre_n:
        informe["ya_fusionado"] = True
        log.info("Ejecución %s ya asociada a %s · %s", id_ejecucion, semestre_n, corte_n)
    else:
        informe["corte_origen"] = corte_orig
        dup_antes = reportar_duplicados_dedup_global(s, id_ejecucion, semestre_n, corte_n)
        informe["duplicados_dedup_antes_fusion"] = dup_antes
        informe["duplicados_dedup_count"] = len(dup_antes)

        if dry_run:
            informe["accion"] = "omitido_dry_run"
            return informe

        if ids_oferta:
            s.execute(
                update(Oferta)
                .where(Oferta.id_oferta.in_(ids_oferta))
                .values(corte=corte_n, semestre=semestre_n)
            )
            informe["hijas"] = _actualizar_corte_tablas_hijas(
                s, semestre_n, corte_n, corte_orig, ids_oferta
            )

        s.execute(
            update(Curso)
            .where(Curso.id_ejecucion == id_ejecucion)
            .values(corte=corte_n, semestre=semestre_n)
        )
        ejec.semestre = semestre_n
        ejec.corte = corte_n
        if not (ejec.parametros or {}).get("extemporanea"):
            p = dict(ejec.parametros or {})
            p["extemporanea"] = True
            ejec.parametros = p

    if dry_run:
        return informe

    from observatorio.orquestador import total_corte

    informe["conteos_final_despues"] = _conteos_incluidos_corte(s, semestre_n, corte_n)
    informe["total_final_incluidas"] = total_corte(s, semestre_n, corte_n)

    ancla = s.get(Ejecucion, id_ejecucion_ancla)
    if ancla and (ancla.semestre, ancla.corte) == (semestre_n, corte_n):
        piso = capturar_piso_carreras_iguales(s, semestre_n, corte_n)
        prev = (ancla.parametros or {}).get("piso_carreras_iguales") or {}
        piso["fijado"] = True
        piso["referencia"] = prev.get("referencia") or "baseline reconsolidación Final"
        piso["actualizado_en"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        piso["nota"] = f"Incluye fusión extemporánea {id_ejecucion}"
        params = dict(ancla.parametros or {})
        params["piso_carreras_iguales"] = piso
        ancla.parametros = params
        informe["piso_carreras_iguales"] = {
            "total": piso["total"],
            "conteo_por_carrera": piso.get("conteo_por_carrera"),
            "fijado": True,
            "n_id_ofertas": len(piso.get("id_ofertas") or []),
        }

    ejec.total_corte = informe["total_final_incluidas"]
    s.flush()
    informe["agregados"] = refrescar_agregados_corte(s, semestre_n, corte_n)
    for e in s.scalars(select(Ejecucion).where(Ejecucion.semestre == semestre_n, Ejecucion.corte == corte_n)):
        e.total_corte = informe["total_final_incluidas"]

    informe["duplicados_dedup_post_fusion"] = reportar_duplicados_dedup_global(
        s, id_ejecucion, semestre_n, corte_n
    )
    return informe