"""Procesamiento sin restricción a capitales departamentales."""
from datetime import date

from observatorio import orquestador as orq
from observatorio.db.modelos import Oferta, OfertaCruda
from observatorio.parametros import leer_config


def test_envigado_se_guarda_sin_filtro_capital(sesion):
    e = orq.preparar(
        sesion,
        "2026-II",
        "inicio",
        "cap-off",
        fuentes=["linkedin"],
        limite_terminos=1,
        limite_ubicaciones=1,
        modo="prueba",
    )
    sesion.commit()
    sesion.add(
        OfertaCruda(
            id_ejecucion=e.id_ejecucion,
            fuente="LinkedIn",
            id_fuente="env-1",
            termino="contador",
            carrera_termino="Contaduría Pública",
            datos={
                "fuente": "LinkedIn",
                "id_fuente": "env-1",
                "url": "https://example.com/j/1",
                "cargo": "Auxiliar Contable",
                "empresa": "Empresa X",
                "ubicacion": "Envigado, Antioquia, Colombia",
                "fecha_publicacion": date.today().isoformat(),
                "descripcion": "Manejo de Excel y Siigo Nube. Estados financieros.",
            },
        )
    )
    sesion.commit()
    cfg = leer_config(sesion)
    assert cfg["solo_capitales_departamento"] is False
    orq.consolidar(sesion, e.id_ejecucion)
    o = sesion.get(Oferta, "LI-env-1")
    assert o is not None
    assert o.ciudad == "Envigado"