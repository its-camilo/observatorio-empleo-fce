from datetime import date

from observatorio.db.modelos import Ejecucion, Oferta
from observatorio.recorte_meta_corrida import MOTIVO_RECORTE_META, aplicar_recorte_meta_corrida


def test_recorte_por_carrera(sesion):
    ej = Ejecucion(
        id_ejecucion="ext-pc-1",
        semestre="2026-II",
        corte="Final",
        parametros={
            "carreras_corrida": ["Contaduría Pública", "Economía"],
            "meta_por_carrera": {"Contaduría Pública": 2, "Economía": 1},
            "recorte_final_meta_por_carrera": {"Contaduría Pública": 2, "Economía": 1},
        },
    )
    sesion.add(ej)
    for i, car in enumerate(("Contaduría Pública", "Contaduría Pública", "Contaduría Pública", "Economía", "Economía")):
        sesion.add(
            Oferta(
                id_oferta=f"pc{i}",
                fuente="Indeed",
                fecha_publicacion=date(2026, 2, i + 1),
                fecha_extraccion=date.today(),
                semestre="2026-II",
                corte="Final",
                cargo=f"Rol {i}",
                ciudad="Bogotá",
                modalidad="Presencial",
                tipo_oferta="Empleo",
                carrera=car,
                carrera_principal=car,
                id_ejecucion="ext-pc-1",
                clave_dedup=f"pc{i}k",
            )
        )
    sesion.flush()
    res = aplicar_recorte_meta_corrida(sesion, ej)
    assert res["aplicado"] is True
    assert res["incluidas_despues"] == 3
    filas = sesion.query(Oferta).filter_by(id_ejecucion="ext-pc-1").all()
    incl = [o for o in filas if not o.excluida_resultado_corrida]
    assert len(incl) == 3
    assert sum(1 for o in incl if o.carrera_principal == "Contaduría Pública") == 2
    assert sum(1 for o in incl if o.carrera_principal == "Economía") == 1
    excl = [o for o in filas if o.excluida_resultado_corrida]
    assert len(excl) == 2
    assert all(o.motivo_exclusion_corrida == MOTIVO_RECORTE_META for o in excl)