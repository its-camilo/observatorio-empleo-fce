"""Overrides por ejecución (workflow / CLI) sin cambiar defaults globales en parametros.py."""
from __future__ import annotations

import copy
import math
from typing import Any

from observatorio.distribucion import distribucion_carreras_igualitaria
from observatorio.parametros import CARRERAS as CARRERAS_FCE
from observatorio.pipeline.nivel_experiencia import normalizar_config_niveles
from observatorio.plan_extraccion import presupuesto_fuente_carrera, presupuesto_por_carrera, presupuesto_por_fuente

# Referencia histórica aproximada crudas → incluidas (Economía, filtros actuales).
TASA_CRUDAS_A_INCLUIDAS_ECONOMIA = 0.28
HOLGURA_EXTRACCION_EXTEMPORANEA = 3.5


def _normalizar_lista_carreras(carreras: list[str]) -> list[str]:
    canon = {c.lower(): c for c in CARRERAS_FCE}
    salida: list[str] = []
    for raw in carreras:
        c = (raw or "").strip()
        if not c:
            continue
        clave = c.lower()
        if clave not in canon:
            raise ValueError(f"Carrera no reconocida en override: {c!r}. Use: {', '.join(CARRERAS_FCE)}")
        if canon[clave] not in salida:
            salida.append(canon[clave])
    return salida


def parse_meta_por_carrera_csv(texto: str | None) -> dict[str, int] | None:
    """Formato: 'Contaduría Pública:1000,Economía:1000' (nombres de carrera FCE)."""
    if not texto or not str(texto).strip():
        return None
    out: dict[str, int] = {}
    for parte in str(texto).split(","):
        parte = parte.strip()
        if not parte:
            continue
        if ":" in parte:
            nombre, valor = parte.split(":", 1)
        elif "=" in parte:
            nombre, valor = parte.split("=", 1)
        else:
            raise ValueError(f"Meta por carrera inválida: {parte!r} (use Carrera:1000)")
        nombre = nombre.strip()
        meta = int(valor.strip())
        if meta <= 0:
            continue
        canon = _normalizar_lista_carreras([nombre])
        out[canon[0]] = meta
    return out or None


def parse_carreras_csv(texto: str | None) -> list[str] | None:
    if not texto or not str(texto).strip():
        return None
    partes = [p.strip() for p in str(texto).split(",") if p.strip()]
    return _normalizar_lista_carreras(partes) if partes else None


def fusionar_overrides_parametros(
    params: dict | None,
    *,
    carreras: list[str] | None = None,
    ventana_dias: int | None = None,
    meta_guardadas: int | None = None,
    meta_por_carrera: dict[str, int] | None = None,
    extemporanea: bool = False,
) -> dict[str, Any]:
    """Guarda overrides en ejec.parametros (solo claves presentes)."""
    p = dict(params or {})
    if carreras:
        p["carreras_corrida"] = _normalizar_lista_carreras(carreras)
    if ventana_dias is not None and int(ventana_dias) > 0:
        p["ventana_dias"] = int(ventana_dias)
    if meta_por_carrera:
        mp = {k: int(v) for k, v in meta_por_carrera.items() if int(v) > 0}
        if mp:
            p["meta_por_carrera"] = mp
            p["recorte_final_meta_por_carrera"] = dict(mp)
            p["meta_ofertas_guardadas"] = sum(mp.values())
    elif meta_guardadas is not None and int(meta_guardadas) > 0:
        p["meta_ofertas_guardadas"] = int(meta_guardadas)
    if extemporanea:
        p["extemporanea"] = True
        p["extraccion_agresiva"] = True
        p["sin_cupo_guardadas_proceso"] = True
        p.setdefault(
            "ajuste_proporcion_final",
            {"habilitado": False, "motivo": "corrida_extemporanea"},
        )
        if meta_por_carrera and p.get("meta_ofertas_guardadas"):
            pass
        elif meta_guardadas is not None and int(meta_guardadas) > 0:
            p["recorte_final_meta_incluidas"] = int(meta_guardadas)
        elif p.get("meta_ofertas_guardadas"):
            p["recorte_final_meta_incluidas"] = int(p["meta_ofertas_guardadas"])
    return p


def objetivo_crudas_con_holgura(
    meta_incluidas: int,
    *,
    tasa_incluidas_sobre_crudas: float = TASA_CRUDAS_A_INCLUIDAS_ECONOMIA,
    multiplicador_holgura: float = HOLGURA_EXTRACCION_EXTEMPORANEA,
) -> int:
    """Meta de crudas con margen amplio (p. ej. 3–4× las crudas «necesarias» según tasa histórica)."""
    meta = max(1, int(meta_incluidas))
    tasa = max(0.12, min(0.5, float(tasa_incluidas_sobre_crudas)))
    holgura = max(1.0, float(multiplicador_holgura))
    necesarias = math.ceil(meta / tasa)
    return int(math.ceil(necesarias * holgura))


def construir_presupuestos_extraccion_agresiva(
    cfg: dict,
    meta_incluidas_final: int,
    fuentes: list[str],
    *,
    tasa: float = TASA_CRUDAS_A_INCLUIDAS_ECONOMIA,
    holgura: float = HOLGURA_EXTRACCION_EXTEMPORANEA,
) -> dict[str, Any]:
    """Presupuesto de crudas holgado; cupo de guardadas solo se aplica al recorte final."""
    meta = max(1, int(meta_incluidas_final))
    objetivo_crudas = objetivo_crudas_con_holgura(meta, tasa_incluidas_sobre_crudas=tasa, multiplicador_holgura=holgura)
    presu_f = presupuesto_por_fuente(objetivo_crudas, fuentes, cfg)
    presu_c = presupuesto_por_carrera(objetivo_crudas, cfg)
    presu_fc = presupuesto_fuente_carrera(presu_f, cfg)
    presu_g_f = presupuesto_por_fuente(meta, fuentes, cfg)
    presu_g_c = presupuesto_por_carrera(meta, cfg)
    presu_g_fc = presupuesto_fuente_carrera(presu_g_f, cfg)
    niveles_snap = copy.deepcopy(normalizar_config_niveles(cfg.get("niveles_experiencia")))
    return {
        "meta_ofertas_guardadas": meta,
        "recorte_final_meta_incluidas": meta,
        "sin_cupo_guardadas_proceso": True,
        "extraccion_agresiva": True,
        "objetivo_ofertas_corrida": objetivo_crudas,
        "objetivo_crudas_holgura": objetivo_crudas,
        "tasa_conversion_referencia": tasa,
        "holgura_extraccion": holgura,
        "presupuesto_guardadas_fuentes": presu_g_f,
        "presupuesto_guardadas_carreras": presu_g_c,
        "presupuesto_guardadas_fuente_carrera": presu_g_fc,
        "presupuesto_fuentes": presu_f,
        "presupuesto_carreras": presu_c,
        "presupuesto_fuente_carrera": presu_fc,
        "niveles_experiencia": niveles_snap,
    }


def cfg_efectiva(cfg: dict, params: dict | None) -> dict:
    """Copia de config con carreras / ventana de la ejecución."""
    p = params or {}
    c = copy.deepcopy(cfg)
    if p.get("ventana_dias"):
        c["ventana_dias"] = int(p["ventana_dias"])
    carreras = p.get("carreras_corrida")
    if carreras:
        c["carreras"] = list(carreras)
        c["distribucion_carreras"] = distribucion_carreras_igualitaria(carreras)
    if p.get("extraccion_agresiva") or p.get("extemporanea"):
        fuentes = c.get("fuentes") or {}
        caps = {"linkedin": 150, "indeed": 150, "computrabajo": 80}
        for clave, tope in caps.items():
            if clave in fuentes:
                actual = int(fuentes[clave].get("max_por_particion") or 0)
                fuentes[clave] = {**fuentes[clave], "max_por_particion": max(actual, tope)}
        if "linkedin" in fuentes:
            fuentes["linkedin"] = {**fuentes["linkedin"], "terminos_por_consulta": 1}
        if "computrabajo" in fuentes:
            pag = int(fuentes["computrabajo"].get("max_paginas") or 0)
            fuentes["computrabajo"] = {**fuentes["computrabajo"], "max_paginas": max(pag, 5)}
        c["fuentes"] = fuentes
    return c


def ventana_dias_efectiva(params: dict | None, cfg: dict) -> int:
    p = params or {}
    if p.get("ventana_dias"):
        return int(p["ventana_dias"])
    return int(cfg.get("ventana_dias", 30))


def carreras_permitidas(params: dict | None) -> set[str] | None:
    raw = (params or {}).get("carreras_corrida")
    if not raw:
        return None
    return set(_normalizar_lista_carreras(list(raw)))


def filtrar_terminos_por_carrera(terminos, carreras: set[str] | None):
    if not carreras:
        return list(terminos)
    return [t for t in terminos if t.carrera in carreras]