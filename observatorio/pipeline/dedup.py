"""Eliminación de duplicados (RF-08).

Criterios (desde 2026-12): solo se fusionan publicaciones que son la misma oferta en la
misma fuente:

- Mismo ``id_oferta`` en el mismo lote.
- Misma fuente y mismo ``id_fuente`` (repetición o republicación del mismo anuncio).
- Misma fuente y misma URL (no vacía).
- Misma fuente y coincidencia prácticamente exacta de cargo, empresa, ciudad y
  descripción (tras normalización), sin ventanas de fechas ni similitud difusa.

**Ya no se usa** (criterio anterior, más agresivo):

- Agrupar por ``clave_dedup`` (empresa+cargo+ciudad) y fusionar si las fechas caían
  dentro de N días.
- Similitud de descripción por solapamiento de tokens (~35 %).
- Cruces entre fuentes distintas (p. ej. LinkedIn vs Indeed) solo por empresa/cargo/ciudad.
- Fusionar vacantes distintas en la misma fuente con distinto ``id_fuente`` por
  parecerse en título y empresa.

``clave_dedup`` se conserva en la fila guardada para índices e informes, no como
criterio amplio de fusión.

Si la empresa es genérica ("Importante empresa del sector"), la clave incluye
el inicio de la descripción para no fusionar ofertas distintas en otros contextos.
"""
from __future__ import annotations

from datetime import date

from observatorio.texto import clave_cargo, clave_ciudad_dedup, clave_empresa, es_empresa_generica, hash_texto, normalizar_clave


def clave_dedup(empresa: str, cargo: str, ciudad: str, descripcion: str = "") -> str:
    base = f"{clave_empresa(empresa)}|{clave_cargo(cargo)}|{clave_ciudad_dedup(ciudad)}"
    if es_empresa_generica(empresa):
        base += "|" + hash_texto((descripcion or "")[:300].lower())[:12]
    return base


def _texto_exacto_publicacion(cargo: str | None, empresa: str | None, ciudad: str | None, descripcion: str | None) -> str:
    return "|".join(
        (
            clave_cargo(cargo or ""),
            clave_empresa(empresa or ""),
            clave_ciudad_dedup(ciudad or ""),
            normalizar_clave(descripcion or ""),
        )
    )


def es_misma_publicacion(a: dict, b: dict) -> bool:
    """True solo si ambas filas representan la misma publicación en la misma fuente."""
    if a.get("id_oferta") and a.get("id_oferta") == b.get("id_oferta"):
        return True
    fa, fb = (a.get("fuente") or "").strip(), (b.get("fuente") or "").strip()
    if not fa or fa != fb:
        return False
    id_a, id_b = (a.get("id_fuente") or "").strip(), (b.get("id_fuente") or "").strip()
    if id_a and id_b and id_a == id_b:
        return True
    url_a, url_b = (a.get("url") or "").strip(), (b.get("url") or "").strip()
    if url_a and url_b and url_a == url_b:
        return True
    if not id_a or not id_b or id_a != id_b:
        # Sin mismo id/URL: exige coincidencia literal del texto publicado (misma fuente).
        return _texto_exacto_publicacion(
            a.get("cargo"), a.get("empresa"), a.get("ciudad"), a.get("descripcion")
        ) == _texto_exacto_publicacion(
            b.get("cargo"), b.get("empresa"), b.get("ciudad"), b.get("descripcion")
        )
    return False


def es_misma_publicacion_guardada(oferta: dict, existente) -> bool:
    """Compara una oferta normalizada con un modelo ``Oferta`` guardado."""
    return es_misma_publicacion(
        oferta,
        {
            "id_oferta": existente.id_oferta,
            "fuente": existente.fuente,
            "id_fuente": existente.id_fuente,
            "url": existente.url,
            "cargo": existente.cargo,
            "empresa": existente.empresa or "",
            "ciudad": existente.ciudad,
            "descripcion": existente.descripcion,
        },
    )


def _largo(o: dict) -> int:
    return len(o.get("descripcion") or "")


def deduplicar(ofertas: list[dict], dias: int = 7) -> tuple[list[dict], int]:
    """Deduplica un lote conservando la descripción más larga cuando fusiona.

    ``dias`` se mantiene por compatibilidad de firma; ya no define fusión por fecha.
    """
    _ = dias
    unicas: list[dict] = []
    duplicados = 0
    for o in ofertas:
        destino = next((c for c in unicas if es_misma_publicacion(c, o)), None)
        if destino is None:
            unicas.append(o)
            continue
        duplicados += 1
        unicas[unicas.index(destino)] = _fusionar(destino, o)
    return unicas, duplicados


def _fusionar(a: dict, b: dict) -> dict:
    """Gana la de descripción más larga; se conservan los términos de ambas."""
    ganador, perdedor = (a, b) if _largo(a) >= _largo(b) else (b, a)
    ganador = dict(ganador)
    terminos = [t for t in dict.fromkeys(
        (ganador.get("termino_busqueda") or "").split("; ") + (perdedor.get("termino_busqueda") or "").split("; ")) if t]
    ganador["termino_busqueda"] = "; ".join(terminos)[:250]
    if not ganador.get("fecha_publicacion"):
        ganador["fecha_publicacion"] = perdedor.get("fecha_publicacion")
    if not ganador.get("sector"):
        ganador["sector"] = perdedor.get("sector")
    return ganador


def buscar_en_historial(oferta: dict, existentes: list, dias: int = 7) -> object | None:
    """Devuelve la oferta guardada duplicada de ``oferta``, o None."""
    _ = dias
    for e in existentes:
        if es_misma_publicacion_guardada(oferta, e):
            return e
    return None