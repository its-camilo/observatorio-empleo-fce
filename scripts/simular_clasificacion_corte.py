#!/usr/bin/env python3
"""Simula RF-06 (solo clasificación por reglas) sobre crudas de un corte — solo lectura.

Contrasta reglas en código actual vs. `main` (misma config BD cuando aplica).

Uso:
  DATABASE_URL=... python scripts/simular_clasificacion_corte.py --semestre 2026-II --corte final
"""
from __future__ import annotations

import argparse
import copy
import importlib.util
import subprocess
import sys
import types
from collections import Counter
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from observatorio.db.modelos import Ejecucion, OfertaCruda
from observatorio.parametros import leer_config
from observatorio.pipeline.clasificacion import ClasificadorReglas

REPO = Path(__file__).resolve().parents[1]


def _clasificador(cfg: dict) -> ClasificadorReglas:
    return ClasificadorReglas(
        cfg["reglas_carrera"],
        cfg["exclusion_titulo"],
        cfg["carreras"],
        cfg.get("exclusion_operativa_clasificacion") or cfg.get("exclusion_operativa_titulo"),
    )


def _cargar_clasificador_desde_ref_git(ref: str = "main"):
    """Importa ClasificadorReglas tal como está en otra ref (solo lectura)."""
    out = subprocess.run(
        ["git", "show", f"{ref}:observatorio/pipeline/clasificacion.py"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    name = "clasificacion_legacy_ref"
    mod = types.ModuleType(name)
    mod.__file__ = f"<git:{ref}:clasificacion.py>"
    sys.modules[name] = mod
    exec(compile(out.stdout, mod.__file__, "exec"), mod.__dict__)  # noqa: S102
    return mod.ClasificadorReglas


def _defaults_reglas_desde_ref(ref: str = "main") -> dict:
    out = subprocess.run(
        ["git", "show", f"{ref}:observatorio/parametros.py"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    ns: dict = {}
    exec(compile(out.stdout, f"<git:{ref}:parametros.py>", "exec"), ns)  # noqa: S102
    por = ns["POR_DEFECTO"]
    return {k: copy.deepcopy(v["valor"]) for k, v in por.items()}


def _clasificar(cl, cargo: str, desc: str, carrera: str | None, respaldo_cls=ClasificadorReglas) -> str:
    c = cl.clasificar(cargo, desc, carrera)
    if c.estado == "dudosa":
        c = respaldo_cls.respaldo(c, carrera)
    return c.estado


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--semestre", default="2026-II")
    p.add_argument("--corte", default="final")
    p.add_argument("--limite", type=int, default=0, help="0 = todas las crudas del corte")
    p.add_argument("--id-ejecucion", default="", help="Opcional: solo crudas de una ejecución")
    p.add_argument("--ref-antes", default="main", help="Git ref con reglas «antes»")
    args = p.parse_args()
    corte = args.corte.strip()
    url = __import__("os").environ.get("DATABASE_URL") or __import__("os").environ.get("OBSERVATORIO_DATABASE_URL")
    if not url:
        print("Indique DATABASE_URL", file=sys.stderr)
        return 2
    engine = create_engine(url, pool_pre_ping=True)
    ClsAntes = _cargar_clasificador_desde_ref_git(args.ref_antes)
    defs_main = _defaults_reglas_desde_ref(args.ref_antes)
    with Session(engine) as s:
        cfg = leer_config(s)
        cl_despues = _clasificador(cfg)
        cfg_antes = copy.deepcopy(cfg)
        for k in ("reglas_carrera", "exclusion_operativa_titulo"):
            if k in defs_main:
                cfg_antes[k] = defs_main[k]
        cl_antes = ClsAntes(
            cfg_antes["reglas_carrera"],
            cfg_antes["exclusion_titulo"],
            cfg_antes["carreras"],
            cfg_antes.get("exclusion_operativa_titulo"),
        )
        q = (
            select(OfertaCruda)
            .join(Ejecucion, Ejecucion.id_ejecucion == OfertaCruda.id_ejecucion)
            .where(Ejecucion.semestre == args.semestre, Ejecucion.corte.ilike(corte))
            .order_by(OfertaCruda.id)
        )
        if args.id_ejecucion:
            q = select(OfertaCruda).where(OfertaCruda.id_ejecucion == args.id_ejecucion).order_by(OfertaCruda.id)
        if args.limite:
            q = q.limit(args.limite)
        filas = list(s.scalars(q))
    antes_rel = antes_nr = despues_rel = despues_nr = 0
    nuevos_ejemplos: list[str] = []
    motivos_nr = Counter()
    con_cargo = 0
    for c in filas:
        datos = c.datos or {}
        cargo = (datos.get("cargo") or "").strip()
        desc = datos.get("descripcion") or ""
        if not cargo:
            continue
        con_cargo += 1
        ea = _clasificar(cl_antes, cargo, desc, c.carrera_termino, ClsAntes)
        ed = _clasificar(cl_despues, cargo, desc, c.carrera_termino, ClasificadorReglas)
        if ea == "relevante":
            antes_rel += 1
        else:
            antes_nr += 1
        if ed == "relevante":
            despues_rel += 1
            if ea != "relevante" and len(nuevos_ejemplos) < 25:
                nuevos_ejemplos.append(cargo[:120])
        else:
            despues_nr += 1
            cv = cl_despues.clasificar(cargo, desc, c.carrera_termino)
            motivos_nr[cv.motivo or "?"] += 1
    etiqueta = args.id_ejecucion or f"{args.semestre} · {corte}"
    print(f"Crudas ({etiqueta}): {len(filas)} filas, {con_cargo} con cargo")
    print(
        f"Antes ({args.ref_antes} + config BD salvo reglas/exclusión operativa de {args.ref_antes}): "
        f"{antes_rel} relevantes ({100*antes_rel/con_cargo:.1f}%), "
        f"{antes_nr} no_relevante ({100*antes_nr/con_cargo:.1f}%)"
    )
    print(
        f"Después (rama actual + config BD): {despues_rel} relevantes ({100*despues_rel/con_cargo:.1f}%), "
        f"{despues_nr} no_relevante ({100*despues_nr/con_cargo:.1f}%)"
    )
    print(f"Nuevas relevantes (antes no): {despues_rel - antes_rel}")
    if nuevos_ejemplos:
        print("Ejemplos de títulos que pasan a relevante:")
        for t in nuevos_ejemplos[:15]:
            print(f"  - {t}")
    print("Motivos no_relevante (reglas nuevas), top 8:")
    for mot, n in motivos_nr.most_common(8):
        print(f"  {n:5d}  {mot}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())