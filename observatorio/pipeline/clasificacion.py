"""Clasificación por carrera y relevancia (RF-06): reglas primero.

Resultado por oferta:
- `relevante`  -> se guarda con sus carreras (máximo 5, la principal primero).
- `no_relevante` -> se descarta (no se guarda en `ofertas`).
- `dudosa`     -> se resuelve con la regla de respaldo (puntaje ≥ 3 por carrera).

Puntaje por carrera = 3 × (palabras fuertes en título o descripción)
                    + 2 × (mención explícita de la carrera en la descripción)
                    + min(palabras de la carrera en la descripción, 5)
                    + 1 si el término de búsqueda pertenece a esa carrera.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from observatorio.texto import plegar

MAX_CARRERAS = 5

# Palabras de título que indican jerarquía pero no área: no salvan a un título
# excluido ("Enfermera jefe", "Coordinador de desarrollo de software").
GENERICAS_TITULO = {"jefe", "coordinador", "coordinadora", "director", "directora", "gerente", "gerencia", "manager",
                    "ejecutivo", "management", "lider", "líder", "proyectos", "calidad", "operaciones", "procesos"}

# Menciones explícitas de la carrera en la descripción (señal fuerte)
EXPLICITAS = {
    "Contaduría Pública": [r"contadur[ií]a", r"contador(?:a)? p[uú]blic[oa]", r"tarjeta profesional (?:de|como) contador"],
    "Economía": [r"econom[ií]a\b", r"economista", r"ciencias econ[oó]micas"],
    "Administración de Empresas": [r"administraci[oó]n de empresas", r"administrador(?:a)? de empresas", r"ciencias administrativas",
                                   r"administraci[oó]n empresarial", r"business administration"],
}


@dataclass
class Clasificacion:
    estado: str  # relevante | no_relevante | dudosa
    carreras: list[str] = field(default_factory=list)
    puntajes: dict[str, float] = field(default_factory=dict)
    motivo: str = ""
    clasificado_por: str = "reglas"

    @property
    def carrera_texto(self) -> str:
        return "; ".join(self.carreras)


def _contiene(texto_plegado: str, palabra: str) -> bool:
    w = plegar(palabra)
    if w.endswith(" "):  # palabra con espacio final exige palabra completa
        return re.search(r"(?<![a-z0-9])" + re.escape(w.strip()) + r"(?![a-z0-9])", texto_plegado) is not None
    return re.search(r"(?<![a-z0-9])" + re.escape(w), texto_plegado) is not None


# Roles profesionales: no aplicar exclusión operativa aunque el título incluya «administrativ», «comercial», etc.
_CARGO_PROFESIONAL = (
    "analista",
    "contador",
    "contadora",
    "economista",
    "especialista",
    "consultor",
    "consultora",
    "auditor",
    "auditora",
    "revisor fiscal",
    "profesional",
    "coordinador financiero",
    "coordinadora financiera",
    "coordinador contable",
    "coordinadora contable",
    "gerente financiero",
    "gerente contable",
    "director financiero",
    "director contable",
)


def _titulo_normalizado_exclusion(cargo: str) -> str:
    """Plegar y quitar marcadores de género (asesor/a, asesor(a), etc.)."""
    t = plegar(cargo)
    t = re.sub(r"\((?:a|o|as|os|e)\)", "", t)
    t = re.sub(r"/(?:a|o)\b", "", t)
    return f" {t} "


def titulo_es_cargo_profesional(cargo: str) -> bool:
    t = _titulo_normalizado_exclusion(cargo)
    return any(_contiene(t, p) for p in _CARGO_PROFESIONAL)


def titulo_tiene_palabra_fuerte_especifica(cargo: str, reglas: dict) -> bool:
    """Palabra de reglas `titulo` en el cargo que no sea solo jerarquía genérica (jefe, gerente, …)."""
    t = " " + plegar(cargo) + " "
    genericas = {plegar(g) for g in GENERICAS_TITULO}
    for r in reglas.values():
        for w in r.get("titulo", []):
            if plegar(w.strip()) in genericas:
                continue
            if _contiene(t, w):
                return True
    return False


def titulo_excluido_operativo(cargo: str, patrones: list[str]) -> bool:
    """Cargos operativos de bajo nivel que no deben contarse aunque coincidan con reglas amplias (p. ej. «administrativ»)."""
    if titulo_es_cargo_profesional(cargo):
        return False
    t = _titulo_normalizado_exclusion(cargo)
    return any(_contiene(t, p) for p in patrones)


class ClasificadorReglas:
    def __init__(
        self,
        reglas: dict,
        exclusion_titulo: list[str],
        carreras: list[str] | None = None,
        exclusion_operativa: list[str] | None = None,
    ):
        self.reglas = reglas
        self.exclusion = exclusion_titulo
        self.exclusion_operativa = exclusion_operativa or []
        self.carreras = carreras or list(reglas.keys())
        self.explicitas = {c: [re.compile(p) for p in EXPLICITAS.get(c, [])] for c in self.carreras}

    def puntajes(self, cargo: str, descripcion: str, carrera_termino: str | None) -> tuple[dict, dict]:
        t = " " + plegar(cargo) + " "
        d = plegar(descripcion or "")[:6000]
        fuertes: dict[str, int] = {}
        especificas: dict[str, int] = {}
        puntos: dict[str, float] = {}
        for c in self.carreras:
            r = self.reglas.get(c, {})
            hits = [w for w in r.get("titulo", []) if _contiene(t, w) or _contiene(" " + d + " ", w)]
            n_tit = len(hits)
            especificas[c] = sum(1 for w in hits if plegar(w.strip()) not in {plegar(g) for g in GENERICAS_TITULO})
            n_exp = sum(1 for p in self.explicitas.get(c, []) if p.search(d))
            n_desc = sum(1 for w in r.get("descripcion", []) if _contiene(" " + d + " ", w))
            fuertes[c] = n_tit
            bonus_termino = 2 if carrera_termino == c else 0
            puntos[c] = 3 * n_tit + 2 * n_exp + min(n_desc, 5) + bonus_termino
        self._especificas = especificas
        return fuertes, puntos

    def clasificar(self, cargo: str, descripcion: str = "", carrera_termino: str | None = None) -> Clasificacion:
        if titulo_excluido_operativo(cargo, self.exclusion_operativa):
            return Clasificacion("no_relevante", [], {}, "cargo operativo de bajo nivel (fuera del alcance del observatorio)")
        fuertes, puntos = self.puntajes(cargo, descripcion, carrera_termino)
        t = " " + plegar(cargo) + " "
        excluido = any(_contiene(t, w) for w in self.exclusion)
        hay_fuerte = any(v > 0 for v in fuertes.values())
        hay_especifica = any(v > 0 for v in self._especificas.values())
        orden = sorted((c for c in self.carreras if puntos[c] > 0), key=lambda c: -puntos[c])

        mejor = max(puntos.values()) if puntos else 0.0
        d = plegar(descripcion or "")[:6000]
        senales_desc = any(p.search(d) for pats in self.explicitas.values() for p in pats) or any(
            _contiene(" " + d + " ", w)
            for r in self.reglas.values()
            for w in r.get("descripcion", [])
        )
        if excluido and not hay_especifica:
            salva_titulo = titulo_tiene_palabra_fuerte_especifica(cargo, self.reglas)
            if not salva_titulo and not (mejor >= 2 and senales_desc):
                return Clasificacion("no_relevante", [], puntos, "título fuera de la FCE")
        if hay_fuerte:
            principal = orden[0]
            otras = [c for c in orden[1:] if fuertes[c] > 0 or puntos[c] >= 2]
            return Clasificacion("relevante", ([principal] + otras)[:MAX_CARRERAS], puntos, "título")
        if orden and puntos[orden[0]] >= 2:
            return Clasificacion("relevante", orden[:MAX_CARRERAS], puntos, "señales en descripción", "reglas_descripcion")
        if not orden:
            if carrera_termino and puntos.get(carrera_termino, 0) >= 1:
                return Clasificacion(
                    "relevante",
                    [carrera_termino],
                    puntos,
                    "término de búsqueda",
                    "reglas_termino",
                )
            return Clasificacion("no_relevante", [], puntos, "sin señales de carrera")
        if carrera_termino and carrera_termino in orden and puntos.get(carrera_termino, 0) >= 1:
            otras = [x for x in orden if x != carrera_termino and puntos.get(x, 0) >= 2]
            return Clasificacion(
                "relevante",
                ([carrera_termino] + otras)[:MAX_CARRERAS],
                puntos,
                "término de búsqueda (ambiguo)",
                "reglas_termino",
            )
        return Clasificacion("dudosa", orden[:MAX_CARRERAS], puntos, "señal débil")

    @staticmethod
    def respaldo(c: Clasificacion, carrera_termino: str | None = None) -> Clasificacion:
        """Regla de respaldo para ofertas dudosas: puntaje ≥ 2 (≥ 1 si coincide el término de búsqueda)."""
        aceptadas: list[str] = []
        for k in c.carreras:
            umbral = 1 if carrera_termino and k == carrera_termino else 2
            if c.puntajes.get(k, 0) >= umbral:
                aceptadas.append(k)
        if aceptadas:
            principal = carrera_termino if carrera_termino in aceptadas else aceptadas[0]
            orden = [principal] + [x for x in aceptadas if x != principal]
            return Clasificacion("relevante", orden[:MAX_CARRERAS], c.puntajes, "respaldo por reglas", "reglas_respaldo")
        return Clasificacion("no_relevante", [], c.puntajes, "respaldo por reglas: evidencia insuficiente", "reglas_respaldo")

