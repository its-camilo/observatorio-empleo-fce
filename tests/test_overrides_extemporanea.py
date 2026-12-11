"""Overrides de corrida extemporánea: presupuesto de crudas y recorte final."""
from datetime import date

from observatorio.db.modelos import Ejecucion, Oferta
from observatorio.overrides_corrida import (
    construir_presupuestos_extraccion_agresiva,
    objetivo_crudas_con_holgura,
)
from observatorio.recorte_meta_corrida import MOTIVO_RECORTE_META, aplicar_recorte_meta_corrida


def test_objetivo_crudas_holgura_economia():
    # 2000 incluidas, tasa ~28%, holgura 3.5 → ~25000 crudas
    obj = objetivo_crudas_con_holgura(2000)
    assert obj >= 20000
    assert obj <= 30000


def test_presupuesto_agresiva_sin_tope_proceso():
    cfg = {
        "carreras": ["Economía"],
        "distribucion_carreras": {"Economía": 100},
        "distribucion_fuentes": {"linkedin": 42, "indeed": 30, "computrabajo": 28},
        "fuentes": {
            "linkedin": {"activa": True},
            "indeed": {"activa": True},
            "computrabajo": {"activa": True},
        },
        "niveles_experiencia": {"modo": "todos", "niveles": []},
    }
    p = construir_presupuestos_extraccion_agresiva(cfg, 2000, ["linkedin", "indeed", "computrabajo"])
    assert p["sin_cupo_guardadas_proceso"] is True
    assert p["meta_ofertas_guardadas"] == 2000
    assert p["objetivo_ofertas_corrida"] >= p["meta_ofertas_guardadas"] * 3


def test_recorte_solo_excedente_de_ejecucion(sesion):
    ej = Ejecucion(
        id_ejecucion="ext-1",
        semestre="2026-II",
        corte="Extemporánea",
        parametros={"recorte_final_meta_incluidas": 2, "carreras_corrida": ["Economía"]},
    )
    sesion.add(ej)
    for i in range(4):
        sesion.add(
            Oferta(
                id_oferta=f"o{i}",
                fuente="LinkedIn",
                fecha_publicacion=date(2026, 1, i + 1),
                fecha_extraccion=date.today(),
                semestre="2026-II",
                corte="Extemporánea",
                cargo=f"Analista {i}",
                ciudad="Bogotá",
                modalidad="Presencial",
                tipo_oferta="Empleo",
                carrera="Economía",
                carrera_principal="Economía",
                id_ejecucion="ext-1",
                clave_dedup=f"k{i}",
            )
        )
    ej2 = Ejecucion(id_ejecucion="2026-II-final-otro", semestre="2026-II", corte="Final")
    sesion.add(ej2)
    sesion.add(
        Oferta(
            id_oferta="otra-corte",
            fuente="LinkedIn",
            fecha_extraccion=date.today(),
            semestre="2026-II",
            corte="Final",
            cargo="Otra",
            ciudad="Bogotá",
            modalidad="Presencial",
            tipo_oferta="Empleo",
            carrera="Economía",
            carrera_principal="Economía",
            id_ejecucion="2026-II-final-otro",
            clave_dedup="k-otro",
        )
    )
    sesion.flush()
    res = aplicar_recorte_meta_corrida(sesion, ej)
    assert res["aplicado"] is True
    assert res["incluidas_despues"] == 2
    filas = sesion.query(Oferta).filter_by(id_ejecucion="ext-1").all()
    incl = [o for o in filas if not o.excluida_resultado_corrida]
    excl = [o for o in filas if o.excluida_resultado_corrida]
    assert len(incl) == 2
    assert len(excl) == 2
    assert all(o.motivo_exclusion_corrida == MOTIVO_RECORTE_META for o in excl)
    assert {o.id_oferta for o in incl} == {"o2", "o3"}
    assert sesion.get(Oferta, "otra-corte").excluida_resultado_corrida is False


def test_recorte_no_baja_si_ya_bajo_meta(sesion):
    ej = Ejecucion(
        id_ejecucion="ext-2",
        semestre="2026-II",
        corte="Extemporánea",
        parametros={"recorte_final_meta_incluidas": 2000},
    )
    sesion.add(ej)
    sesion.add(
        Oferta(
            id_oferta="solo1",
            fuente="Indeed",
            fecha_extraccion=date.today(),
            semestre="2026-II",
            corte="Extemporánea",
            cargo="Eco",
            ciudad="Bogotá",
            modalidad="Presencial",
            tipo_oferta="Empleo",
            carrera="Economía",
            carrera_principal="Economía",
            id_ejecucion="ext-2",
            clave_dedup="solo1k",
        )
    )
    sesion.flush()
    res = aplicar_recorte_meta_corrida(sesion, ej)
    assert res["aplicado"] is False
    assert res["incluidas"] == 1