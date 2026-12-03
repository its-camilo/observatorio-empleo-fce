"""Consultas LinkedIn agrupadas: OR, región y asignación de término."""
from __future__ import annotations

from observatorio.scraper.linkedin_consultas import (
    asignar_termino_carrera,
    clave_ubicacion_regional,
    expresion_keywords_linkedin,
    parsear_grupo_terminos,
    serializar_grupo,
)


def test_serializar_y_parsear_grupo():
    g = serializar_grupo(["contador", "auditor", "auxiliar contable"])
    assert g.startswith("OR:")
    assert parsear_grupo_terminos(g) == ["contador", "auditor", "auxiliar contable"]
    assert parsear_grupo_terminos("economista") == ["economista"]


def test_expresion_or_con_comillas():
    expr = expresion_keywords_linkedin(["contador", "business intelligence"])
    assert "OR" in expr
    assert '"business intelligence"' in expr


def test_asignar_termino_por_cargo():
    grupo = [
        {"termino": "contador", "carrera": "Contaduría Pública"},
        {"termino": "auditor", "carrera": "Contaduría Pública"},
    ]
    a = asignar_termino_carrera("Auditor junior", "", grupo, carrera_particion="Contaduría Pública")
    assert a["termino"] == "auditor"
    b = asignar_termino_carrera("Analista financiero", "apoyo contable", grupo, carrera_particion="Contaduría Pública")
    assert b["termino"] == "contador"


def test_asignar_fallback_primer_termino():
    grupo = [{"termino": "economista", "carrera": "Economía"}, {"termino": "analista", "carrera": "Economía"}]
    a = asignar_termino_carrera("Coordinador logístico", "sin palabras del grupo", grupo, carrera_particion="Economía")
    assert a["termino"] == "economista"


def test_clave_ubicacion_regional():
    assert clave_ubicacion_regional("Colombia") == "Colombia|Colombia|false"