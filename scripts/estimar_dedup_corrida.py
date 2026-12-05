#!/usr/bin/env python3
"""Estima pares de ofertas que el criterio antiguo fusionaría y el nuevo no.

Uso (solo lectura):

    python scripts/estimar_dedup_corrida.py 2026-II-final-0d41d2
"""
from __future__ import annotations

import sys
from collections import defaultdict
from datetime import date

from sqlalchemy import select

from observatorio.db.modelos import Ejecucion, OfertaCruda
from observatorio.db.sesion import sesion
from observatorio.pipeline.dedup import es_misma_publicacion
from observatorio.pipeline.limpieza import normalizar_cruda
from observatorio.texto import normalizar_clave


def _cerca_legacy(a: dict, b: dict, dias: int = 7) -> bool:
    if a.get("clave_dedup") != b.get("clave_dedup"):
        return False
    id_a, id_b = a.get("id_fuente"), b.get("id_fuente")
    if id_a and id_b and id_a == id_b:
        return True
    fa, fb = a.get("fecha_publicacion"), b.get("fecha_publicacion")
    if fa is None or fb is None:
        return False
    if abs((fa - fb).days) >= dias:
        return False
    desc_a, desc_b = a.get("descripcion"), b.get("descripcion")
    if not desc_a or not desc_b:
        return True
    if min(len(desc_a), len(desc_b)) < 48:
        return True

    def tokens(d: str) -> set[str]:
        return {t for t in normalizar_clave(d).split() if len(t) > 2}

    ta, tb = tokens(desc_a), tokens(desc_b)
    if not ta or not tb:
        return True
    return len(ta & tb) / min(len(ta), len(tb)) >= 0.35


def main() -> None:
    if len(sys.argv) < 2:
        print("Indique id_ejecucion", file=sys.stderr)
        raise SystemExit(2)
    idx = sys.argv[1]
    with sesion() as s:
        ej = s.get(Ejecucion, idx)
        if ej is None:
            print("No existe", idx)
            raise SystemExit(1)
        crudas = list(s.scalars(select(OfertaCruda).where(OfertaCruda.id_ejecucion == idx)))
        hoy = ej.fecha or date.today()
        filas = []
        for c in crudas:
            try:
                f = normalizar_cruda(
                    c.datos,
                    termino=c.termino,
                    carrera_termino=c.carrera_termino,
                    semestre=ej.semestre,
                    corte=ej.corte,
                    fecha_extraccion=hoy,
                    id_ejecucion=idx,
                )
                filas.append(f)
            except Exception:
                continue
        dp = getattr(ej, "duplicados_proceso", 0) or 0
        de = ej.duplicados_eliminados or 0

    by_clave: dict[str, list[dict]] = defaultdict(list)
    for f in filas:
        by_clave[f["clave_dedup"]].append(f)
    pares_legacy = pares_nuevo = 0
    for lista in by_clave.values():
        if len(lista) < 2:
            continue
        for i in range(len(lista)):
            for j in range(i + 1, len(lista)):
                if _cerca_legacy(lista[i], lista[j]):
                    pares_legacy += 1
                if es_misma_publicacion(lista[i], lista[j]):
                    pares_nuevo += 1
    print(f"Ejecución {idx}: {len(filas)} crudas normalizadas")
    print(f"Pares fusionables (criterio antiguo aprox., misma clave_dedup): {pares_legacy}")
    print(f"Pares fusionables (criterio nuevo): {pares_nuevo}")
    print(f"Pares que dejarían de fusionarse (muestra por clave_dedup): {max(0, pares_legacy - pares_nuevo)}")
    omit = (ej.parametros or {}).get("omitidas_extraccion") or 0
    print(f"duplicados_eliminados en BD: {de} (duplicados_proceso en consolidación: {dp})")
    print(f"omitidas_extraccion (id reencontrado en la misma corrida, sin nuevo detalle): {omit}")
    print("Nota: duplicados_eliminados = duplicados_proceso; las omitidas de extracción van aparte.")


if __name__ == "__main__":
    main()