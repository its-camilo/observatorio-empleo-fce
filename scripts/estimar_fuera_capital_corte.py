#!/usr/bin/env python3
"""Estima crudas que el filtro «fuera capital» rechazaba — solo lectura.

Uso:
  DATABASE_URL=... PYTHONPATH=. python scripts/estimar_fuera_capital_corte.py --semestre 2026-II --corte final
"""
from __future__ import annotations

import argparse
import sys
from datetime import date

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from observatorio.capitales import es_capital_departamental
from observatorio.db.modelos import Ejecucion, OfertaCruda
from observatorio.pipeline.limpieza import normalizar_cruda
from observatorio.texto import es_colombia


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--semestre", default="2026-II")
    p.add_argument("--corte", default="final")
    p.add_argument("--id-ejecucion", default="")
    args = p.parse_args()
    url = __import__("os").environ.get("DATABASE_URL") or __import__("os").environ.get("OBSERVATORIO_DATABASE_URL")
    if not url:
        print("Indique DATABASE_URL", file=sys.stderr)
        return 2
    engine = create_engine(url, pool_pre_ping=True)
    hoy = date.today()
    with Session(engine) as s:
        if args.id_ejecucion:
            q = select(OfertaCruda).where(OfertaCruda.id_ejecucion == args.id_ejecucion)
        else:
            q = (
                select(OfertaCruda)
                .join(Ejecucion, Ejecucion.id_ejecucion == OfertaCruda.id_ejecucion)
                .where(Ejecucion.semestre == args.semestre, Ejecucion.corte.ilike(args.corte.strip()))
            )
        filas = list(s.scalars(q))
        if filas:
            ej = s.get(Ejecucion, filas[0].id_ejecucion)
            hoy = ej.fecha or hoy if ej else hoy
    total = colombia = pasarian = fuera_cap = fuera_pais = error = 0
    ejemplos: list[str] = []
    for c in filas:
        total += 1
        datos = c.datos or {}
        try:
            f = normalizar_cruda(
                datos,
                termino=c.termino,
                carrera_termino=c.carrera_termino,
                semestre=args.semestre,
                corte=args.corte,
                fecha_extraccion=hoy,
                id_ejecucion=c.id_ejecucion,
            )
        except Exception:  # noqa: BLE001
            error += 1
            continue
        if not es_colombia(f["ubicacion_original"]):
            fuera_pais += 1
            continue
        colombia += 1
        if es_capital_departamental(f["ciudad"], f["ubicacion_original"]):
            pasarian += 1
        else:
            fuera_cap += 1
            if len(ejemplos) < 12:
                ejemplos.append(f"{f.get('cargo', '')[:60]} | {f.get('ciudad')} | {f.get('ubicacion_original')[:80]}")
    etiqueta = args.id_ejecucion or f"{args.semestre} · {args.corte}"
    print(f"Crudas ({etiqueta}): {total}")
    print(f"En Colombia (tras normalizar): {colombia}")
    print(f"Antes: rechazadas fuera capital: {fuera_cap} ({100*fuera_cap/max(colombia,1):.1f}% de Colombia)")
    print(f"Ya en capital/remoto: {pasarian}")
    print(f"Fuera de Colombia: {fuera_pais}; limpieza fallida: {error}")
    print(f"Con filtro desactivado, hasta {fuera_cap} crudas más entrarían al pipeline (sujeto a dedup/clasificación/etc.)")
    if ejemplos:
        print("Ejemplos que eran «fuera capital»:")
        for e in ejemplos:
            print(f"  - {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())