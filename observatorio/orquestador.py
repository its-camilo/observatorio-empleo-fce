"""Orquestación de una corrida: preparar → extraer (por fragmentos) → consolidar.

Una corrida se puede interrumpir y retomar con el mismo `id_ejecucion`: las
particiones ya hechas no se repiten y las ofertas crudas ya procesadas no se
vuelven a procesar (requerimiento de la sección 11).
"""
from __future__ import annotations

import logging
import os
import time
import traceback
import uuid
from collections import Counter
from datetime import date

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from observatorio.db.crudas import (
    ERRORES_CONEXION_BD,
    asegurar_sesion_activa,
    commit_extraccion,
    con_reintento_conexion,
    es_error_conexion_bd,
    insertar_cruda,
    ids_crudas_ejecucion_fuente,
    liberar_conexion_para_espera,
    recuperar_sesion_db,
)
from observatorio.db.modelos import Curso, Ejecucion, Oferta, OfertaCruda, Particion, TerminoBusqueda, ahora
from observatorio.db.semilla import sembrar_todo
from observatorio.parametros import leer_config
from observatorio.plan_extraccion import (
    fuentes_para_corrida,
    max_particiones_fuente,
    minutos_por_fuente,
    objetivo_ofertas_corrida,
    ordenar_fuentes,
    presupuesto_fuente_carrera,
    presupuesto_por_carrera,
    presupuesto_por_fuente,
)
from observatorio.scraper.base import Consulta
from observatorio.scraper.http import FuenteBloqueada, explicar_error
from observatorio.scraper.linkedin_consultas import (
    DEFAULT_TERMINOS_POR_GRUPO,
    DEFAULT_UBICACION_BUSQUEDA,
    clave_ubicacion_regional,
    expresion_keywords_linkedin,
    parsear_grupo_terminos,
    serializar_grupo,
)

from observatorio.normas_corrida import NOMBRES_FUENTE, normalizar_semestre, resolver_corte_corrida
from observatorio.overrides_corrida import (
    carreras_permitidas,
    cfg_efectiva,
    construir_presupuestos_extraccion_agresiva,
    filtrar_terminos_por_carrera,
    fusionar_overrides_parametros,
    ventana_dias_efectiva,
)
from observatorio.cupos_guardadas import (
    ajustar_factor_extraccion,
    construir_presupuestos_preparar,
    deficits_guardadas,
    estimar_rendimiento_fc,
    logro_guardadas,
    presupuestos_guardadas,
)
from observatorio.filtro_ofertas import oferta_incluida_en_resultados
from observatorio.pipeline.nivel_experiencia import linkedin_query_f_e, niveles_efectivos, normalizar_config_niveles
from observatorio.proporciones_finales import aplicar_tras_consolidar

log = logging.getLogger("observatorio.corrida")


def contar_crudas_ejecucion(s: Session, id_ejecucion: str) -> int:
    return s.scalar(select(func.count()).select_from(OfertaCruda).where(OfertaCruda.id_ejecucion == id_ejecucion)) or 0


def limite_extraccion_corrida(cfg: dict, ejec: Ejecucion) -> int:
    """Alias histórico: objetivo de ofertas crudas por corrida (congelado en ejec.parametros al preparar)."""
    return objetivo_ofertas_corrida(cfg, ejec.parametros)


def contar_crudas_fuente(s: Session, id_ejecucion: str, fuente: str) -> int:
    nombre = NOMBRES_FUENTE.get(fuente, fuente)
    return int(
        s.scalar(
            select(func.count())
            .select_from(OfertaCruda)
            .where(OfertaCruda.id_ejecucion == id_ejecucion, OfertaCruda.fuente == nombre)
        )
        or 0
    )


def contar_crudas_carrera(s: Session, id_ejecucion: str, carrera: str) -> int:
    return int(
        s.scalar(
            select(func.count())
            .select_from(OfertaCruda)
            .where(OfertaCruda.id_ejecucion == id_ejecucion, OfertaCruda.carrera_termino == carrera)
        )
        or 0
    )


def contar_crudas_fuente_carrera(s: Session, id_ejecucion: str, fuente: str, carrera: str) -> int:
    nombre = NOMBRES_FUENTE.get(fuente, fuente)
    return int(
        s.scalar(
            select(func.count())
            .select_from(OfertaCruda)
            .where(OfertaCruda.id_ejecucion == id_ejecucion, OfertaCruda.fuente == nombre,
                   OfertaCruda.carrera_termino == carrera)
        )
        or 0
    )


def crear_extractor(fuente: str, cfg_fuente: dict):
    retraso = tuple(cfg_fuente.get("retraso_segundos") or (2.0, 4.0))
    if fuente == "linkedin":
        from observatorio.scraper.linkedin import LinkedIn

        retraso_li = tuple(cfg_fuente.get("retraso_segundos") or (4.0, 8.0))
        return LinkedIn(retraso=retraso_li)
    if fuente == "indeed":
        from observatorio.scraper.jobspy_fuentes import Indeed
        return Indeed(retraso=retraso)
    if fuente == "computrabajo":
        from observatorio.scraper.computrabajo import Computrabajo
        return Computrabajo(retraso=retraso, max_paginas=int(cfg_fuente.get("max_paginas", 3)))
    raise ValueError(f"Fuente desconocida: {fuente}")


# ---------------------------------------------------------------------------
# 1. Preparar
# ---------------------------------------------------------------------------
def preparar(
    s: Session,
    semestre: str,
    corte: str,
    id_ejecucion: str | None = None,
    ejecutado_por: str | None = None,
    modo: str = "completa",
    fuentes: list[str] | None = None,
    limite_terminos: int | None = None,
    limite_ubicaciones: int | None = None,
    max_por_particion: int | None = None,
    ejecutor: str | None = None,
    solo_consolidar: bool = False,
    reconsolidar: bool = False,
    carreras_override: list[str] | None = None,
    ventana_dias_override: int | None = None,
    meta_guardadas_override: int | None = None,
    meta_por_carrera_override: dict[str, int] | None = None,
    extemporanea: bool = False,
) -> Ejecucion:
    sembrar_todo(s)
    cfg = leer_config(s)
    semestre = normalizar_semestre(semestre)
    corte, extemporanea = resolver_corte_corrida(corte, extemporanea=extemporanea)
    id_ejecucion = id_ejecucion or f"{semestre}-{corte.lower()}-{uuid.uuid4().hex[:6]}"
    ejec = s.get(Ejecucion, id_ejecucion)
    if solo_consolidar or reconsolidar:
        if ejec is None:
            raise ValueError(f"{'reconsolidar' if reconsolidar else 'solo_consolidar'} requiere un run-id de corrida existente")
        if (ejec.semestre, ejec.corte) != (semestre, corte):
            raise ValueError("Ese id de ejecución ya existe con otro semestre/corte")
        params = ejec.parametros or {}
        n_particiones = s.scalar(select(func.count()).select_from(Particion).where(Particion.id_ejecucion == id_ejecucion)) or 0
        if not (
            params.get("presupuesto_fuentes")
            and params.get("presupuesto_carreras")
            and params.get("presupuesto_fuente_carrera")
            and n_particiones > 0
        ):
            raise ValueError(
                "solo_consolidar/reconsolidar exigen presupuestos congelados y particiones de una corrida ya preparada"
            )
        ejec.ejecutado_por = ejecutado_por or ejec.ejecutado_por or os.getenv("GITHUB_ACTOR") or "local"
        ejec.estado = "en_curso"
        ejec.fase = "reconsolidando" if reconsolidar else "procesando"
        ejec.fin = None
        if ejecutor:
            ejec.ejecutor = ejecutor
        if os.getenv("GITHUB_RUN_ID"):
            ejec.github_run_url = (
                f"{os.getenv('GITHUB_SERVER_URL', 'https://github.com')}/"
                f"{os.getenv('GITHUB_REPOSITORY')}/actions/runs/{os.getenv('GITHUB_RUN_ID')}"
            )
        log.info(
            "%s %s: se reutilizan crudas en BD (presupuestos congelados)",
            "Reconsolidación de corte" if reconsolidar else "Solo consolidación",
            id_ejecucion,
        )
        s.flush()
        return ejec
    if ejec is None:
        ejec = Ejecucion(id_ejecucion=id_ejecucion, semestre=semestre, corte=corte)
        s.add(ejec)
    elif (ejec.semestre, ejec.corte) != (semestre, corte):
        raise ValueError("Ese id de ejecución ya existe con otro semestre/corte")
    ejec.ejecutado_por = ejecutado_por or ejec.ejecutado_por or os.getenv("GITHUB_ACTOR") or "local"
    ejec.modo = modo
    if ejecutor:
        ejec.ejecutor = ejecutor
    ejec.estado = "en_curso"
    ejec.fase = "preparada"
    ejec.inicio = ejec.inicio or ahora()
    if os.getenv("GITHUB_RUN_ID"):
        ejec.github_run_url = f"{os.getenv('GITHUB_SERVER_URL', 'https://github.com')}/{os.getenv('GITHUB_REPOSITORY')}/actions/runs/{os.getenv('GITHUB_RUN_ID')}"

    params = ejec.parametros or {}
    n_particiones = s.scalar(select(func.count()).select_from(Particion).where(Particion.id_ejecucion == id_ejecucion)) or 0
    presupuesto_congelado = bool(
        params.get("presupuesto_fuentes")
        and params.get("presupuesto_carreras")
        and params.get("presupuesto_fuente_carrera")
        and n_particiones > 0
    )
    if not presupuesto_congelado:
        params = fusionar_overrides_parametros(
            params,
            carreras=carreras_override,
            ventana_dias=ventana_dias_override,
            meta_guardadas=meta_guardadas_override,
            meta_por_carrera=meta_por_carrera_override,
            extemporanea=extemporanea,
        )
        ejec.parametros = params
    cfg_run = cfg_efectiva(cfg, params)

    if presupuesto_congelado:
        objetivo = int(params.get("objetivo_ofertas_corrida") or 0)
        activas = ordenar_fuentes(list(params["presupuesto_fuentes"].keys()))
        ejec.meta_ofertas = objetivo or ejec.meta_ofertas
        log.info("Reanudación %s: se conservan presupuestos congelados (%d particiones existentes)",
                 id_ejecucion, n_particiones)
        cfg_run_reanud = cfg_efectiva(cfg, params)
        ampliar_extraccion_en_reanudacion(s, ejec, cfg_run_reanud)
    else:
        objetivo = objetivo_ofertas_corrida(cfg_run, params)
        activas = fuentes_para_corrida(cfg_run, fuentes)
        meta_guardadas = int(params.get("meta_ofertas_guardadas") or 0)
        if meta_guardadas <= 0:
            meta_guardadas = max(0, int(cfg_run.get("meta_ofertas") or objetivo or 0))
        if meta_guardadas <= 0:
            meta_guardadas = objetivo
        ejec.meta_ofertas = meta_guardadas
        if meta_guardadas > 0 and activas:
            if params.get("extraccion_agresiva") or params.get("extemporanea"):
                presu = construir_presupuestos_extraccion_agresiva(cfg_run, meta_guardadas, activas)
            else:
                presu = construir_presupuestos_preparar(cfg_run, meta_guardadas, activas)
            ejec.parametros = {**params, **presu}
        else:
            presupuesto = presupuesto_por_fuente(objetivo, activas, cfg_run) if objetivo > 0 else {}
            presupuesto_carreras = presupuesto_por_carrera(objetivo, cfg_run) if objetivo > 0 else {}
            ejec.parametros = {
                **params,
                "objetivo_ofertas_corrida": objetivo,
                "presupuesto_fuentes": presupuesto,
                "presupuesto_carreras": presupuesto_carreras,
                "presupuesto_fuente_carrera": presupuesto_fuente_carrera(presupuesto, cfg_run),
                "niveles_experiencia": normalizar_config_niveles(cfg_run.get("niveles_experiencia")),
            }
        ejec.fuentes = ", ".join(NOMBRES_FUENTE[f] for f in activas)
        terminos = list(
            s.scalars(
                select(TerminoBusqueda)
                .where(TerminoBusqueda.activo.is_(True), TerminoBusqueda.tipo == "principal")
                .order_by(TerminoBusqueda.carrera, TerminoBusqueda.id)
            )
        )
        terminos = filtrar_terminos_por_carrera(terminos, carreras_permitidas(ejec.parametros))
        if limite_terminos:
            por_carrera: dict[str, list] = {}
            for t in terminos:
                por_carrera.setdefault(t.carrera, []).append(t)
            terminos, i = [], 0
            while len(terminos) < limite_terminos and any(i < len(v) for v in por_carrera.values()):
                for v in por_carrera.values():
                    if i < len(v) and len(terminos) < limite_terminos:
                        terminos.append(v[i])
                i += 1
        ejec.terminos_usados = sorted({f"{t.carrera}: {t.termino}" for t in terminos})
        ubicaciones = cfg_run["ubicaciones"][:limite_ubicaciones] if limite_ubicaciones else cfg_run["ubicaciones"]
        crear_particiones(
            s, ejec, activas, terminos, ubicaciones, cfg_run, mini=False, max_por_particion=max_por_particion
        )
    s.flush()
    return ejec


FACTOR_CONSULTAS = 4  # consultas planeadas por cada consulta "llena" que cabría en el cupo
MIN_CONSULTAS_CARRERA = 4  # mínimo de consultas por fuente y carrera


def crear_particiones(s: Session, ejec: Ejecucion, fuentes: list[str], terminos, ubicaciones: list[dict], cfg: dict,
                      mini: bool, max_por_particion: int | None = None, extra_por_carrera: int | None = None,
                      carreras: set[str] | None = None, ronda_cupo_extra: bool = False) -> int:
    """Crea las consultas (término × ciudad) por fuente.

    Las consultas se reparten entre carreras según el cupo fuente×carrera y se intercalan
    (Administración, Contaduría, Economía, Administración, ...), y dentro de cada carrera se
    rotan los términos antes de repetir ciudad. Así un tope bajo no deja todo en la primera
    carrera ni en el primer término.
    """
    existentes = {(p.fuente, p.termino, p.ubicacion) for p in s.scalars(select(Particion).where(Particion.id_ejecucion == ejec.id_ejecucion))}
    params = ejec.parametros or {}
    presupuesto = params.get("presupuesto_fuentes") or {}
    cupo_fc = params.get("presupuesto_fuente_carrera") or presupuesto_fuente_carrera(presupuesto, cfg)
    fuentes_orden = ordenar_fuentes(fuentes)
    por_carrera: dict[str, list] = {}
    for t in terminos:
        por_carrera.setdefault(t.carrera, []).append(t)
    n = 0
    for f in fuentes_orden:
        max_part_f = int(max_por_particion or cfg["fuentes"].get(f, {}).get("max_por_particion", 100))
        cupo = presupuesto.get(f)
        con_tope = not mini and not extra_por_carrera and not ronda_cupo_extra and cupo is not None and int(cupo) > 0
        factor = max(1, int((params.get("factor_consultas_corrida") or cfg.get("factor_consultas", FACTOR_CONSULTAS))))
        colas: dict[str, list] = {}
        li_region = DEFAULT_UBICACION_BUSQUEDA
        li_grupo = DEFAULT_TERMINOS_POR_GRUPO
        if f == "linkedin":
            li_cfg = cfg.get("fuentes", {}).get("linkedin", {})
            li_region = str(li_cfg.get("ubicacion_busqueda") or DEFAULT_UBICACION_BUSQUEDA)
            li_grupo = max(1, int(li_cfg.get("terminos_por_consulta") or DEFAULT_TERMINOS_POR_GRUPO))
        if params.get("extraccion_agresiva") or params.get("extemporanea"):
            factor = max(factor, 6)
            if f == "linkedin":
                li_grupo = 1
        for carrera, ts in por_carrera.items():
            if carreras is not None and carrera not in carreras:
                continue
            ts_f = [t for t in ts if not [x for x in (t.fuentes or "").split(",") if x.strip()]
                    or f in [x.strip() for x in (t.fuentes or "").split(",")]]
            pares = []
            if f == "linkedin":
                clave_u = clave_ubicacion_regional(li_region)
                for i in range(0, len(ts_f), li_grupo):
                    batch = ts_f[i : i + li_grupo]
                    tg = serializar_grupo([t.termino for t in batch])
                    if (f, tg, clave_u) not in existentes:
                        pares.append((tg, clave_u, carrera))
            else:
                for u in ubicaciones:  # primero todos los términos en la ciudad principal, luego la siguiente
                    lugar = u.get(f)
                    if lugar is None or (lugar == "" and f in ("linkedin", "indeed")):
                        continue
                    clave_u = f"{u['nombre']}|{lugar}|{'remoto' if u.get('remoto') else ''}"
                    for t in ts_f:
                        if (f, t.termino, clave_u) not in existentes:
                            pares.append((t, clave_u))
            if con_tope:
                cupo_c = int((cupo_fc.get(f) or {}).get(carrera) or 0)
                if cupo_c <= 0:
                    continue
                # Una consulta casi nunca trae max_por_particion ofertas nuevas (repetidas, ventana de 30 días,
                # pocas vacantes en ciudades pequeñas): se planean varias de más; el cupo corta la extracción.
                pares = pares[: max(MIN_CONSULTAS_CARRERA, max_particiones_fuente(cupo_c, max_part_f) * factor)]
            elif extra_por_carrera:
                pares = pares[:extra_por_carrera]
            colas[carrera] = pares
        i = 0
        while any(i < len(v) for v in colas.values()):
            for pares in colas.values():
                if i < len(pares):
                    if f == "linkedin":
                        tg, clave_u, carrera_li = pares[i]
                        if (f, tg, clave_u) in existentes:
                            continue
                        s.add(
                            Particion(
                                id_ejecucion=ejec.id_ejecucion,
                                fuente=f,
                                termino=tg,
                                carrera=carrera_li,
                                ubicacion=clave_u,
                                mini=mini,
                                ofertas=0,
                            )
                        )
                        existentes.add((f, tg, clave_u))
                    else:
                        t, clave_u = pares[i]
                        if (f, t.termino, clave_u) in existentes:
                            continue
                        s.add(
                            Particion(
                                id_ejecucion=ejec.id_ejecucion,
                                fuente=f,
                                termino=t.termino,
                                carrera=t.carrera,
                                ubicacion=clave_u,
                                mini=mini,
                                ofertas=0,
                            )
                        )
                        existentes.add((f, t.termino, clave_u))
                    n += 1
            i += 1
    if max_por_particion:
        ejec.parametros = {**(ejec.parametros or {}), "max_por_particion": max_por_particion}
    s.flush()
    return n


def ampliar_extraccion_en_reanudacion(s: Session, ejec: Ejecucion, cfg: dict) -> int:
    """Añade consultas (términos ampliados, LinkedIn 1×1) si una fuente agotó el plan y sigue bajo cupo de crudas."""
    params = ejec.parametros or {}
    if not (params.get("extemporanea") or params.get("extraccion_agresiva")):
        return 0
    if int(params.get("ampliaciones_reanudacion", 0)) >= 3:
        return 0
    objetivo = int(params.get("objetivo_ofertas_corrida") or 0)
    if objetivo and contar_crudas_ejecucion(s, ejec.id_ejecucion) >= objetivo:
        return 0
    presu_f = params.get("presupuesto_fuentes") or {}
    activas = ordenar_fuentes(list(presu_f.keys()))
    fuentes_ampliar: list[str] = []
    for f in activas:
        pendientes = (
            s.scalar(
                select(func.count())
                .select_from(Particion)
                .where(
                    Particion.id_ejecucion == ejec.id_ejecucion,
                    Particion.fuente == f,
                    Particion.estado == "pendiente",
                )
            )
            or 0
        )
        if pendientes > 0:
            continue
        cupo = int(presu_f.get(f) or 0)
        if cupo <= 0:
            continue
        hecho = contar_crudas_fuente(s, ejec.id_ejecucion, f)
        if hecho < int(cupo * 0.85):
            fuentes_ampliar.append(f)
    if not fuentes_ampliar:
        return 0
    terminos = list(
        s.scalars(
            select(TerminoBusqueda)
            .where(TerminoBusqueda.activo.is_(True), TerminoBusqueda.tipo.in_(["principal", "ampliado"]))
            .order_by(TerminoBusqueda.tipo, TerminoBusqueda.carrera, TerminoBusqueda.id)
        )
    )
    terminos = filtrar_terminos_por_carrera(terminos, carreras_permitidas(params))
    if not terminos:
        return 0
    n = crear_particiones(s, ejec, fuentes_ampliar, terminos, cfg["ubicaciones"], cfg, mini=False)
    if n > 0:
        ejec.parametros = {**params, "ampliaciones_reanudacion": int(params.get("ampliaciones_reanudacion", 0)) + 1}
        usados = set(ejec.terminos_usados or [])
        usados |= {f"{t.carrera}: {t.termino}" for t in terminos}
        ejec.terminos_usados = sorted(usados)
        log.info(
            "Reanudación %s: +%d consultas en %s (ampliación %d/3)",
            ejec.id_ejecucion,
            n,
            ", ".join(fuentes_ampliar),
            ejec.parametros["ampliaciones_reanudacion"],
        )
    return n


def matriz(s: Session, id_ejecucion: str) -> list[dict]:
    """Trabajos paralelos para GitHub Actions: un elemento por fuente × fragmento (uso local / legado)."""
    cfg = leer_config(s)
    fuentes = ordenar_fuentes(
        [f for (f,) in s.execute(select(Particion.fuente).where(Particion.id_ejecucion == id_ejecucion).distinct())]
    )
    salida = []
    for f in fuentes:
        n = max(1, int(cfg["fuentes"].get(f, {}).get("fragmentos", 1)))
        salida.extend({"fuente": f, "fragmento": i, "fragmentos": n} for i in range(n))
    return salida


def matriz_extraccion_fuentes(
    s: Session,
    id_ejecucion: str,
    max_minutos_total: float = 320,
    fuentes_filtradas: list[str] | None = None,
) -> list[dict]:
    """Un job de GitHub Actions por fuente (paralelos): cada uno recibe el tiempo completo del job.

    El reparto proporcional de minutos aplica solo a ``extraer_secuencial`` (extracción local en serie).
    """
    ejec = s.get(Ejecucion, id_ejecucion)
    if ejec and (ejec.parametros or {}).get("presupuesto_fuentes"):
        fuentes = ordenar_fuentes(list((ejec.parametros or {})["presupuesto_fuentes"].keys()))
    else:
        fuentes = ordenar_fuentes(
            [f for (f,) in s.execute(select(Particion.fuente).where(Particion.id_ejecucion == id_ejecucion).distinct())]
        )
    if fuentes_filtradas:
        permitidas = {x.strip().lower() for x in fuentes_filtradas if x.strip()}
        fuentes = [f for f in fuentes if f in permitidas]
    if not fuentes:
        return []
    t = round(float(max_minutos_total), 1)
    return [{"fuente": f, "max_minutos": t} for f in fuentes]


def extraer_fuente(
    s: Session,
    id_ejecucion: str,
    fuente: str,
    max_minutos: float | None = None,
) -> list[dict]:
    """Todos los fragmentos de una fuente en un solo proceso (job paralelo en Actions)."""
    cfg = leer_config(s)
    n_frag = max(1, int(cfg["fuentes"].get(fuente, {}).get("fragmentos", 1)))
    t0 = time.time()
    resumenes: list[dict] = []
    for frag in range(n_frag):
        restante = None
        if max_minutos is not None:
            restante = max_minutos - (time.time() - t0) / 60
            if restante <= 0:
                log.info("[%s] Tiempo asignado a esta fuente agotado en fragmento %d/%d", fuente, frag + 1, n_frag)
                break
        resumenes.append(extraer(s, id_ejecucion, fuente, frag, n_frag, max_minutos=restante))
        ultimo = resumenes[-1]
        if ultimo.get("tope_alcanzado") or ultimo.get("cupo_fuente_alcanzado") or ultimo.get("bloqueada"):
            break
    return resumenes


# ---------------------------------------------------------------------------
# 2. Extraer
# ---------------------------------------------------------------------------
def extraer(s: Session, id_ejecucion: str, fuente: str, fragmento: int = 0, fragmentos: int = 1,
            max_minutos: float | None = None, solo_mini: bool = False, relleno: bool = False) -> dict:
    ejec = s.get(Ejecucion, id_ejecucion)
    if ejec is None:
        raise ValueError(f"No existe la ejecución {id_ejecucion}")
    cfg = cfg_efectiva(leer_config(s), ejec.parametros)
    cfg_f = cfg["fuentes"].get(fuente, {})
    max_part = int((ejec.parametros or {}).get("max_por_particion") or cfg_f.get("max_por_particion", 100))
    extractor = crear_extractor(fuente, cfg_f)
    if hasattr(extractor, "http"):
        extractor.http.on_espera_larga = lambda: liberar_conexion_para_espera(s)
    nombre = NOMBRES_FUENTE[fuente]
    q = select(Particion).where(Particion.id_ejecucion == id_ejecucion, Particion.fuente == fuente,
                                Particion.estado != "hecha").order_by(Particion.id)
    if solo_mini:
        q = q.where(Particion.mini.is_(True))
    particiones = [p for p in s.scalars(q) if p.id % fragmentos == fragmento]

    # Identificadores ya vistos en esta ejecución (misma publicación reencontrada en otra consulta)
    conocidos = set(s.scalars(select(OfertaCruda.id_fuente).where(OfertaCruda.id_ejecucion == id_ejecucion,
                                                                 OfertaCruda.fuente == nombre)))
    inicio = time.time()
    objetivo = objetivo_ofertas_corrida(cfg, ejec.parametros)
    cupo_fuente = int((ejec.parametros or {}).get("presupuesto_fuentes", {}).get(fuente) or 0)
    presupuesto_carreras = (ejec.parametros or {}).get("presupuesto_carreras") or {}
    cupos_fc = ((ejec.parametros or {}).get("presupuesto_fuente_carrera") or {}).get(fuente)
    if cupos_fc is None and cupo_fuente:
        cupos_fc = presupuesto_fuente_carrera({fuente: cupo_fuente}, cfg).get(fuente, {})
    cupos_fc = cupos_fc or {}

    def crudas_carrera(c: str) -> int:
        if relleno:
            return _contar_sin_autoflush(s, lambda: contar_crudas_carrera(s, id_ejecucion, c))
        return _contar_sin_autoflush(s, lambda: contar_crudas_fuente_carrera(s, id_ejecucion, fuente, c))

    if relleno:
        # Relleno: lo que otra fuente no alcanzó lo puede cubrir esta; sólo se respeta el cupo total por carrera
        cupo_fuente = 0
        cupos_fc = {c: int(v) for c, v in presupuesto_carreras.items()}

    resumen = {"fuente": nombre, "particiones": len(particiones), "hechas": 0, "ofertas": 0, "errores": 0, "bloqueada": False,
               "objetivo_corrida": objetivo or None, "cupo_fuente": cupo_fuente or None,
               "presupuesto_carreras": presupuesto_carreras or None}
    log.info("[%s] Fragmento %d/%d: %d consultas pendientes%s", nombre, fragmento + 1, fragmentos, len(particiones),
             f" (objetivo {objetivo} crudas, cupo fuente {cupo_fuente})" if objetivo else "")
    detenido_por_tope = False
    for p in particiones:
        asegurar_sesion_activa(s)
        cupo_carrera = int(cupos_fc.get(p.carrera) or 0)
        if solo_mini:
            cupo_carrera = 0
        if cupo_carrera and crudas_carrera(p.carrera) >= cupo_carrera:
            # La carrera ya llenó su cupo en esta fuente: la consulta no se hace (no es un error ni queda pendiente)
            p.estado = "omitida"
            p.error = None
            resumen["omitidas_por_cupo"] = resumen.get("omitidas_por_cupo", 0) + 1
            commit_extraccion(s)
            continue
        if objetivo and _contar_sin_autoflush(s, lambda: contar_crudas_ejecucion(s, id_ejecucion)) >= objetivo:
            log.info("[%s] Objetivo de corrida alcanzado (%d ofertas crudas)", nombre, objetivo)
            resumen["tope_alcanzado"] = True
            detenido_por_tope = True
            break
        if cupo_fuente and _contar_sin_autoflush(s, lambda: contar_crudas_fuente(s, id_ejecucion, fuente)) >= cupo_fuente:
            log.info("[%s] Cupo de fuente alcanzado (%d ofertas crudas)", nombre, cupo_fuente)
            resumen["cupo_fuente_alcanzado"] = True
            detenido_por_tope = True
            break
        if max_minutos and (time.time() - inicio) / 60 > max_minutos:
            log.info("[%s] Se alcanzó el tiempo máximo; lo pendiente queda para la próxima reanudación", nombre)
            break
        nombre_u, lugar, remoto = p.ubicacion.split("|")
        restante_global = (
            objetivo - _contar_sin_autoflush(s, lambda: contar_crudas_ejecucion(s, id_ejecucion))
        ) if objetivo else max_part
        restante_fuente = (
            cupo_fuente - _contar_sin_autoflush(s, lambda: contar_crudas_fuente(s, id_ejecucion, fuente))
        ) if cupo_fuente else max_part
        restante_carrera = (cupo_carrera - crudas_carrera(p.carrera)) if cupo_carrera else max_part
        max_res = max(1, min(max_part, restante_global, restante_fuente, restante_carrera))
        params = ejec.parametros or {}
        ne_raw = params.get("niveles_experiencia", cfg.get("niveles_experiencia"))
        permitidos = niveles_efectivos(normalizar_config_niveles(ne_raw))
        opciones: dict = {}
        if fuente == "linkedin":
            fe = linkedin_query_f_e(permitidos)
            if fe:
                opciones["linkedin_f_e"] = fe
            terminos_g = parsear_grupo_terminos(p.termino)
            opciones["linkedin_grupo"] = [
                {"termino": t, "carrera": p.carrera or ""} for t in terminos_g
            ]
            termino_busqueda = expresion_keywords_linkedin(terminos_g)
        else:
            termino_busqueda = p.termino
        c = Consulta(
            fuente=fuente,
            termino=termino_busqueda,
            ubicacion=lugar,
            nombre_ubicacion=nombre_u,
            carrera=p.carrera,
            remoto=bool(remoto),
            max_resultados=max_res,
            ventana_dias=ventana_dias_efectiva(ejec.parametros, cfg),
            opciones=opciones,
        )
        p.intentos += 1
        conocidos |= ids_crudas_ejecucion_fuente(s, id_ejecucion, nombre)
        try:
            commit_extraccion(s)
        except ERRORES_CONEXION_BD:
            con_reintento_conexion(s, lambda: commit_extraccion(s))
        liberar_conexion_para_espera(s)
        n = 0
        particion_bloqueada = False

        def _trabajo_particion() -> None:
            nonlocal n, detenido_por_tope, particion_bloqueada
            n = 0
            for o in extractor.extraer(c, lambda idf: idf in conocidos):
                asegurar_sesion_activa(s)
                if objetivo and _contar_sin_autoflush(s, lambda: contar_crudas_ejecucion(s, id_ejecucion)) >= objetivo:
                    detenido_por_tope = True
                    resumen["tope_alcanzado"] = True
                    break
                if cupo_fuente and _contar_sin_autoflush(s, lambda: contar_crudas_fuente(s, id_ejecucion, fuente)) >= cupo_fuente:
                    detenido_por_tope = True
                    resumen["cupo_fuente_alcanzado"] = True
                    break
                if cupo_carrera and crudas_carrera(p.carrera) >= cupo_carrera:
                    resumen["cupo_carrera_alcanzado"] = True
                    break
                if o.id_fuente in conocidos:
                    p.omitidas = (p.omitidas or 0) + 1
                    continue
                ubicacion_cruda = (o.ubicacion or "").strip() or nombre_u
                if insertar_cruda(
                    s,
                    id_ejecucion=id_ejecucion,
                    fuente=o.fuente,
                    id_fuente=o.id_fuente,
                    termino=o.termino_busqueda or p.termino,
                    carrera_termino=o.carrera_busqueda or p.carrera,
                    ubicacion=ubicacion_cruda,
                    datos=o.a_dict(),
                ):
                    conocidos.add(o.id_fuente)
                    n += 1
                    if n % 25 == 0:
                        commit_extraccion(s)
                else:
                    conocidos.add(o.id_fuente)
            p.estado = "hecha"
            p.error = None
            p.ofertas += n
            p.omitidas = (p.omitidas or 0) + int(c.opciones.get("stats", {}).get("omitidas", 0))
            resumen["ofertas"] += n
            commit_extraccion(s)
            log.info("[%s] '%s' en %s: %d ofertas nuevas", nombre, p.termino, nombre_u, n)

        try:
            con_reintento_conexion(s, _trabajo_particion)
            if p.estado == "hecha":
                resumen["hechas"] += 1
        except FuenteBloqueada as e:
            asegurar_sesion_activa(s)
            p.estado = "error"
            p.error = explicar_error(fuente, e)
            resumen["bloqueada"] = True
            particion_bloqueada = True
            resumen["errores"] += 1
            p.ofertas += n
            resumen["ofertas"] += n
            try:
                commit_extraccion(s)
            except ERRORES_CONEXION_BD:
                con_reintento_conexion(s, lambda: commit_extraccion(s))
            log.warning("[%s] %s", nombre, p.error)
        except ERRORES_CONEXION_BD:
            asegurar_sesion_activa(s)
            p.estado = "error"
            p.error = (
                "La conexión con la base de datos se cortó al extraer esta consulta. "
                "Se reintentó sin recuperar la partición completa; reanude la corrida más tarde."
            )
            resumen["errores"] += 1
            p.ofertas += n
            resumen["ofertas"] += n
            try:
                con_reintento_conexion(s, lambda: commit_extraccion(s))
            except ERRORES_CONEXION_BD:
                recuperar_sesion_db(s)
            log.warning("[%s] '%s' en %s: %s", nombre, p.termino, nombre_u, p.error)
        except Exception as e:  # noqa: BLE001 - una consulta fallida no detiene las demás
            if es_error_conexion_bd(e):
                asegurar_sesion_activa(s)
                try:
                    con_reintento_conexion(s, _trabajo_particion)
                except ERRORES_CONEXION_BD:
                    p.estado = "error"
                    p.error = explicar_error(fuente, e)
                    resumen["errores"] += 1
                    con_reintento_conexion(s, lambda: commit_extraccion(s))
                    log.warning("[%s] '%s' en %s: %s", nombre, p.termino, nombre_u, p.error)
            else:
                asegurar_sesion_activa(s)
                p.estado = "error"
                p.error = explicar_error(fuente, e)
                resumen["errores"] += 1
                log.warning("[%s] '%s' en %s: %s", nombre, p.termino, nombre_u, p.error)
                p.ofertas += n
                resumen["ofertas"] += n
                try:
                    con_reintento_conexion(s, lambda: commit_extraccion(s))
                except ERRORES_CONEXION_BD:
                    con_reintento_conexion(s, lambda: commit_extraccion(s))
        if detenido_por_tope:
            log.info("[%s] Objetivo de corrida alcanzado (%d ofertas crudas)", nombre, objetivo)
            break
        if resumen["bloqueada"]:
            agresiva = bool((ejec.parametros or {}).get("extraccion_agresiva") or (ejec.parametros or {}).get("extemporanea"))
            if agresiva:
                log.warning("[%s] Consulta bloqueada; se continúa con las siguientes (modo extemporánea)", nombre)
                resumen["bloqueada"] = False
                continue
            log.warning("[%s] Se detiene este fragmento para no insistir; se puede reanudar más tarde", nombre)
            break
    if resumen.get("cupo_fuente_alcanzado") or resumen.get("tope_alcanzado"):
        omitidas_frag = 0
        for p in particiones:
            if p.estado == "pendiente":
                p.estado = "omitida"
                p.error = None
                omitidas_frag += 1
        if omitidas_frag:
            resumen["omitidas_por_cupo"] = resumen.get("omitidas_por_cupo", 0) + omitidas_frag
            commit_extraccion(s)
            log.info("[%s] %d consultas marcadas omitidas (cupo u objetivo de extracción alcanzado)", nombre, omitidas_frag)
    return resumen


def _contar_sin_autoflush(s: Session, fn):
    with s.no_autoflush:
        return fn()


# ---------------------------------------------------------------------------
# 3. Consolidar
# ---------------------------------------------------------------------------
def total_corte(s: Session, semestre: str, corte: str) -> int:
    return (
        s.scalar(
            select(func.count()).select_from(Oferta).where(
                Oferta.semestre == semestre,
                Oferta.corte == corte,
                oferta_incluida_en_resultados(),
            )
        )
        or 0
    )


def ajustar_proporciones_corrida(s: Session, id_ejecucion: str) -> Ejecucion:
    """Solo re-calcula el ajuste ±pp sobre ofertas ya guardadas (sin extracción ni reprocesar)."""
    cfg = leer_config(s)
    ejec = s.get(Ejecucion, id_ejecucion)
    if ejec is None:
        raise ValueError(f"No existe la ejecución {id_ejecucion}")
    aplicar_tras_consolidar(s, ejec, cfg)
    finalizar(s, ejec, proc=None)
    s.commit()
    return ejec


def cerrar_corrida_workflow(
    s: Session,
    id_ejecucion: str,
    mensaje: str,
    *,
    conclusion_github: str | None = None,
) -> Ejecucion:
    """Cierra en BD una corrida cuyo workflow de GitHub falló o se interrumpió."""
    from observatorio.corridas_cierre import cerrar_ejecucion_error

    ejec = s.get(Ejecucion, id_ejecucion)
    if ejec is None:
        raise ValueError(f"No existe la ejecución {id_ejecucion}")
    if cerrar_ejecucion_error(s, ejec, mensaje, conclusion_github=conclusion_github):
        s.commit()
    return ejec


def _procesar_con_reintento(s: Session, ejec: Ejecucion, cfg: dict, intentos: int = 3) -> "Procesador":
    """Procesa las crudas; si se cae la conexión con la BD (Neon cierra el SSL), reconecta y sigue.

    Cada bloque se confirma al terminar, así que un reintento retoma desde el bloque que se perdió.
    """
    from observatorio.db.crudas import ERRORES_CONEXION_BD, esperar_backoff_reintento, recuperar_sesion_db
    from observatorio.pipeline.procesar import Procesador

    proc = Procesador(s, ejec, cfg)
    ultimo: BaseException | None = None
    for i in range(intentos):
        asegurar_sesion_activa(s)
        try:
            proc.procesar_pendientes()
            return proc
        except IntegrityError as e:
            ultimo = e
        except ERRORES_CONEXION_BD as e:
            ultimo = e
        except Exception as e:  # noqa: BLE001
            if es_error_conexion_bd(e) or isinstance(e, IntegrityError):
                ultimo = e
            else:
                raise
        recuperar_sesion_db(s)
        try:
            s.refresh(ejec)
        except Exception:  # noqa: BLE001
            pass
        if i == intentos - 1:
            raise ultimo  # type: ignore[misc]
        log.warning(
            "Se perdió la conexión con la base al procesar (intento %d/%d); se reintenta: %s",
            i + 1,
            intentos,
            str(ultimo).splitlines()[0][:200],
        )
        esperar_backoff_reintento(i)
        proc = Procesador(s, ejec, cfg)
    return proc


def _ronda_extra_cupos_guardadas(s: Session, ejec: Ejecucion, cfg: dict) -> bool:
    """Extracción adicional enfocada en celdas fuente×carrera con guardadas bajo meta."""
    extra_cfg = cfg.get("ronda_extra_cupos") or {}
    if not extra_cfg.get("habilitada", True) or ejec.modo != "completa":
        return False
    params = ejec.parametros or {}
    _, _, presu_guardadas_fc = presupuestos_guardadas(params, cfg)
    faltan = deficits_guardadas(s, ejec.id_ejecucion, presu_guardadas_fc)
    if not faltan:
        return False
    rondas_hechas = int(params.get("rondas_extra_cupos", 0))
    max_rondas = int(extra_cfg.get("max_rondas", 2))
    if rondas_hechas >= max_rondas:
        return False
    consultas = int(extra_cfg.get("consultas_por_celda", 8))
    max_min = float(extra_cfg.get("max_minutos_fuente", 60))
    por_fuente: dict[str, set[str]] = {}
    for fuente, carrera, _meta, _hecho in faltan:
        por_fuente.setdefault(fuente, set()).add(carrera)
    fuentes = ordenar_fuentes(list(por_fuente))
    terminos = list(
        s.scalars(select(TerminoBusqueda).where(TerminoBusqueda.activo.is_(True), TerminoBusqueda.tipo == "principal"))
    )
    n_part = crear_particiones(
        s,
        ejec,
        fuentes,
        terminos,
        cfg["ubicaciones"],
        cfg,
        mini=False,
        extra_por_carrera=consultas,
        carreras=set().union(*por_fuente.values()),
        ronda_cupo_extra=True,
    )
    if n_part <= 0:
        return False
    log.info(
        "Ronda extra cupos (%d/%d): %d consultas nuevas para %d celdas con déficit de guardadas",
        rondas_hechas + 1,
        max_rondas,
        n_part,
        len(faltan),
    )
    ejec.fase = "extra_cupos"
    ejec.parametros = {**params, "rondas_extra_cupos": rondas_hechas + 1}
    s.commit()
    for f in fuentes:
        try:
            extraer(s, ejec.id_ejecucion, f, max_minutos=max_min)
        except Exception as e:  # noqa: BLE001
            log.warning("Ronda extra cupos en %s falló: %s", f, e)
            asegurar_sesion_activa(s)
    ejec.fase = "procesando"
    s.commit()
    return True


def consolidar(s: Session, id_ejecucion: str, permitir_mini: bool = True) -> Ejecucion:
    from observatorio.pipeline.procesar import ResultadoProceso
    from observatorio.recorte_meta_corrida import aplicar_recorte_meta_corrida

    ejec = s.get(Ejecucion, id_ejecucion)
    if ejec is None:
        raise ValueError(f"No existe la ejecución {id_ejecucion}")
    cfg = cfg_efectiva(leer_config(s), ejec.parametros)
    ejec.fase = "procesando"
    ejec.duplicados_proceso = 0
    ejec.no_relevantes = 0
    commit_extraccion(s)
    acumulado = ResultadoProceso()
    try:

        def _sumar_proc(proc: "Procesador") -> "Procesador":
            acumulado.sumar(proc.total)
            return proc

        proc = _sumar_proc(_procesar_con_reintento(s, ejec, cfg))

        # Mini corrida automática si no se llegó a la meta
        mini_cfg = cfg.get("mini_corrida") or {}
        total = total_corte(s, ejec.semestre, ejec.corte)
        objetivo = objetivo_ofertas_corrida(cfg, ejec.parametros)
        crudas = contar_crudas_ejecucion(s, id_ejecucion)
        puede_mini = objetivo <= 0 or crudas >= objetivo
        if permitir_mini and puede_mini and ejec.modo == "completa" and mini_cfg.get("habilitada") and not ejec.mini_corrida \
                and total < (ejec.meta_ofertas or 0):
            log.info("Hay %d ofertas relevantes en el corte (meta %s): se inicia la mini corrida con términos ampliados",
                     total, ejec.meta_ofertas)
            ejec.mini_corrida = True
            ejec.fase = "mini_corrida"
            terminos = list(
                s.scalars(
                    select(TerminoBusqueda).where(TerminoBusqueda.activo.is_(True), TerminoBusqueda.tipo == "ampliado")
                )
            )
            terminos = filtrar_terminos_por_carrera(terminos, carreras_permitidas(ejec.parametros))
            fuentes = fuentes_para_corrida(cfg, mini_cfg.get("fuentes", ["linkedin", "indeed", "computrabajo"]))
            crear_particiones(s, ejec, fuentes, terminos, cfg["ubicaciones"], cfg, mini=True)
            ejec.terminos_usados = sorted(set(ejec.terminos_usados or []) | {f"{t.carrera}: {t.termino} (ampliado)" for t in terminos})
            s.commit()
            presupuesto = float(mini_cfg.get("max_minutos", 240))
            t0 = time.time()
            for f in fuentes:
                restante = presupuesto - (time.time() - t0) / 60
                if restante <= 1:
                    break
                try:
                    extraer(s, id_ejecucion, f, max_minutos=restante / max(1, len(fuentes) - fuentes.index(f)), solo_mini=True)
                except Exception as e:  # noqa: BLE001
                    log.warning("Mini corrida en %s falló: %s", f, e)
                    asegurar_sesion_activa(s)
            ejec.fase = "procesando"
            s.commit()
            proc = _sumar_proc(_procesar_con_reintento(s, ejec, cfg))

        extra_cfg = cfg.get("ronda_extra_cupos") or {}
        if extra_cfg.get("habilitada", True):
            while _ronda_extra_cupos_guardadas(s, ejec, cfg):
                proc = _sumar_proc(_procesar_con_reintento(s, ejec, cfg))

        proc.total = acumulado
        proc.guardar_no_catalogados()
        aplicar_tras_consolidar(s, ejec, cfg)
        aplicar_recorte_meta_corrida(s, ejec)
        from observatorio.agregados import refrescar_agregados_corte
        from observatorio.cache_respuesta import invalidar_caches_analitica

        invalidar_caches_analitica()
        refrescar_agregados_corte(s, ejec.semestre, ejec.corte)
        finalizar(s, ejec, proc)
        cc = cfg.get("cursos") or {}
        if cc.get("activo", True):
            try:
                with s.begin_nested():
                    extraer_cursos_corrida(s, id_ejecucion)
            except Exception as e:  # noqa: BLE001
                log.warning("Cursos tras consolidar falló (%s): %s", id_ejecucion, e)
                asegurar_sesion_activa(s)
        s.commit()
        return ejec
    except Exception as e:
        tb = traceback.format_exc()
        log.error("Consolidación falló para %s:\n%s", id_ejecucion, tb)
        asegurar_sesion_activa(s)
        ejec = s.get(Ejecucion, id_ejecucion)
        mensaje = f"Consolidación interrumpida: {explicar_error('consolidar', e)}"
        if ejec is not None:
            detalle = list(ejec.errores_detalle or [])
            bloque = f"{mensaje}\n--- traceback ---\n{tb}"
            if bloque not in detalle:
                detalle.append(bloque)
            ejec.errores_detalle = detalle
            ejec.errores = "\n".join(detalle)
            s.flush()
        cerrar_corrida_workflow(
            s,
            id_ejecucion,
            mensaje,
            conclusion_github="failure",
        )
        raise


def finalizar(s: Session, ejec: Ejecucion, proc=None) -> None:
    parts = list(s.scalars(select(Particion).where(Particion.id_ejecucion == ejec.id_ejecucion)))
    crudas = s.scalar(select(func.count()).select_from(OfertaCruda).where(OfertaCruda.id_ejecucion == ejec.id_ejecucion)) or 0
    objetivo_extraccion = objetivo_ofertas_corrida(leer_config(s), ejec.parametros)
    if objetivo_extraccion > 0 and crudas >= objetivo_extraccion:
        # Se llegó al objetivo: las consultas que no hicieron falta no son trabajo pendiente ni un error
        for p in parts:
            if p.estado == "pendiente":
                p.estado = "omitida"
                p.error = None
    omitidas = sum(p.omitidas or 0 for p in parts)
    ejec.ofertas_encontradas = crudas + omitidas
    t = proc.total if proc else None
    if t is not None:
        ejec.duplicados_proceso = (ejec.duplicados_proceso or 0) + t.duplicados
        ejec.no_relevantes = (ejec.no_relevantes or 0) + t.no_relevantes
        previo = ejec.uso_llm or {}
        ejec.uso_llm = {
            **previo,
            "modo": "reglas_deterministas",
            "dudosas_respaldo": previo.get("dudosas_respaldo", 0) + t.por_respaldo,
            "excedente_cupo": previo.get("excedente_cupo", 0) + t.excedente_cupo,
            "sin_valor_formativo": previo.get("sin_valor_formativo", 0) + t.sin_valor_formativo,
            "no_relevantes_clasificacion": previo.get("no_relevantes_clasificacion", 0) + t.no_relevantes_clasificacion,
            "fuera_de_colombia": previo.get("fuera_de_colombia", 0) + t.fuera_de_colombia,
            "fuera_de_capital": previo.get("fuera_de_capital", 0) + t.fuera_de_capital,
            "fuera_de_ventana": previo.get("fuera_de_ventana", 0) + t.fuera_de_ventana,
            "filtradas_tipo": previo.get("filtradas_tipo", 0) + t.filtradas_tipo,
            "filtradas_nivel": previo.get("filtradas_nivel", 0) + t.filtradas_nivel,
            "sin_cargo": previo.get("sin_cargo", 0) + t.sin_cargo,
            "limpieza_fallida": previo.get("limpieza_fallida", 0) + t.limpieza_fallida,
        }
    ejec.duplicados_eliminados = ejec.duplicados_proceso or 0
    ejec.parametros = {**(ejec.parametros or {}), "omitidas_extraccion": omitidas}
    guardadas = list(
        s.scalars(
            select(Oferta).where(
                Oferta.id_ejecucion == ejec.id_ejecucion,
                oferta_incluida_en_resultados(),
            )
        )
    )
    ejec.ofertas_guardadas = len(guardadas)
    ejec.ofertas_relevantes = len(guardadas)
    por_fuente: dict[str, dict] = {}
    for p in parts:
        n = NOMBRES_FUENTE.get(p.fuente, p.fuente)
        d = por_fuente.setdefault(n, {"encontradas": 0, "guardadas": 0, "consultas": 0, "consultas_con_error": 0})
        d["encontradas"] += (p.ofertas or 0) + (p.omitidas or 0)
        if p.estado == "omitida":
            d["consultas_omitidas_cupo"] = d.get("consultas_omitidas_cupo", 0) + 1
            continue
        d["consultas"] += 1
        d["consultas_con_error"] += 1 if p.estado == "error" else 0
    for o in guardadas:
        por_fuente.setdefault(o.fuente, {"encontradas": 0, "guardadas": 0, "consultas": 0, "consultas_con_error": 0})["guardadas"] += 1
    hechas_por_fuente = Counter(NOMBRES_FUENTE.get(p.fuente, p.fuente) for p in parts if p.estado == "hecha" and (p.intentos or 0) > 0)
    ejec.conteo_por_fuente = por_fuente
    por_carrera: Counter = Counter()
    for o in guardadas:
        cp = (o.carrera_principal or "").strip()
        if cp:
            por_carrera[cp] += 1
    ejec.conteo_por_carrera = dict(por_carrera)
    ejec.total_corte = total_corte(s, ejec.semestre, ejec.corte)

    errores = []
    for p in parts:
        if p.error and p.error not in errores:
            errores.append(p.error)
    for nombre, d in por_fuente.items():
        if hechas_por_fuente.get(nombre) and d["encontradas"] == 0 and d["consultas_con_error"] == 0:
            errores.append(
                f"{nombre} no devolvió ofertas en ninguna consulta. Puede ser un bloqueo silencioso de la fuente o un cambio en la página."
            )
    omitidas_cupo = sum(1 for p in parts if p.estado == "omitida")
    if omitidas_cupo:
        errores.append(
            f"{omitidas_cupo} consultas se omitieron porque el cupo de extracción (por fuente o fuente×carrera) "
            "o el objetivo de crudas ya se alcanzó; no hace falta reanudarlas por ese motivo."
        )
    pendientes = sum(1 for p in parts if p.estado == "pendiente")
    if pendientes:
        errores.append(f"Quedaron {pendientes} consultas sin hacer (tiempo agotado, fuente bloqueada o error). "
                       f"Puede reanudar la corrida con el mismo id: {ejec.id_ejecucion}.")
    objetivo = objetivo_ofertas_corrida(leer_config(s), ejec.parametros)
    if objetivo > 0 and crudas >= objetivo:
        pass  # parada esperada por objetivo de extracción
    metas_pc = (ejec.parametros or {}).get("meta_por_carrera")
    if metas_pc and ejec.modo == "completa":
        faltas = [
            f"{car}: {por_carrera.get(car, 0)}/{int(meta_c)}"
            for car, meta_c in metas_pc.items()
            if por_carrera.get(car, 0) < int(meta_c)
        ]
        if faltas:
            errores.append(
                "Esta ejecución no alcanzó la meta por carrera (incluidas nuevas): " + "; ".join(faltas)
            )
    elif ejec.total_corte < (ejec.meta_ofertas or 0) and ejec.modo == "completa" and crudas < objetivo:
        errores.append(f"El corte tiene {ejec.total_corte} ofertas relevantes; no alcanzó la meta de {ejec.meta_ofertas}.")
    presu_f = (ejec.parametros or {}).get("presupuesto_fuentes") or {}
    presu_fc = (ejec.parametros or {}).get("presupuesto_fuente_carrera") or {}
    fuentes_ord = ordenar_fuentes([k for k in presu_f])
    logro_fuentes = {NOMBRES_FUENTE.get(f, f): contar_crudas_fuente(s, ejec.id_ejecucion, f) for f in fuentes_ord}
    logro_carreras = {
        c: contar_crudas_carrera(s, ejec.id_ejecucion, c) for c in (ejec.parametros or {}).get("presupuesto_carreras", {})
    }
    logro_fuente_carrera = {
        NOMBRES_FUENTE.get(f, f): {
            carrera: contar_crudas_fuente_carrera(s, ejec.id_ejecucion, f, carrera)
            for carrera, _ in (presu_fc.get(f) or {}).items()
        }
        for f in fuentes_ord
    }
    errores_fc = []
    for f in fuentes_ord:
        nom = NOMBRES_FUENTE.get(f, f)
        for carrera, meta in (presu_fc.get(f) or {}).items():
            hecho = logro_fuente_carrera.get(nom, {}).get(carrera, 0)
            if meta and hecho < int(meta):
                errores_fc.append(f"{nom} · {carrera}: meta {meta} crudas, logrado {hecho}")
    if errores_fc:
        errores.append("Cupos de extracción (crudas) fuente×carrera sin alcanzar: " + "; ".join(errores_fc[:12]))
    _, _, presu_guardadas_fc = presupuestos_guardadas(ejec.parametros or {}, leer_config(s))
    logro_g_fc = logro_guardadas(s, ejec.id_ejecucion, presu_guardadas_fc)
    errores_guardadas: list[str] = []
    for f in fuentes_ord:
        nom = NOMBRES_FUENTE.get(f, f)
        for carrera, meta in (presu_guardadas_fc.get(f) or {}).items():
            hecho = logro_g_fc.get(nom, {}).get(carrera, 0)
            meta_i = int(meta or 0)
            if meta_i > 0 and hecho < meta_i:
                errores_guardadas.append(f"{nom} · {carrera}: meta {meta_i} guardadas, logrado {hecho}")
    if errores_guardadas:
        errores.append("Cupos finales (guardadas) fuente×carrera sin alcanzar: " + "; ".join(errores_guardadas[:20]))
    rendimiento = estimar_rendimiento_fc(s, ejec.id_ejecucion, presu_guardadas_fc)
    factor = float((ejec.parametros or {}).get("factor_extraccion_crudas", 1.4))
    factor_nuevo = ajustar_factor_extraccion(rendimiento, factor, presu_guardadas_fc, logro_g_fc)
    ejec.parametros = {
        **(ejec.parametros or {}),
        "factor_extraccion_crudas": factor_nuevo,
        "rendimiento_guardadas_fc": rendimiento,
        "logro_extraccion": {
            "objetivo": objetivo_ofertas_corrida(leer_config(s), ejec.parametros),
            "por_fuente": logro_fuentes,
            "por_carrera": logro_carreras,
            "por_fuente_carrera": logro_fuente_carrera,
            "presupuesto_fuente_carrera": presu_fc,
        },
        "logro_guardadas": {
            "por_fuente_carrera": logro_g_fc,
            "presupuesto_fuente_carrera": presu_guardadas_fc,
        },
    }
    ejec.errores_detalle = errores
    ejec.errores = "\n".join(errores) or None
    ejec.fin = ahora()
    ejec.duracion_segundos = int((ejec.fin - (ejec.inicio or ejec.fin)).total_seconds())
    con_error = sum(1 for p in parts if p.estado == "error")
    if ejec.ofertas_guardadas and (pendientes or con_error):
        ejec.estado = "incompleta"
    elif parts and con_error == len(parts) and not ejec.ofertas_guardadas:
        ejec.estado = "fallida"
    elif pendientes or con_error:
        ejec.estado = "incompleta"
    else:
        ejec.estado = "completada"
    ejec.fase = "terminada"
    if ejec.estado in ("completada", "incompleta") and ejec.fase == "terminada":
        from observatorio.cache_respuesta import invalidar_caches_analitica

        invalidar_caches_analitica()


# ---------------------------------------------------------------------------
# Cursos (RF-19)
# ---------------------------------------------------------------------------
def extraer_cursos_corrida(s: Session, id_ejecucion: str, terminos: list[str] | None = None, max_por_termino: int | None = None) -> dict:
    from observatorio.cursos_demanda import (
        calcular_puntaje_recomendacion,
        coincidencia_habilidad,
        indice_demanda,
        normalizar_senales_plataforma,
        serializar_demanda_carreras,
        terminos_para_busqueda_cursos,
    )
    from observatorio.scraper.cursos import extraer_cursos

    cfg = leer_config(s)
    ejec = s.get(Ejecucion, id_ejecucion)
    if ejec is None:
        raise ValueError(f"No existe la ejecución {id_ejecucion}")
    cc = cfg.get("cursos") or {}
    if not cc.get("activo", True):
        return {"cursos": 0, "errores": ["Módulo de cursos desactivado"]}

    demanda_list = terminos_para_busqueda_cursos(s, ejec.semestre, ejec.corte, cfg)
    idx = indice_demanda(demanda_list)
    consultas = terminos if terminos else [d.consulta for d in demanda_list]
    consultas = list(dict.fromkeys(c.strip() for c in consultas if c and c.strip()))

    cursos, errores = extraer_cursos(
        cc.get("plataformas", []),
        consultas,
        max_por_termino or int(cc.get("max_por_termino", 15)),
    )
    peso = float(cc.get("peso_demanda_puntaje", 0.65))
    normalizar_senales_plataforma(cursos)

    s.execute(delete(Curso).where(Curso.id_ejecucion == id_ejecucion))
    s.flush()

    vistos: set[tuple[str, str]] = set()
    n = 0
    for c in cursos:
        url = c.get("url")
        plataforma = (c.get("plataforma") or "").strip()
        if not url:
            continue
        clave = (plataforma.lower(), url)
        if clave in vistos:
            continue
        vistos.add(clave)
        dem = coincidencia_habilidad(c.get("termino", ""), c.get("termino", ""), idx)
        dem_pct = dem.pct if dem else 0.0
        puntaje = calcular_puntaje_recomendacion(dem_pct, float(c.get("_senal_plat", 0)), peso)
        s.add(
            Curso(
                id_ejecucion=id_ejecucion,
                semestre=ejec.semestre,
                corte=ejec.corte,
                fecha_extraccion=date.today(),
                habilidad_demanda=dem.habilidad if dem else c.get("termino"),
                demanda_ofertas=dem.ofertas if dem else None,
                demanda_pct=dem.pct if dem else None,
                demanda_carreras=serializar_demanda_carreras(dem.por_carrera) if dem and dem.por_carrera else None,
                puntaje_recomendacion=puntaje,
                termino=c.get("termino"),
                plataforma=c.get("plataforma"),
                titulo=c.get("titulo", ""),
                url=url,
                organizacion=c.get("organizacion"),
                nivel=c.get("nivel"),
                tipo=c.get("tipo"),
                calificacion=c.get("calificacion"),
                num_calificaciones=c.get("num_calificaciones"),
                inscritos_recientes=c.get("inscritos_recientes"),
                posicion=c.get("posicion"),
            )
        )
        n += 1
    meta = {
        "consultas": consultas,
        "habilidades_demanda": [{"habilidad": d.habilidad, "ofertas": d.ofertas, "pct": d.pct} for d in demanda_list],
    }
    params = dict(ejec.parametros or {})
    params["cursos_demanda"] = meta
    ejec.parametros = params
    if errores:
        det = list(ejec.errores_detalle or [])
        for msg in errores:
            if msg not in det:
                det.append(msg)
        ejec.errores_detalle = det
        ejec.errores = "\n".join(det)
    s.commit()
    return {"cursos": n, "errores": errores, "terminos_busqueda": consultas}


# ---------------------------------------------------------------------------
# Corrida completa en un solo proceso (CLI local y worker de servidor)
# ---------------------------------------------------------------------------
def extraer_secuencial(
    s: Session,
    id_ejecucion: str,
    max_minutos: float | None = None,
    fuentes_filtradas: list[str] | None = None,
) -> list[dict]:
    """Extracción local: fuente por fuente con reparto proporcional de tiempo (sin relleno entre fuentes)."""
    cfg = leer_config(s)
    ejec = s.get(Ejecucion, id_ejecucion)
    if ejec is None:
        raise ValueError(f"No existe la ejecución {id_ejecucion}")
    fuentes = ordenar_fuentes(
        [f for (f,) in s.execute(select(Particion.fuente).where(Particion.id_ejecucion == id_ejecucion).distinct())]
    )
    if fuentes_filtradas:
        permitidas = {x.strip().lower() for x in fuentes_filtradas if x.strip()}
        fuentes = [f for f in fuentes if f in permitidas]
    objetivo = objetivo_ofertas_corrida(cfg, ejec.parametros)
    presupuesto = (ejec.parametros or {}).get("presupuesto_fuentes") or {}
    minutos_map = minutos_por_fuente(max_minutos, objetivo, presupuesto, fuentes)
    resumenes: list[dict] = []
    for f in fuentes:
        if objetivo and contar_crudas_ejecucion(s, id_ejecucion) >= objetivo:
            log.info("Objetivo de corrida alcanzado antes de %s", f)
            break
        presupuesto_f = minutos_map.get(f, max_minutos)
        resumenes.extend(extraer_fuente(s, id_ejecucion, f, max_minutos=presupuesto_f))
    return resumenes


def correr_completa(s: Session, semestre: str, corte: str, id_ejecucion: str | None = None, ejecutado_por: str | None = None,
                    modo: str = "completa", fuentes: list[str] | None = None, limite_terminos: int | None = None,
                    limite_ubicaciones: int | None = None, max_por_particion: int | None = None,
                    cursos: bool = True, ejecutor: str = "local", paralelo: bool = True,
                    carreras_override: list[str] | None = None, ventana_dias_override: int | None = None,
                    meta_guardadas_override: int | None = None,
                    meta_por_carrera_override: dict[str, int] | None = None,
                    extemporanea: bool = False) -> Ejecucion:
    """Prepara, extrae todas las fuentes (LinkedIn primero; hebras solo entre fragmentos de una fuente) y consolida."""
    from observatorio.db.sesion import fabrica_sesiones

    ejec = preparar(
        s,
        semestre,
        corte,
        id_ejecucion,
        ejecutado_por,
        modo,
        fuentes,
        limite_terminos,
        limite_ubicaciones,
        max_por_particion,
        ejecutor=ejecutor,
        carreras_override=carreras_override,
        ventana_dias_override=ventana_dias_override,
        meta_guardadas_override=meta_guardadas_override,
        meta_por_carrera_override=meta_por_carrera_override,
        extemporanea=extemporanea,
    )
    ejec.fase = "extrayendo"
    s.commit()
    idx = ejec.id_ejecucion
    lista = ordenar_fuentes(
        [f for (f,) in s.execute(select(Particion.fuente).where(Particion.id_ejecucion == idx).distinct())]
    )
    url = str(s.get_bind().url.render_as_string(hide_password=False))

    def una_fuente(f: str) -> dict:
        with fabrica_sesiones(url)() as s2:
            try:
                cfg_f = leer_config(s2)["fuentes"].get(f, {})
                fragmentos = max(1, int(cfg_f.get("fragmentos", 1)))
                acum = {"fuente": NOMBRES_FUENTE[f], "particiones": 0, "hechas": 0, "ofertas": 0, "errores": 0}
                for frag in range(fragmentos):
                    r = extraer(s2, idx, f, frag, fragmentos)
                    for k in ("particiones", "hechas", "ofertas", "errores"):
                        acum[k] += r.get(k, 0)
                    if r.get("tope_alcanzado") or r.get("cupo_fuente_alcanzado") or r.get("bloqueada"):
                        acum.update({k: r[k] for k in ("tope_alcanzado", "cupo_fuente_alcanzado", "bloqueada") if k in r})
                        break
                return acum
            except Exception as e:  # noqa: BLE001 - cada fuente es independiente (RF-16)
                log.error("[%s] falló: %s", f, e)
                return {"fuente": f, "error": explicar_error(f, e)}

    if paralelo and len(lista) > 1:
        resumenes = []
        for f in lista:
            if objetivo_ofertas_corrida(leer_config(s), ejec.parametros) and contar_crudas_ejecucion(s, idx) >= objetivo_ofertas_corrida(
                    leer_config(s), ejec.parametros):
                break
            resumenes.append(una_fuente(f))
            s.expire_all()
    else:
        resumenes = []
        for f in lista:
            resumenes.append(una_fuente(f))
            s.expire_all()
            if objetivo_ofertas_corrida(leer_config(s), ejec.parametros) and contar_crudas_ejecucion(s, idx) >= objetivo_ofertas_corrida(
                    leer_config(s), ejec.parametros):
                break
    for r in resumenes:
        log.info("Resumen extracción: %s", r)
    s.expire_all()
    return consolidar(s, idx, permitir_mini=(modo == "completa"))
