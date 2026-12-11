"""Normalización de semestre/corte y nombres de fuente (sin dependencias de scraping)."""
from __future__ import annotations

import re

NOMBRES_FUENTE = {"linkedin": "LinkedIn", "indeed": "Indeed", "computrabajo": "Computrabajo", "google": "Google Jobs"}
CORTES = {
    "inicio": "Inicio",
    "mitad": "Mitad",
    "final": "Final",
    "extemporanea": "Extemporánea",
    "extemporánea": "Extemporánea",
}


def normalizar_corte(corte: str) -> str:
    c = (corte or "").strip().lower()
    if c not in CORTES:
        raise ValueError("El corte debe ser inicio, mitad, final o extemporanea (obsoleto)")
    return CORTES[c]


def resolver_corte_corrida(corte: str, *, extemporanea: bool = False) -> tuple[str, bool]:
    """Devuelve (corte oficial, flag extemporánea). La naturaleza extemporánea no crea un corte aparte."""
    c_norm = normalizar_corte(corte)
    if c_norm == "Extemporánea":
        return "Final", True
    if extemporanea:
        return c_norm, True
    return c_norm, False


def normalizar_semestre(semestre: str) -> str:
    s = (semestre or "").strip().upper().replace(" ", "")
    m = re.fullmatch(r"(\d{4})-?(I{1,2}|1|2)", s)
    if not m:
        raise ValueError("El semestre debe tener la forma 2026-I o 2026-II")
    return f"{m.group(1)}-{'I' if m.group(2) in ('I', '1') else 'II'}"
