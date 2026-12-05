"""Eliminación de duplicados (RF-08).

Criterio actual (deduplicación mínima — «casi nunca» duplicar):

- Misma **fuente**.
- Mismo **id_fuente**, *o* si ambos carecen de id_fuente, la misma **URL** exacta
  (no vacía).
- Y **cargo**, **empresa**, **ciudad** y **descripción** idénticos tras normalización
  mínima (espacios y mayúsculas; ver ``normalizar_clave`` / claves de cargo-empresa-ciudad).

Si cualquier campo difiere (p. ej. el aviso se actualizó en la fuente), **no** es
duplicado aunque compartan id, URL o parezcan el mismo puesto.

**Antes** (criterio intermedio 2026-12, p. ej. commit 87849f4):

- Duplicado si misma fuente y mismo ``id_fuente``, **sin** exigir igualdad de texto.
- Duplicado si misma fuente y misma URL, **sin** exigir igualdad de texto.
- Duplicado si misma fuente y texto normalizado cargo+empresa+ciudad+descripción
  **aunque** ``id_fuente``/URL fueran distintos.

**Aún más atrás** (criterio agresivo, ya retirado):

- ``clave_dedup`` + ventana de fechas, similitud difusa de descripción, cruces entre
  fuentes solo por empresa/cargo/ciudad.

``clave_dedup`` se conserva en la fila guardada para índices e informes, no como
criterio amplio de fusión.

Si la empresa es genérica ("Importante empresa del sector"), la clave incluye
el inicio de la descripción para no agrupar ofertas distintas en consultas por clave.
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


def _texto_publicacion_coincide(a: dict, b: dict) -> bool:
    return _texto_exacto_publicacion(
        a.get("cargo"), a.get("empresa"), a.get("ciudad"), a.get("descripcion")
    ) == _texto_exacto_publicacion(
        b.get("cargo"), b.get("empresa"), b.get("ciudad"), b.get("descripcion")
    )


def _misma_ancla_fuente(a: dict, b: dict) -> bool:
    """Mismo id_fuente, o ambos sin id y misma URL exacta."""
    id_a, id_b = (a.get("id_fuente") or "").strip(), (b.get("id_fuente") or "").strip()
    if id_a and id_b:
        return id_a == id_b
    if id_a or id_b:
        return False
    url_a, url_b = (a.get("url") or "").strip(), (b.get("url") or "").strip()
    return bool(url_a and url_b and url_a == url_b)


def es_misma_publicacion(a: dict, b: dict) -> bool:
    """True solo si ambas filas son la misma publicación literal en la misma fuente."""
    fa, fb = (a.get("fuente") or "").strip(), (b.get("fuente") or "").strip()
    if not fa or fa != fb:
        return False
    if not _texto_publicacion_coincide(a, b):
        return False
    return _misma_ancla_fuente(a, b)


def es_misma_publicacion_guardada(oferta: dict, existente) -> bool:
    """Compara una oferta normalizada con un modelo ``Oferta`` guardado."""
    return es_misma_publicacion(
        oferta,
        {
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