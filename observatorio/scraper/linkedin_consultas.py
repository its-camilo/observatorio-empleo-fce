"""Planificación de consultas LinkedIn: menos peticiones, misma cobertura.

Reglas (documentadas para operación):

**Agrupación OR:** Varios términos de la misma carrera van en una sola búsqueda
``(t1 OR t2 OR ...)`` contra ubicación regional (p. ej. Colombia). La partición
guarda el grupo serializado con prefijo ``OR:`` (ver ``serializar_grupo``).

**Asignación término/carrera por oferta:** Tras la búsqueda, cada oferta se etiqueta así:
1. Se normaliza cargo + descripción (plegar).
2. Si el texto contiene un término del grupo (subcadena del término normalizado),
   se elige el término más largo que coincida (más específico).
3. Si varios términos empatan en longitud, se usa el primero en el orden del grupo.
4. Si ninguno coincide, se usa el primer término del grupo y la carrera de la partición
   (la consulta ya era por carrera; no se pierde la oferta).

**Ubicación:** La búsqueda usa la región; la ciudad que se persiste es la del listado
(``ubicacion`` en cada tarjeta), no la cadena de búsqueda.
"""
from __future__ import annotations

import re
from typing import TypedDict

from observatorio.texto import plegar

PREFIJO_GRUPO = "OR:"
DEFAULT_TERMINOS_POR_GRUPO = 6
DEFAULT_UBICACION_BUSQUEDA = "Colombia"


class TerminoCarrera(TypedDict):
    termino: str
    carrera: str


def serializar_grupo(terminos: list[str]) -> str:
    if len(terminos) == 1:
        return terminos[0][:255]
    cuerpo = "|".join(t.replace("|", " ") for t in terminos)
    out = f"{PREFIJO_GRUPO}{cuerpo}"
    return out[:255]


def parsear_grupo_terminos(termino_particion: str) -> list[str]:
    if termino_particion.startswith(PREFIJO_GRUPO):
        cuerpo = termino_particion[len(PREFIJO_GRUPO) :]
        return [p for p in cuerpo.split("|") if p]
    return [termino_particion]


def expresion_keywords_linkedin(terminos: list[str]) -> str:
    """Expresión para ``keywords`` en jobs-guest / JobSpy cuando acepta OR."""
    if len(terminos) == 1:
        return terminos[0]
    partes = []
    for t in terminos:
        t = t.strip()
        if not t:
            continue
        if re.search(r"\s", t):
            partes.append(f'"{t}"')
        else:
            partes.append(t)
    return "(" + " OR ".join(partes) + ")"


def asignar_termino_carrera(
    cargo: str,
    descripcion: str,
    grupo: list[TerminoCarrera],
    *,
    carrera_particion: str | None,
) -> TerminoCarrera:
    texto = plegar(f"{cargo} {descripcion}")
    coincidencias: list[tuple[int, int, TerminoCarrera]] = []
    for idx, item in enumerate(grupo):
        clave = plegar(item["termino"])
        if clave and clave in texto:
            coincidencias.append((len(clave), -idx, item))
    if coincidencias:
        coincidencias.sort(reverse=True)
        return coincidencias[0][2]
    if grupo:
        return grupo[0]
    return TerminoCarrera(termino="", carrera=carrera_particion or "")


def clave_ubicacion_regional(region: str = DEFAULT_UBICACION_BUSQUEDA) -> str:
    return f"Colombia|{region}|false"