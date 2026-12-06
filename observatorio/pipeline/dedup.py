"""Eliminación de duplicados (RF-08).

Criterio: misma publicación literal en la misma fuente.

- Mismo **id_fuente**, *o* si ambos carecen de id_fuente, la misma **URL** exacta (no vacía).
- Y los campos de contenido almacenados **idénticos** (``==``), sin normalización extra en dedup:
  cargo, empresa, ciudad, descripción, url, sector, modalidad, tipo_oferta, nivel_experiencia.
- **fecha_publicacion** entra en la comparación salvo en **Computrabajo** (fechas relativas en la fuente).

Si cualquier campo difiere, no es duplicado aunque compartan id o URL.

``clave_dedup`` se conserva en la fila guardada para índices e informes, no como criterio amplio de fusión.

Si la empresa es genérica ("Importante empresa del sector"), la clave incluye
el inicio de la descripción para no agrupar ofertas distintas en consultas por clave.
"""
from __future__ import annotations

from observatorio.texto import clave_cargo, clave_ciudad_dedup, clave_empresa, es_empresa_generica, hash_texto


def clave_dedup(empresa: str, cargo: str, ciudad: str, descripcion: str = "") -> str:
    base = f"{clave_empresa(empresa)}|{clave_cargo(cargo)}|{clave_ciudad_dedup(ciudad)}"
    if es_empresa_generica(empresa):
        base += "|" + hash_texto((descripcion or "")[:300].lower())[:12]
    return base


FUENTES_SIN_FECHA_EN_DEDUP = frozenset({"Computrabajo"})

CAMPOS_CONTENIDO_LITERAL = (
    "cargo",
    "empresa",
    "ciudad",
    "descripcion",
    "url",
    "sector",
    "modalidad",
    "tipo_oferta",
    "nivel_experiencia",
)


def _literal(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, str):
        return v
    return str(v)


def oferta_como_dict_publicacion(oferta) -> dict:
    """Campos de publicación desde un dict normalizado o un modelo ``Oferta``."""
    if isinstance(oferta, dict):
        return oferta
    return {
        "fuente": oferta.fuente,
        "id_fuente": oferta.id_fuente,
        "url": oferta.url,
        "cargo": oferta.cargo,
        "empresa": oferta.empresa or "",
        "ciudad": oferta.ciudad,
        "descripcion": oferta.descripcion,
        "sector": oferta.sector,
        "modalidad": oferta.modalidad,
        "tipo_oferta": oferta.tipo_oferta,
        "nivel_experiencia": oferta.nivel_experiencia,
        "fecha_publicacion": oferta.fecha_publicacion,
    }


def contenido_publicacion_coincide(a: dict, b: dict) -> bool:
    """Igualdad literal de contenido (sin normalizar de nuevo en dedup)."""
    for campo in CAMPOS_CONTENIDO_LITERAL:
        if _literal(a.get(campo)) != _literal(b.get(campo)):
            return False
    fuente = (a.get("fuente") or "").strip()
    if fuente not in FUENTES_SIN_FECHA_EN_DEDUP:
        if a.get("fecha_publicacion") != b.get("fecha_publicacion"):
            return False
    return True


def _payload_sufijo_publicacion(oferta: dict, *, variante: int = 0) -> str:
    payload = "|".join(_literal(oferta.get(c)) or "" for c in CAMPOS_CONTENIDO_LITERAL)
    fuente = (oferta.get("fuente") or "").strip()
    if fuente not in FUENTES_SIN_FECHA_EN_DEDUP:
        fp = oferta.get("fecha_publicacion")
        payload += f"|{fp.isoformat() if hasattr(fp, 'isoformat') else fp or ''}"
    if variante:
        payload += f"|v{variante}"
    return payload


def sufijo_id_publicacion_distinta(oferta: dict, *, variante: int = 0) -> str:
    """Sufijo estable cuando el mismo id_fuente tiene contenido distinto."""
    return f"#{hash_texto(_payload_sufijo_publicacion(oferta, variante=variante))[:10]}"


def ancla_fuente(oferta: dict) -> tuple[str, str]:
    return (oferta.get("fuente") or "").strip(), (oferta.get("id_fuente") or "").strip()


def otra_publicacion_misma_ancla(oferta: dict, otro: dict) -> bool:
    """Misma fuente y mismo id_fuente/URL ancla, pero no la misma publicación."""
    return _misma_ancla_fuente(oferta, otro) and not es_misma_publicacion(oferta, otro)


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
    if not contenido_publicacion_coincide(a, b):
        return False
    return _misma_ancla_fuente(a, b)


def es_misma_publicacion_guardada(oferta: dict, existente) -> bool:
    """Compara una oferta normalizada con un modelo ``Oferta`` guardado."""
    return es_misma_publicacion(oferta, oferta_como_dict_publicacion(existente))


def _largo(o: dict) -> int:
    return len(o.get("descripcion") or "")


def deduplicar(ofertas: list[dict], dias: int = 7) -> tuple[list[dict], int]:
    """Deduplica un lote conservando una fila por publicación literal idéntica.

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
    """Conserva términos de búsqueda de ambas filas (mismo contenido)."""
    ganador, perdedor = (a, b) if _largo(a) >= _largo(b) else (b, a)
    ganador = dict(ganador)
    terminos = [t for t in dict.fromkeys(
        (ganador.get("termino_busqueda") or "").split("; ") + (perdedor.get("termino_busqueda") or "").split("; ")) if t]
    ganador["termino_busqueda"] = "; ".join(terminos)[:250]
    return ganador


def buscar_en_historial(oferta: dict, existentes: list, dias: int = 7) -> object | None:
    """Devuelve la oferta guardada duplicada de ``oferta``, o None."""
    _ = dias
    for e in existentes:
        if es_misma_publicacion_guardada(oferta, e):
            return e
    return None