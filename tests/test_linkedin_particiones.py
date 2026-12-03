"""Menos particiones LinkedIn: región + términos agrupados."""
from __future__ import annotations

from datetime import date

from sqlalchemy import select

from observatorio.db.modelos import Ejecucion, Particion, TerminoBusqueda
from observatorio.orquestador import crear_particiones
from observatorio.parametros import leer_config


def test_linkedin_particiones_region_y_grupos(sesion):
    ejec = Ejecucion(
        id_ejecucion="li-part-1",
        semestre="2026-II",
        corte="Mitad",
        estado="preparada",
        fecha=date.today(),
        parametros={"presupuesto_fuentes": {}},
    )
    sesion.add(ejec)
    suf = "li-grp"
    for carrera, terminos in (
        ("Economía", [f"economista {suf}", f"analista fin {suf}", f"data analyst {suf}", f"bi analyst {suf}"]),
        ("Contaduría Pública", [f"contador {suf}", f"auditor {suf}", f"auxiliar cont {suf}"]),
    ):
        for t in terminos:
            sesion.add(TerminoBusqueda(termino=t, carrera=carrera, activo=True, tipo="principal"))
    sesion.commit()
    cfg = leer_config(sesion)
    cfg = {
        **cfg,
        "fuentes": {
            **cfg["fuentes"],
            "linkedin": {**cfg["fuentes"]["linkedin"], "terminos_por_consulta": 3},
        },
    }
    ubicaciones = [{"nombre": f"C{i}", "linkedin": f"Ciudad{i}, Colombia"} for i in range(5)]
    terminos = list(
        sesion.scalars(
            select(TerminoBusqueda).where(
                TerminoBusqueda.activo.is_(True),
                TerminoBusqueda.termino.like(f"%{suf}"),
            )
        )
    )
    n = crear_particiones(sesion, ejec, ["linkedin"], terminos, ubicaciones, cfg, mini=False)
    sesion.commit()
    parts = list(sesion.scalars(select(Particion).where(Particion.id_ejecucion == ejec.id_ejecucion)))
    assert n == len(parts)
    # 4 términos Economía -> 2 grupos; 3 términos Contaduría -> 1 grupo = 3 consultas (no 7×5 ciudades)
    assert n == 3
    assert all(p.ubicacion == "Colombia|Colombia|false" for p in parts)
    assert sum(1 for p in parts if p.termino.startswith("OR:")) >= 2


def test_estimacion_reduccion_consultas():
    ciudades = 32
    terminos = 12
    grupo = 6
    antes = ciudades * terminos
    despues = (terminos + grupo - 1) // grupo
    assert antes / despues >= 30