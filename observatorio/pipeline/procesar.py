"""Procesamiento de ofertas crudas: limpieza, duplicados, clasificación,
detección de softwares, idiomas/habilidades y guardado (RF-05..RF-08, RF-17, RF-18)."""
from __future__ import annotations

import logging
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from observatorio.db.crudas import (
    ERRORES_CONEXION_BD,
    asegurar_sesion_activa,
    commit_extraccion,
    con_reintento_conexion,
    es_error_conexion_bd,
    esperar_backoff_reintento,
    recuperar_sesion_db,
)

from observatorio.db.modelos import Ejecucion, NoCatalogado, Oferta, OfertaCruda, OfertaHabilidad, OfertaIdioma, OfertaSoftware, ahora
from observatorio.pipeline.clasificacion import ClasificadorReglas, Clasificacion
from observatorio.pipeline.dedup import (
    ancla_fuente,
    deduplicar,
    es_misma_publicacion,
    es_misma_publicacion_guardada,
    otra_publicacion_misma_ancla,
    oferta_como_dict_publicacion,
    sufijo_id_publicacion_distinta,
)
from observatorio.pipeline.detector_habilidades_idiomas import DetectorHabilidadesIdiomas
from observatorio.pipeline.limpieza import id_oferta, normalizar_cruda
from observatorio.pipeline.no_catalogados import contar_no_catalogados
from observatorio.pipeline.software import DetectorSoftware
from observatorio.pipeline.valor_formativo import oferta_tiene_valor_formativo, tiene_descripcion_util
from observatorio.texto import normalizar_clave
from observatorio.capitales import es_capital_departamental
from observatorio.cupos_guardadas import ControlCuposGuardadas, presupuestos_guardadas
from observatorio.overrides_corrida import carreras_permitidas, ventana_dias_efectiva
from observatorio.pipeline.nivel_experiencia import nivel_permitido, niveles_efectivos
from observatorio.pipeline.sector import construir_mapa_sector_por_empresa, inferir_sector_empresa, sector_desde_fuente
from observatorio.texto import es_colombia, normalizar_clave

log = logging.getLogger("observatorio.procesar")

def _tamano_bloque_crudas() -> int:
    try:
        return max(50, int(os.getenv("OBSERVATORIO_TAMANO_BLOQUE_CRUDAS", "400")))
    except ValueError:
        return 400


TAMANO_BLOQUE = _tamano_bloque_crudas()
REINTENTOS_BLOQUE = 3


@dataclass
class ResultadoProceso:
    crudas: int = 0
    fuera_de_colombia: int = 0
    fuera_de_capital: int = 0
    fuera_de_ventana: int = 0
    filtradas_tipo: int = 0
    filtradas_nivel: int = 0
    duplicados: int = 0
    actualizadas: int = 0
    no_relevantes: int = 0
    guardadas: int = 0
    por_respaldo: int = 0
    excedente_cupo: int = 0
    sin_cargo: int = 0
    limpieza_fallida: int = 0
    no_relevantes_clasificacion: int = 0
    sin_valor_formativo: int = 0
    no_catalogados: Counter = field(default_factory=Counter)
    originales_nc: dict = field(default_factory=dict)
    ejemplo_nc: dict = field(default_factory=dict)

    def sumar(self, otro: "ResultadoProceso") -> None:
        for k in (
            "crudas",
            "fuera_de_colombia",
            "fuera_de_capital",
            "fuera_de_ventana",
            "filtradas_tipo",
            "filtradas_nivel",
            "duplicados",
            "actualizadas",
            "no_relevantes",
            "guardadas",
            "por_respaldo",
            "excedente_cupo",
            "sin_cargo",
            "limpieza_fallida",
            "no_relevantes_clasificacion",
            "sin_valor_formativo",
        ):
            setattr(self, k, getattr(self, k) + getattr(otro, k))

    def contabilizadas(self) -> int:
        return (
            self.guardadas
            + self.duplicados
            + self.no_relevantes
            + self.fuera_de_colombia
            + self.fuera_de_capital
            + self.fuera_de_ventana
            + self.filtradas_tipo
            + self.filtradas_nivel
            + self.sin_cargo
            + self.limpieza_fallida
        )


class Procesador:
    def __init__(self, s: Session, ejec: Ejecucion, cfg: dict):
        self.s = s
        self.ejec = ejec
        self.cfg = cfg
        self.detector = DetectorSoftware.desde_bd(s)
        self.detector_gc = DetectorHabilidadesIdiomas.desde_bd(s)
        self.clasificador = ClasificadorReglas(
            cfg["reglas_carrera"],
            cfg["exclusion_titulo"],
            cfg["carreras"],
            cfg.get("exclusion_operativa_clasificacion") or cfg.get("exclusion_operativa_titulo") or [],
        )
        self.dedup_dias = int(cfg["dedup"].get("dias", 7))
        self.alcance = cfg["dedup"].get("alcance", "global")
        self.sufijo = "" if self.alcance == "global" else f"@{ejec.semestre}-{ejec.corte}"
        params = ejec.parametros or {}
        self.ventana = ventana_dias_efectiva(params, cfg)
        self._carreras_permitidas = carreras_permitidas(params)
        self.tipo = (cfg.get("tipo_oferta") or "ambas").lower()
        self.requiere_formativo = bool(cfg.get("requiere_software_o_habilidad", True))
        self.solo_capitales = bool(cfg.get("solo_capitales_departamento", False))
        ne_cfg = params.get("niveles_experiencia", cfg.get("niveles_experiencia"))
        self._niveles_permitidos = niveles_efectivos(ne_cfg)
        self._mapa_sector_empresa: dict[str, str] | None = None
        self.total = ResultadoProceso()
        from observatorio.proporciones_finales import ignorar_cupos_por_ajuste

        if params.get("sin_cupo_guardadas_proceso") or ignorar_cupos_por_ajuste(cfg, ejec):
            pf, pc, pfc = {}, {}, {}
        else:
            pf, pc, pfc = presupuestos_guardadas(params, cfg)
        self.cupos = ControlCuposGuardadas(s, ejec.id_ejecucion, pf, pc, pfc)

    def _sector_oferta(self, u: dict) -> str | None:
        sec = sector_desde_fuente(u.get("sector"), u.get("descripcion"))
        if sec:
            return sec
        if self._mapa_sector_empresa is None:
            self._mapa_sector_empresa = construir_mapa_sector_por_empresa(self.s)
        return inferir_sector_empresa(u.get("empresa"), self._mapa_sector_empresa)

    # ------------------------------------------------------------------
    def _existentes(self, claves: set[str], ids: set[str]) -> tuple[dict[str, list[Oferta]], dict[str, Oferta]]:
        por_clave: dict[str, list[Oferta]] = {}
        por_id: dict[str, Oferta] = {}
        claves_l, ids_l = list(claves), list(ids)
        for i in range(0, len(claves_l), 400):
            q = select(Oferta).where(Oferta.clave_dedup.in_(claves_l[i:i + 400]))
            if self.alcance != "global":
                q = q.where(Oferta.semestre == self.ejec.semestre, Oferta.corte == self.ejec.corte)
            for o in self.s.scalars(q):
                por_clave.setdefault(o.clave_dedup, []).append(o)
        for i in range(0, len(ids_l), 400):
            for o in self.s.scalars(select(Oferta).where(Oferta.id_oferta.in_(ids_l[i:i + 400]))):
                por_id[o.id_oferta] = o
        return por_clave, por_id

    def _cargar_historial(
        self, unicas: list[dict],
    ) -> tuple[dict[str, list[Oferta]], dict[str, Oferta], dict[tuple[str, str], list[Oferta]]]:
        por_clave, por_id = self._existentes(
            {u["clave_dedup"] for u in unicas},
            {u["id_oferta"] for u in unicas},
        )
        por_ancla: dict[tuple[str, str], list[Oferta]] = {}
        por_fuente: dict[str, set[str]] = {}
        for u in unicas:
            fuente, idf = ancla_fuente(u)
            if fuente and idf:
                por_fuente.setdefault(fuente, set()).add(idf)
        for fuente, idfs in por_fuente.items():
            id_list = list(idfs)
            for i in range(0, len(id_list), 400):
                q = select(Oferta).where(Oferta.fuente == fuente, Oferta.id_fuente.in_(id_list[i : i + 400]))
                if self.alcance != "global":
                    q = q.where(Oferta.semestre == self.ejec.semestre, Oferta.corte == self.ejec.corte)
                for o in self.s.scalars(q):
                    clave = (o.fuente, o.id_fuente or "")
                    por_ancla.setdefault(clave, []).append(o)
                    por_id[o.id_oferta] = o
                    por_clave.setdefault(o.clave_dedup, []).append(o)
        return por_clave, por_id, por_ancla

    def _duplicado_en_historial(
        self,
        u: dict,
        por_clave: dict[str, list[Oferta]],
        por_ancla: dict[tuple[str, str], list[Oferta]],
        nuevas_bloque: list[dict],
    ) -> bool:
        for o in por_ancla.get(ancla_fuente(u), []):
            if es_misma_publicacion_guardada(u, o):
                return True
        for o in por_clave.get(u["clave_dedup"], []):
            if es_misma_publicacion_guardada(u, o):
                return True
        return any(es_misma_publicacion(u, v) for v in nuevas_bloque)

    def _requiere_sufijo_contenido(
        self,
        u: dict,
        por_ancla: dict[tuple[str, str], list[Oferta]],
        nuevas_bloque: list[dict],
    ) -> bool:
        for o in por_ancla.get(ancla_fuente(u), []):
            if otra_publicacion_misma_ancla(u, oferta_como_dict_publicacion(o)):
                return True
        return any(otra_publicacion_misma_ancla(u, v) for v in nuevas_bloque)

    def _id_oferta_unico(
        self,
        u: dict,
        por_id: dict[str, Oferta],
        ids_bloque: set[str],
        requiere_sufijo: bool,
    ) -> str | None:
        """Id libre o None si ya existe la misma publicación con ese id."""
        variante = 0
        forzar_sufijo = requiere_sufijo
        while variante < 50:
            suf = ""
            if forzar_sufijo or variante:
                suf = sufijo_id_publicacion_distinta(u, variante=variante)
            candidato = id_oferta(u["fuente"], str(u["id_fuente"]), self.sufijo + suf)
            existente = por_id.get(candidato)
            if existente is not None and es_misma_publicacion_guardada(u, existente):
                return None
            if candidato in ids_bloque:
                variante += 1
                forzar_sufijo = True
                continue
            if existente is not None:
                variante += 1
                forzar_sufijo = True
                continue
            return candidato
        raise RuntimeError(f"No se pudo asignar id_oferta único para {u.get('id_fuente')}")

    def _dedup_por_clave(self, items: list, clave_fn, nombre_attr: str) -> list:
        vistos: dict[str, object] = {}
        for x in items:
            k = normalizar_clave(clave_fn(x))
            if not k or k in vistos:
                continue
            vistos[k] = x
        return list(vistos.values())

    def _rellenar_detecciones(self, o: Oferta) -> None:
        dets = self._dedup_por_clave(
            self.detector.detectar(o.cargo, o.descripcion or "", o.empresa or ""),
            lambda d: d.software,
            "software",
        )
        if o.softwares:
            for x in list(o.softwares):
                self.s.delete(x)
            o.softwares = []
            self.s.flush()
        o.softwares = [
            OfertaSoftware(
                software=d.software,
                grupo_software=d.grupo,
                texto_encontrado=d.texto_encontrado[:255],
                carrera=o.carrera,
                semestre=o.semestre,
                corte=o.corte,
            )
            for d in dets
        ]
        o.num_softwares = len(dets)
        self._aplicar_habilidades_idiomas(o)

    def _aplicar_software(self, o: Oferta) -> None:
        try:
            with self.s.begin_nested():
                self._rellenar_detecciones(o)
                self.s.flush()
        except IntegrityError as e:
            log.warning("Oferta %s: duplicado residual en detecciones (%s); se omite esta actualización", o.id_oferta, e.orig)

    def _aplicar_habilidades_idiomas(self, o: Oferta) -> None:
        texto = f"{o.cargo}\n{o.descripcion or ''}"
        if o.habilidades:
            for x in list(o.habilidades):
                self.s.delete(x)
            o.habilidades = []
        if o.idiomas_detectados:
            for x in list(o.idiomas_detectados):
                self.s.delete(x)
            o.idiomas_detectados = []
        # borrar primero para no chocar con la restricción única (mismo patrón que softwares)
        self.s.flush()
        blandas = self._dedup_por_clave(
            self.detector_gc.detectar_blandas(texto),
            lambda h: h.habilidad,
            "habilidad",
        )
        idiomas = self._dedup_por_clave(
            self.detector_gc.detectar_idiomas(texto),
            lambda i: i.idioma,
            "idioma",
        )
        o.habilidades_blandas = self.detector_gc.texto_blandas(blandas) or None
        o.idiomas = self.detector_gc.texto_idiomas(idiomas)[:255] or None
        o.habilidades = [
            OfertaHabilidad(
                habilidad=h.habilidad,
                texto_encontrado=h.texto[:255],
                carrera=o.carrera,
                semestre=o.semestre,
                corte=o.corte,
            )
            for h in blandas
        ]
        o.idiomas_detectados = [
            OfertaIdioma(
                idioma=i.idioma,
                nivel=(i.nivel or "")[:40] or None,
                carrera=o.carrera,
                semestre=o.semestre,
                corte=o.corte,
            )
            for i in idiomas
        ]

    # ------------------------------------------------------------------
    def procesar_bloque(self, crudas: list[OfertaCruda]) -> ResultadoProceso:
        r = ResultadoProceso(crudas=len(crudas))
        hoy = self.ejec.fecha or date.today()
        limite = hoy - timedelta(days=self.ventana + 2)
        filas = []
        for c in crudas:
            try:
                f = normalizar_cruda(c.datos, termino=c.termino, carrera_termino=c.carrera_termino, semestre=self.ejec.semestre,
                                     corte=self.ejec.corte, fecha_extraccion=hoy, id_ejecucion=self.ejec.id_ejecucion,
                                     sufijo_id=self.sufijo)
            except Exception as e:  # noqa: BLE001 - una oferta mal formada no detiene el resto
                log.warning("Oferta cruda %s no se pudo limpiar: %s", c.id, e)
                r.limpieza_fallida += 1
                continue
            if not f["cargo"]:
                r.sin_cargo += 1
                continue
            if not es_colombia(f["ubicacion_original"]):
                r.fuera_de_colombia += 1
                continue
            if self.solo_capitales and not es_capital_departamental(f["ciudad"], f["ubicacion_original"]):
                r.fuera_de_capital += 1
                continue
            if f["fecha_publicacion"] and f["fecha_publicacion"] < limite:
                r.fuera_de_ventana += 1
                continue
            if self.tipo == "practica" and not f["tipo_oferta"].startswith("Práctica") or \
                    self.tipo == "empleo" and f["tipo_oferta"].startswith("Práctica"):
                r.filtradas_tipo += 1
                continue
            if not nivel_permitido(f.get("nivel_experiencia"), self._niveles_permitidos):
                r.filtradas_nivel += 1
                continue
            filas.append(f)

        # 1) duplicados dentro del bloque
        unicas, dup = deduplicar(filas, self.dedup_dias)
        r.duplicados += dup

        # 2) duplicados contra historial + id_oferta único (evita colisión PK / identidad en sesión)
        por_clave, por_id, por_ancla = self._cargar_historial(unicas)
        nuevas: list[dict] = []
        ids_bloque: set[str] = set()
        for u in unicas:
            if self._duplicado_en_historial(u, por_clave, por_ancla, nuevas):
                r.duplicados += 1
                continue
            requiere_sufijo = self._requiere_sufijo_contenido(u, por_ancla, nuevas)
            asignado = self._id_oferta_unico(u, por_id, ids_bloque, requiere_sufijo)
            if asignado is None:
                r.duplicados += 1
                continue
            u["id_oferta"] = asignado
            ids_bloque.add(asignado)
            nuevas.append(u)

        # 3) clasificación: reglas; dudosas → regla de respaldo (sin LLM)
        clasif: dict[str, Clasificacion] = {}
        for u in nuevas:
            c = self.clasificador.clasificar(u["cargo"], u["descripcion"], u.get("carrera_termino"))
            if c.estado == "dudosa":
                c = ClasificadorReglas.respaldo(c, u.get("carrera_termino"))
                r.por_respaldo += 1
            clasif[u["id_oferta"]] = c

        # 4) guardar relevantes
        guardadas_dicts = []
        for u in nuevas:
            c = clasif[u["id_oferta"]]
            if c.estado != "relevante" or not c.carreras:
                r.no_relevantes += 1
                r.no_relevantes_clasificacion += 1
                continue
            if self.requiere_formativo and tiene_descripcion_util(u.get("descripcion")):
                ok, _ = oferta_tiene_valor_formativo(
                    u["cargo"],
                    u.get("descripcion") or "",
                    self.detector,
                    empresa=u.get("empresa") or "",
                )
                if not ok:
                    r.no_relevantes += 1
                    r.sin_valor_formativo += 1
                    continue
            principal = c.carreras[0]
            if self._carreras_permitidas and principal not in self._carreras_permitidas:
                r.no_relevantes += 1
                r.no_relevantes_clasificacion += 1
                continue
            ok_cupo, motivo_cupo = self.cupos.puede_guardar(u["fuente"], principal)
            if not ok_cupo:
                r.excedente_cupo += 1
                r.no_relevantes += 1
                log.debug("Oferta %s no guardada: %s", u["id_oferta"], motivo_cupo)
                continue
            try:
                with self.s.begin_nested():
                    o = Oferta(
                        id_oferta=u["id_oferta"], fuente=u["fuente"], url=u["url"], fecha_publicacion=u["fecha_publicacion"],
                        fecha_extraccion=u["fecha_extraccion"], semestre=u["semestre"], corte=u["corte"], cargo=u["cargo"],
                        empresa=u["empresa"] or None, sector=self._sector_oferta(u), ciudad=u["ciudad"], modalidad=u["modalidad"],
                        tipo_oferta=u["tipo_oferta"], nivel_experiencia=u["nivel_experiencia"], carrera=c.carrera_texto[:255],
                        termino_busqueda=(u["termino_busqueda"] or "")[:255], descripcion=u["descripcion"],
                        carrera_principal=c.carreras[0], id_ejecucion=u["id_ejecucion"], id_fuente=u["id_fuente"],
                        clave_dedup=u["clave_dedup"][:600], clasificado_por=c.clasificado_por,
                    )
                    self._rellenar_detecciones(o)
                    self.s.add(o)
                    self.cupos.registrar(u["fuente"], principal)
                    self.s.flush()
            except IntegrityError:
                existente = self.s.get(Oferta, u["id_oferta"])
                if existente and es_misma_publicacion_guardada(u, existente):
                    r.duplicados += 1
                    continue
                raise
            r.guardadas += 1
            guardadas_dicts.append({"id_oferta": o.id_oferta, "descripcion": o.descripcion, "empresa": o.empresa})

        # 5) términos no catalogados (RF-17), acumulados
        for x in contar_no_catalogados(guardadas_dicts, self.detector, min_frecuencia=1, max_terminos=100000):
            r.no_catalogados[x["termino"]] += x["frecuencia"]
            r.originales_nc.setdefault(x["termino"], x["termino_original"])
            r.ejemplo_nc.setdefault(x["termino"], x["ejemplo_id_oferta"])

        for c in crudas:
            c.procesada = True
        self.s.flush()
        return r

    def procesar_pendientes(self) -> ResultadoProceso:
        """Procesa todas las crudas no procesadas de la ejecución, por bloques."""
        while True:
            bloque = list(
                self.s.scalars(
                    select(OfertaCruda).where(
                        OfertaCruda.id_ejecucion == self.ejec.id_ejecucion,
                        OfertaCruda.procesada.is_(False),
                    )
                    .order_by(OfertaCruda.id)
                    .limit(TAMANO_BLOQUE)
                )
            )
            if not bloque:
                break
            ids_bloque = [c.id for c in bloque]
            ultimo: BaseException | None = None
            for intento in range(REINTENTOS_BLOQUE):
                asegurar_sesion_activa(self.s)
                try:
                    if intento > 0:
                        bloque = list(
                            self.s.scalars(
                                select(OfertaCruda).where(OfertaCruda.id.in_(ids_bloque)).order_by(OfertaCruda.id)
                            )
                        )
                    r = self.procesar_bloque(bloque)
                    self.total.sumar(r)
                    self.total.no_catalogados.update(r.no_catalogados)
                    for k, v in r.originales_nc.items():
                        self.total.originales_nc.setdefault(k, v)
                    for k, v in r.ejemplo_nc.items():
                        self.total.ejemplo_nc.setdefault(k, v)
                    con_reintento_conexion(self.s, lambda: commit_extraccion(self.s))
                    log.info(
                        "Procesadas %d crudas → %d guardadas, %d duplicadas, %d no relevantes "
                        "(%d clasificación, %d sin valor formativo, %d cupo); "
                        "filtros previos: %d fuera Colombia, %d fuera capital, %d ventana, %d tipo, %d nivel, "
                        "%d sin cargo, %d limpieza; contabilizadas %d/%d",
                        r.crudas,
                        r.guardadas,
                        r.duplicados,
                        r.no_relevantes,
                        r.no_relevantes_clasificacion,
                        r.sin_valor_formativo,
                        r.excedente_cupo,
                        r.fuera_de_colombia,
                        r.fuera_de_capital,
                        r.fuera_de_ventana,
                        r.filtradas_tipo,
                        r.filtradas_nivel,
                        r.sin_cargo,
                        r.limpieza_fallida,
                        r.contabilizadas(),
                        r.crudas,
                    )
                    break
                except IntegrityError as e:
                    ultimo = e
                except ERRORES_CONEXION_BD as e:
                    ultimo = e
                except Exception as e:  # noqa: BLE001
                    if es_error_conexion_bd(e):
                        ultimo = e
                    else:
                        raise
                recuperar_sesion_db(self.s)
                try:
                    self.s.refresh(self.ejec)
                except Exception:  # noqa: BLE001
                    pass
                if intento >= REINTENTOS_BLOQUE - 1:
                    raise ultimo
                log.warning(
                    "Conexión BD perdida en bloque (intento %d/%d); se reintenta: %s",
                    intento + 1,
                    REINTENTOS_BLOQUE,
                    str(ultimo).splitlines()[0][:200],
                )
                esperar_backoff_reintento(intento)
            else:
                raise RuntimeError("bloque no procesado tras reintentos")
        return self.total

    def guardar_no_catalogados(self) -> int:
        cfg = self.cfg.get("no_catalogados") or {}
        minimo = int(cfg.get("min_frecuencia", 3))
        maximo = int(cfg.get("max_terminos", 300))
        n = 0
        for termino, freq in self.total.no_catalogados.most_common(maximo):
            if freq < minimo:
                break
            fila = self.s.scalars(select(NoCatalogado).where(NoCatalogado.termino == termino)).one_or_none()
            if fila is None:
                fila = NoCatalogado(termino=termino, termino_original=self.total.originales_nc.get(termino, termino)[:160],
                                    ejemplo_id_oferta=self.total.ejemplo_nc.get(termino))
                self.s.add(fila)
            fila.frecuencia_total = (fila.frecuencia_total or 0) + freq
            fila.frecuencia_ultima = freq
            fila.semestre, fila.corte = self.ejec.semestre, self.ejec.corte
            fila.ultima_vez = ahora()
            n += 1
        self.s.flush()
        return n
