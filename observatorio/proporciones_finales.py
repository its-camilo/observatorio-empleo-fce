"""Ajuste de proporciones en ofertas guardadas (±pp sobre plan) sin borrar filas."""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Iterable

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from sqlalchemy import select
from sqlalchemy.orm import Session

from observatorio.cupos_guardadas import FUENTE_INV, presupuestos_guardadas
from observatorio.db.modelos import Ejecucion, Oferta
from observatorio.normas_corrida import NOMBRES_FUENTE

log = logging.getLogger("observatorio.proporciones")

MOTIVO_AJUSTE = "ajuste_proporcion"
MODO_PRESUPUESTO = "presupuesto"
MODO_CARRERAS_IGUALES = "carreras_iguales"
_PESO_CLASIF = {"reglas": 0, "reglas_termino": 1, "reglas_respaldo": 2, "llm": 3}


@dataclass(frozen=True)
class AjusteConfig:
    habilitado: bool
    modo: str
    delta_pp: float
    tolerancia_pct: float
    ignorar_fuentes: bool


@dataclass
class OfertaScored:
    oferta: Oferta
    fuente_key: str
    carrera: str
    score_sort: tuple


def _raw_ajuste(cfg: dict, ejec: Ejecucion | None) -> dict:
    raw = dict(cfg.get("ajuste_proporcion_final") or {})
    if ejec is not None:
        over = (ejec.parametros or {}).get("ajuste_proporcion_final")
        if isinstance(over, dict):
            raw = {**raw, **over}
    return raw


def resolver_ajuste_config(cfg: dict, ejec: Ejecucion | None = None) -> AjusteConfig:
    raw = _raw_ajuste(cfg, ejec)
    if not raw.get("habilitado", True):
        return AjusteConfig(False, MODO_PRESUPUESTO, 5.0, 5.0, False)
    modo = str(raw.get("modo") or MODO_PRESUPUESTO)
    if modo not in (MODO_PRESUPUESTO, MODO_CARRERAS_IGUALES):
        modo = MODO_PRESUPUESTO
    return AjusteConfig(
        habilitado=True,
        modo=modo,
        delta_pp=float(raw.get("tolerancia_proporcion_pp", 5)),
        tolerancia_pct=float(raw.get("tolerancia_pct", 5)),
        ignorar_fuentes=bool(raw.get("ignorar_fuentes")),
    )


def ignorar_cupos_por_ajuste(cfg: dict, ejec: Ejecucion) -> bool:
    a = resolver_ajuste_config(cfg, ejec)
    return a.habilitado and a.modo == MODO_CARRERAS_IGUALES and a.ignorar_fuentes


def _config_ajuste(cfg: dict) -> tuple[bool, float]:
    a = resolver_ajuste_config(cfg, None)
    return a.habilitado, a.delta_pp


def _pesos_plan(params: dict, cfg: dict) -> tuple[dict[str, float], dict[str, float], dict[tuple[str, str], float]]:
    pf, pc, pfc = presupuestos_guardadas(params, cfg)
    total_f = sum(int(v) for v in pf.values()) or 1
    total_c = sum(int(v) for v in pc.values()) or 1
    total_fc = sum(int(v) for row in pfc.values() for v in row.values()) or 1
    p_src = {f: int(v) / total_f for f, v in pf.items()}
    p_car = {c: int(v) / total_c for c, v in pc.items()}
    p_fc: dict[tuple[str, str], float] = {}
    for f, row in pfc.items():
        fk = f if f in p_src else FUENTE_INV.get(f, f)
        for c, v in row.items():
            p_fc[(fk, c)] = int(v) / total_fc
    return p_src, p_car, p_fc


def puntaje_omision(o: Oferta) -> tuple:
    rank = _PESO_CLASIF.get(o.clasificado_por or "", 5)
    desc_len = len(o.descripcion or "")
    fp: date | None = o.fecha_publicacion
    fp_ord = fp.toordinal() if fp else 0
    return (rank, desc_len, fp_ord, o.id_oferta)


def _contadores(pool: list[OfertaScored]) -> tuple[dict[str, int], dict[str, int]]:
    por_f: dict[str, int] = {}
    por_c: dict[str, int] = {}
    for s in pool:
        por_f[s.fuente_key] = por_f.get(s.fuente_key, 0) + 1
        por_c[s.carrera] = por_c.get(s.carrera, 0) + 1
    return por_f, por_c


def _pct(n: int, total: int) -> float:
    return 100.0 * n / total if total else 0.0


def dentro_tolerancia(
    por_f: dict[str, int],
    por_c: dict[str, int],
    total: int,
    p_src: dict[str, float],
    p_car: dict[str, float],
    delta_pp: float,
) -> bool:
    if total == 0:
        return True
    for f, plan in p_src.items():
        actual = _pct(por_f.get(f, 0), total)
        if abs(actual - plan * 100) > delta_pp + 1e-4:
            return False
    for c, plan in p_car.items():
        actual = _pct(por_c.get(c, 0), total)
        if abs(actual - plan * 100) > delta_pp + 1e-4:
            return False
    return True


def _margen_filas(
    celdas: list[tuple[str, str]],
    p_src: dict[str, float],
    p_car: dict[str, float],
    delta_pp: float,
    total: int,
    n_vars: int,
    x_cols: slice,
) -> tuple[list[np.ndarray], list[float], list[float]]:
    tol = delta_pp / 100.0
    rows: list[np.ndarray] = []
    lb_rows: list[float] = []
    ub_rows: list[float] = []

    eq = np.zeros(n_vars)
    for i in range(len(celdas)):
        eq[x_cols.start + i] = 1.0
    rows.append(eq)
    lb_rows.append(float(total))
    ub_rows.append(float(total))

    for f in p_src:
        row = np.zeros(n_vars)
        for i, key in enumerate(celdas):
            if key[0] == f:
                row[x_cols.start + i] = 1.0
        rows.append(row)
        lb_rows.append((p_src[f] - tol) * total)
        ub_rows.append((p_src[f] + tol) * total)

    for c in p_car:
        row = np.zeros(n_vars)
        for i, key in enumerate(celdas):
            if key[1] == c:
                row[x_cols.start + i] = 1.0
        rows.append(row)
        lb_rows.append((p_car[c] - tol) * total)
        ub_rows.append((p_car[c] + tol) * total)

    return rows, lb_rows, ub_rows


def _vector_a_conteos(x: np.ndarray, celdas: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
    return {celdas[i]: int(x[i]) for i in range(len(celdas))}


def _milp_factible(
    av_fc: dict[tuple[str, str], int],
    p_src: dict[str, float],
    p_car: dict[str, float],
    delta_pp: float,
    total: int,
) -> bool:
    if total == 0:
        return True
    celdas = sorted(av_fc.keys())
    m = len(celdas)
    caps = np.array([int(av_fc[k]) for k in celdas], dtype=float)
    if total > int(caps.sum()):
        return False

    rows, lb_rows, ub_rows = _margen_filas(celdas, p_src, p_car, delta_pp, total, m, slice(0, m))
    A = np.vstack(rows)
    res = milp(
        c=-np.ones(m),
        integrality=np.ones(m, dtype=int),
        bounds=Bounds(np.zeros(m), caps),
        constraints=LinearConstraint(A, np.array(lb_rows), np.array(ub_rows)),
    )
    if not res.success or res.x is None:
        return False
    x = np.round(res.x).astype(int)
    x = np.clip(x, 0, caps.astype(int))
    if int(x.sum()) != total:
        return False
    counts = _vector_a_conteos(x, celdas)
    por_f: dict[str, int] = defaultdict(int)
    por_c: dict[str, int] = defaultdict(int)
    for (s, c), n in counts.items():
        por_f[s] += n
        por_c[c] += n
    return dentro_tolerancia(por_f, por_c, total, p_src, p_car, delta_pp)


def _milp_asignar(
    av_fc: dict[tuple[str, str], int],
    p_src: dict[str, float],
    p_car: dict[str, float],
    delta_pp: float,
    total: int,
    p_fc: dict[tuple[str, str], float] | None,
) -> dict[tuple[str, str], int] | None:
    celdas = sorted(av_fc.keys())
    m = len(celdas)
    caps = np.array([int(av_fc[k]) for k in celdas], dtype=int)
    if total == 0:
        return {k: 0 for k in celdas}

    targets = np.array(
        [
            (p_fc.get(k, p_src[k[0]] * p_car[k[1]]) if p_fc else p_src[k[0]] * p_car[k[1]]) * total
            for k in celdas
        ],
        dtype=float,
    )

    n_slack = 2 * m
    n_vars = m + n_slack
    x_slice = slice(0, m)

    rows, lb_rows, ub_rows = _margen_filas(celdas, p_src, p_car, delta_pp, total, n_vars, x_slice)
    for i in range(m):
        row = np.zeros(n_vars)
        row[i] = 1.0
        row[m + i] = -1.0
        row[m + m + i] = 1.0
        rows.append(row)
        lb_rows.append(float(targets[i]))
        ub_rows.append(float(targets[i]))

    A = np.vstack(rows)
    c_obj = np.zeros(n_vars)
    c_obj[m:] = 1.0
    integrality = np.ones(n_vars, dtype=int)
    integrality[m:] = 0

    res = milp(
        c=c_obj,
        integrality=integrality,
        bounds=Bounds(
            np.concatenate([np.zeros(m), np.zeros(n_slack)]),
            np.concatenate([caps.astype(float), np.full(n_slack, np.inf)]),
        ),
        constraints=LinearConstraint(A, np.array(lb_rows), np.array(ub_rows)),
    )
    if not res.success or res.x is None:
        return _milp_asignar_simple(av_fc, p_src, p_car, delta_pp, total)

    x = np.floor(res.x[:m] + 1e-6).astype(int)
    x = np.clip(x, 0, caps)
    x = _reparar_suma_entera(x, caps, celdas, p_src, p_car, delta_pp, total, p_fc)
    if x is None:
        return _milp_asignar_simple(av_fc, p_src, p_car, delta_pp, total)
    return _vector_a_conteos(x, celdas)


def _milp_asignar_simple(
    av_fc: dict[tuple[str, str], int],
    p_src: dict[str, float],
    p_car: dict[str, float],
    delta_pp: float,
    total: int,
) -> dict[tuple[str, str], int] | None:
    celdas = sorted(av_fc.keys())
    m = len(celdas)
    caps = np.array([int(av_fc[k]) for k in celdas], dtype=float)
    rows, lb_rows, ub_rows = _margen_filas(celdas, p_src, p_car, delta_pp, total, m, slice(0, m))
    A = np.vstack(rows)
    res = milp(
        c=-np.ones(m),
        integrality=np.ones(m, dtype=int),
        bounds=Bounds(np.zeros(m), caps),
        constraints=LinearConstraint(A, np.array(lb_rows), np.array(ub_rows)),
    )
    if not res.success or res.x is None:
        return None
    x = np.round(res.x).astype(int)
    x = np.clip(x, 0, caps.astype(int))
    if int(x.sum()) != total:
        x = _reparar_suma_entera(x, caps.astype(int), celdas, p_src, p_car, delta_pp, total, None)
        if x is None:
            return None
    counts = _vector_a_conteos(x, celdas)
    por_f: dict[str, int] = defaultdict(int)
    por_c: dict[str, int] = defaultdict(int)
    for (s, c), n in counts.items():
        por_f[s] += n
        por_c[c] += n
    if not dentro_tolerancia(por_f, por_c, total, p_src, p_car, delta_pp):
        return None
    return counts


def _reparar_suma_entera(
    x: np.ndarray,
    caps: np.ndarray,
    celdas: list[tuple[str, str]],
    p_src: dict[str, float],
    p_car: dict[str, float],
    delta_pp: float,
    objetivo: int,
    p_fc: dict[tuple[str, str], float] | None,
) -> np.ndarray | None:
    x = x.copy()
    diff = objetivo - int(x.sum())
    targets = None
    if p_fc:
        targets = {celdas[i]: p_fc.get(celdas[i], 0) * objetivo for i in range(len(celdas))}

    def viable(vec: np.ndarray) -> bool:
        counts = _vector_a_conteos(vec, celdas)
        por_f: dict[str, int] = defaultdict(int)
        por_c: dict[str, int] = defaultdict(int)
        for (s, c), n in counts.items():
            por_f[s] += n
            por_c[c] += n
        return dentro_tolerancia(por_f, por_c, objetivo, p_src, p_car, delta_pp)

    guard = 0
    while diff != 0 and guard < 100000:
        guard += 1
        if diff < 0:
            candidatos = [i for i in range(len(celdas)) if x[i] > 0]
            if not candidatos:
                return None
            if targets:
                i = max(candidatos, key=lambda j: (x[j] - targets.get(celdas[j], 0), x[j]))
            else:
                i = max(candidatos, key=lambda j: x[j])
            x[i] -= 1
            diff += 1
        else:
            candidatos = [i for i in range(len(celdas)) if x[i] < caps[i]]
            if not candidatos:
                return None
            if targets:
                i = max(candidatos, key=lambda j: (targets.get(celdas[j], 0) - x[j], -j))
            else:
                i = max(candidatos, key=lambda j: (caps[j] - x[j]))
            x[i] += 1
            diff -= 1
    if int(x.sum()) != objetivo or not viable(x):
        return None
    return x


def resolver_conteos_celdas(
    av_fc: dict[tuple[str, str], int],
    p_src: dict[str, float],
    p_car: dict[str, float],
    delta_pp: float,
    p_fc: dict[tuple[str, str], float] | None = None,
) -> dict[tuple[str, str], int]:
    max_cap = sum(av_fc.values())
    if max_cap == 0:
        return {}

    lo, hi = 0, max_cap
    mejor_t = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if _milp_factible(av_fc, p_src, p_car, delta_pp, mid):
            mejor_t = mid
            lo = mid + 1
        else:
            hi = mid - 1

    if mejor_t == 0:
        return {k: 0 for k in av_fc}

    sol = _milp_asignar(av_fc, p_src, p_car, delta_pp, mejor_t, p_fc)
    if sol is not None:
        return sol

    sol = _milp_asignar_simple(av_fc, p_src, p_car, delta_pp, mejor_t)
    if sol is not None:
        return sol

    return _mejor_esfuerzo_desviacion(av_fc, p_src, p_car, p_fc)


def _mejor_esfuerzo_desviacion(
    av_fc: dict[tuple[str, str], int],
    p_src: dict[str, float],
    p_car: dict[str, float],
    p_fc: dict[tuple[str, str], float] | None,
) -> dict[tuple[str, str], int]:
    max_cap = sum(av_fc.values())
    mejor: tuple[float, int, dict[tuple[str, str], int]] | None = None
    for t in range(max_cap, 0, -1):
        sol = _milp_asignar_simple(av_fc, p_src, p_car, 100.0, t)
        if sol is None:
            continue
        por_f: dict[str, int] = defaultdict(int)
        por_c: dict[str, int] = defaultdict(int)
        for (s, c), n in sol.items():
            por_f[s] += n
            por_c[c] += n
        dev = 0.0
        for f, plan in p_src.items():
            dev = max(dev, abs(_pct(por_f.get(f, 0), t) - plan * 100))
        for c, plan in p_car.items():
            dev = max(dev, abs(_pct(por_c.get(c, 0), t) - plan * 100))
        cand = (dev, -t, sol)
        if mejor is None or cand < mejor:
            mejor = cand
    return mejor[2] if mejor else {k: 0 for k in av_fc}


def dentro_tolerancia_carreras_iguales(conteos: dict[str, int], tolerancia_pct: float) -> bool:
    vals = [int(v) for v in conteos.values() if v > 0]
    if len(vals) <= 1:
        return True
    mn, mx = min(vals), max(vals)
    if mn <= 0:
        return mx <= 0
    return mx <= mn * (1 + tolerancia_pct / 100.0) + 1e-6


def capturar_piso_carreras_iguales(s: Session, semestre: str, corte: str) -> dict:
    """Snapshot de ofertas incluidas del corte (antes de reconsolidar / reproceso)."""
    ofertas = list(
        s.scalars(select(Oferta).where(Oferta.semestre == semestre, Oferta.corte == corte))
    )
    incl = [o for o in ofertas if o.excluida_resultado_corrida not in (True,)]
    por_c: dict[str, int] = defaultdict(int)
    ids: list[str] = []
    for o in incl:
        ids.append(o.id_oferta)
        c = (o.carrera_principal or "").strip()
        if c:
            por_c[c] += 1
    return {
        "total": len(ids),
        "conteo_por_carrera": dict(por_c),
        "id_ofertas": ids,
        "capturado_en": __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat().replace("+00:00", "Z"),
    }


def _conteos_desde_ids(ofertas: list[Oferta], keep: set[str]) -> dict[str, int]:
    por_c: dict[str, int] = defaultdict(int)
    by_id = {o.id_oferta: o for o in ofertas}
    for oid in keep:
        o = by_id.get(oid)
        if not o:
            continue
        c = (o.carrera_principal or "").strip()
        if c:
            por_c[c] += 1
    return dict(por_c)


def rebalancear_carreras_iguales_solo_agregar(
    ofertas: list[Oferta],
    *,
    piso_ids: set[str],
    carreras: list[str],
    tolerancia_pct: float,
    piso_conteos: dict[str, int] | None = None,
) -> set[str]:
    """Equilibra carreras solo agregando candidatas; nunca quita el piso ni inclusiones actuales."""
    by_id = {o.id_oferta: o for o in ofertas}
    keep: set[str] = set()
    for oid in piso_ids:
        if oid in by_id:
            keep.add(oid)
    for o in ofertas:
        if o.excluida_resultado_corrida not in (True,):
            keep.add(o.id_oferta)

    por_c: dict[str, list[OfertaScored]] = defaultdict(list)
    for o in ofertas:
        if o.id_oferta in keep:
            continue
        fk = FUENTE_INV.get(o.fuente, (o.fuente or "").lower())
        cp = (o.carrera_principal or "").strip()
        if not fk or not cp:
            continue
        por_c[cp].append(OfertaScored(o, fk, cp, puntaje_omision(o)))
    for items in por_c.values():
        items.sort(key=lambda x: x.score_sort)

    orden = [c for c in carreras if c in por_c or any((by_id[i].carrera_principal or "").strip() == c for i in keep)]
    if not orden:
        orden = sorted({(o.carrera_principal or "").strip() for o in ofertas if (o.carrera_principal or "").strip()})
    idx = {c: 0 for c in orden}
    conteos = _conteos_desde_ids(ofertas, keep)
    minimos = {c: int((piso_conteos or {}).get(c, 0)) for c in orden}

    def _tiene_candidata(c: str) -> bool:
        return idx.get(c, 0) < len(por_c.get(c, []))

    def _sub_piso(c: str) -> bool:
        return conteos.get(c, 0) < minimos.get(c, 0) and _tiene_candidata(c)

    while any(_sub_piso(c) for c in orden):
        dest = min((c for c in orden if _sub_piso(c)), key=lambda c: conteos.get(c, 0))
        s = por_c[dest][idx[dest]]
        idx[dest] += 1
        keep.add(s.oferta.id_oferta)
        conteos[dest] = conteos.get(dest, 0) + 1

    while True:
        for c in orden:
            conteos.setdefault(c, 0)
        if dentro_tolerancia_carreras_iguales(conteos, tolerancia_pct):
            break
        min_count = min(conteos.get(c, 0) for c in orden)
        debiles = [c for c in orden if conteos.get(c, 0) == min_count and _tiene_candidata(c)]
        if debiles:
            dest = debiles[0]
        else:
            m = min_count
            cap = m if tolerancia_pct <= 0 else int(m * (1 + tolerancia_pct / 100.0) + 0.999)
            opciones = [c for c in orden if conteos.get(c, 0) < cap and _tiene_candidata(c)]
            if not opciones:
                break
            dest = min(opciones, key=lambda c: conteos.get(c, 0))
        s = por_c[dest][idx[dest]]
        idx[dest] += 1
        keep.add(s.oferta.id_oferta)
        conteos[dest] = conteos.get(dest, 0) + 1
    return keep


def seleccionar_por_omision(
    scored: list[OfertaScored],
    p_src: dict[str, float],
    p_car: dict[str, float],
    delta_pp: float,
    p_fc: dict[tuple[str, str], float] | None = None,
) -> set[str]:
    if not scored:
        return set()

    por_celda: dict[tuple[str, str], list[OfertaScored]] = defaultdict(list)
    for s in scored:
        por_celda[(s.fuente_key, s.carrera)].append(s)
    for items in por_celda.values():
        items.sort(key=lambda x: x.score_sort)

    av_fc = {k: len(v) for k, v in por_celda.items()}
    objetivos = resolver_conteos_celdas(av_fc, p_src, p_car, delta_pp, p_fc)

    keep: set[str] = set()
    for key, items in por_celda.items():
        n = objetivos.get(key, 0)
        for s in items[:n]:
            keep.add(s.oferta.id_oferta)
    return keep


def _score_ofertas(ofertas: Iterable[Oferta]) -> list[OfertaScored]:
    out: list[OfertaScored] = []
    for o in ofertas:
        fk = FUENTE_INV.get(o.fuente, o.fuente.lower())
        cp = (o.carrera_principal or "").strip()
        if not fk or not cp:
            continue
        out.append(OfertaScored(o, fk, cp, puntaje_omision(o)))
    out.sort(key=lambda s: s.score_sort)
    return out


def max_total_factible(
    av_fc: dict[tuple[str, str], int],
    p_src: dict[str, float],
    p_car: dict[str, float],
    delta_pp: float,
    p_fc: dict[tuple[str, str], float] | None = None,
) -> int:
    return sum(resolver_conteos_celdas(av_fc, p_src, p_car, delta_pp, p_fc).values())


def factible_total(
    total: int,
    av_src: dict[str, int],
    av_car: dict[str, int],
    av_fc: dict[tuple[str, str], int],
    p_src: dict[str, float],
    p_car: dict[str, float],
    delta_pp: float,
) -> bool:
    return max_total_factible(av_fc, p_src, p_car, delta_pp) >= total


def recomputar_ajuste_proporcion(s: Session, ejec: Ejecucion, cfg: dict) -> dict:
    ajuste = resolver_ajuste_config(cfg, ejec)
    params = ejec.parametros or {}
    if not ajuste.habilitado:
        return {"aplicado": False, "motivo": "deshabilitado"}
    if getattr(ejec, "modo", None) == "prueba":
        return {"aplicado": False, "motivo": "modo_prueba"}

    alcance_corte = ajuste.modo == MODO_CARRERAS_IGUALES
    if alcance_corte:
        ofertas = list(
            s.scalars(select(Oferta).where(Oferta.semestre == ejec.semestre, Oferta.corte == ejec.corte))
        )
    else:
        ofertas = list(s.scalars(select(Oferta).where(Oferta.id_ejecucion == ejec.id_ejecucion)))

    carreras_cfg = cfg.get("carreras") or []
    piso_ids: set[str] = set()
    piso_meta = params.get("piso_carreras_iguales") or {}
    if ajuste.modo == MODO_CARRERAS_IGUALES and isinstance(piso_meta.get("id_ofertas"), list):
        piso_ids = {str(x) for x in piso_meta["id_ofertas"]}

    for o in ofertas:
        if o.motivo_exclusion_corrida == MOTIVO_AJUSTE:
            o.excluida_resultado_corrida = False
            o.motivo_exclusion_corrida = None

    keep_init: set[str] = set()
    if ajuste.modo == MODO_CARRERAS_IGUALES:
        for o in ofertas:
            if o.excluida_resultado_corrida not in (True,):
                keep_init.add(o.id_oferta)
        keep_init.update(oid for oid in piso_ids if any(x.id_oferta == oid for x in ofertas))
        piso_conteos = piso_meta.get("conteo_por_carrera") if isinstance(piso_meta, dict) else None
        keep = rebalancear_carreras_iguales_solo_agregar(
            ofertas,
            piso_ids=piso_ids,
            carreras=carreras_cfg,
            tolerancia_pct=ajuste.tolerancia_pct,
            piso_conteos=piso_conteos if isinstance(piso_conteos, dict) else None,
        )
        if not keep:
            return {"aplicado": False, "motivo": "sin_ofertas"}
    else:
        activas = [o for o in ofertas if not o.excluida_resultado_corrida]
        if not activas:
            return {"aplicado": False, "motivo": "sin_ofertas"}
        scored = _score_ofertas(activas)
        p_src, p_car, p_fc = _pesos_plan(params, cfg)
        keep = seleccionar_por_omision(scored, p_src, p_car, ajuste.delta_pp, p_fc)

    omitidas_por_celda: dict[str, int] = {}
    total_omit = 0
    total_inicial = len(keep_init) if ajuste.modo == MODO_CARRERAS_IGUALES else 0
    for o in ofertas:
        if o.id_oferta in keep:
            o.excluida_resultado_corrida = False
            o.motivo_exclusion_corrida = None
            continue
        if ajuste.modo == MODO_CARRERAS_IGUALES and o.id_oferta in keep_init:
            continue
        if o.excluida_resultado_corrida and o.motivo_exclusion_corrida != MOTIVO_AJUSTE:
            continue
        fk = FUENTE_INV.get(o.fuente, (o.fuente or "").lower())
        cp = (o.carrera_principal or "").strip()
        o.excluida_resultado_corrida = True
        o.motivo_exclusion_corrida = MOTIVO_AJUSTE
        if ajuste.modo != MODO_CARRERAS_IGUALES or o.id_oferta not in keep_init:
            total_omit += 1
        clave = cp if ajuste.modo == MODO_CARRERAS_IGUALES else f"{NOMBRES_FUENTE.get(fk, fk)} · {cp}"
        omitidas_por_celda[clave] = omitidas_por_celda.get(clave, 0) + 1

    incluidas = [o for o in ofertas if not o.excluida_resultado_corrida]
    por_f, por_c = _contadores(_score_ofertas(incluidas))
    n = len(incluidas)
    resumen: dict = {
        "aplicado": True,
        "modo": ajuste.modo,
        "alcance": "corte" if alcance_corte else "ejecucion",
        "total_incluidas": n,
        "omitidas_ajuste": total_omit,
        "omitidas_por_celda": omitidas_por_celda,
        "final_carrera_conteo": {c: por_c.get(c, 0) for c in (carreras_cfg or list(por_c.keys()))},
    }
    if ajuste.modo == MODO_CARRERAS_IGUALES:
        resumen["total_disponible"] = len(ofertas)
        resumen["piso_total"] = len(piso_ids)
        resumen["total_antes_ajuste"] = total_inicial
        resumen["agregadas_ajuste"] = max(0, n - total_inicial)
        resumen["tolerancia_pct"] = ajuste.tolerancia_pct
        resumen["dentro_tolerancia"] = dentro_tolerancia_carreras_iguales(resumen["final_carrera_conteo"], ajuste.tolerancia_pct)
        log.info(
            "Ajuste carreras iguales %s · %s: %d incluidas (+%d), piso %d, omitidas candidatas %d (±%.1f%%)",
            ejec.semestre,
            ejec.corte,
            n,
            resumen["agregadas_ajuste"],
            len(piso_ids),
            total_omit,
            ajuste.tolerancia_pct,
        )
    else:
        resumen["total_disponible"] = len(activas)
        p_src, p_car, p_fc = _pesos_plan(params, cfg)
        plan_f = {NOMBRES_FUENTE.get(f, f): round(p * 100, 2) for f, p in p_src.items()}
        resumen.update(
            {
                "tolerancia_pp": ajuste.delta_pp,
                "plan_fuente_pct": plan_f,
                "plan_carrera_pct": {k: round(v * 100, 2) for k, v in p_car.items()},
                "final_fuente_pct": {NOMBRES_FUENTE.get(f, f): round(_pct(por_f.get(f, 0), n), 2) for f in p_src},
                "final_carrera_pct": {c: round(_pct(por_c.get(c, 0), n), 2) for c in p_car},
                "dentro_tolerancia": dentro_tolerancia(por_f, por_c, n, p_src, p_car, ajuste.delta_pp),
            }
        )
        log.info(
            "Ajuste proporción %s: %d incluidas, %d omitidas (±%.1f pp)",
            ejec.id_ejecucion,
            n,
            total_omit,
            ajuste.delta_pp,
        )
    return resumen


def aplicar_tras_consolidar(s: Session, ejec: Ejecucion, cfg: dict) -> None:
    resumen = recomputar_ajuste_proporcion(s, ejec, cfg)
    if not resumen.get("aplicado"):
        return
    params = dict(ejec.parametros or {})
    params["ajuste_proporcion"] = resumen
    ejec.parametros = params
    if resumen.get("omitidas_ajuste"):
        det = list(ejec.errores_detalle or [])
        msg = (
            f"Ajuste de proporción: {resumen['omitidas_ajuste']} ofertas excluidas del resultado "
            f"({resumen['total_incluidas']} incluidas). Detalle por celda: {resumen.get('omitidas_por_celda')}"
        )
        if msg not in det:
            det.append(msg)
        ejec.errores_detalle = det