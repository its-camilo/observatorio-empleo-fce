"""Rebalanceo especial: mismas ofertas incluidas por carrera (±%)."""
from observatorio.db.modelos import Ejecucion, Oferta
from observatorio.parametros import valores_por_defecto
from observatorio.proporciones_finales import (
    MOTIVO_AJUSTE,
    dentro_tolerancia_carreras_iguales,
    recomputar_ajuste_proporcion,
    seleccionar_carreras_iguales,
    _score_ofertas,
)
def _oferta(i: str, fuente: str, carrera: str, id_ej="cg") -> Oferta:
    return Oferta(
        id_oferta=f"{id_ej}-{i}",
        fuente=fuente,
        carrera_principal=carrera,
        carrera=carrera,
        cargo="Analista",
        fecha_extraccion=__import__("datetime").date.today(),
        semestre="2026-II",
        corte="Final",
        id_ejecucion=id_ej,
        clasificado_por="reglas",
        descripcion="desc " * 10,
    )


def test_seleccion_carreras_iguales_maximiza_y_equilibra():
    carreras = ["Administración de Empresas", "Contaduría Pública", "Economía"]
    scored = _score_ofertas(
        [_oferta(f"a{i}", "LinkedIn", "Administración de Empresas") for i in range(300)]
        + [_oferta(f"c{i}", "Indeed", "Contaduría Pública") for i in range(220)]
        + [_oferta(f"e{i}", "Computrabajo", "Economía") for i in range(200)]
    )
    keep = seleccionar_carreras_iguales(scored, carreras, 5.0)
    por_c = {}
    for s in scored:
        if s.oferta.id_oferta in keep:
            por_c[s.carrera] = por_c.get(s.carrera, 0) + 1
    assert por_c["Economía"] == 200
    assert por_c["Contaduría Pública"] == 210
    assert por_c["Administración de Empresas"] == 210
    assert len(keep) == 620
    assert dentro_tolerancia_carreras_iguales(por_c, 5.0)


def test_recomputar_carreras_iguales_por_corte(sesion):
    cfg = valores_por_defecto()
    ej1 = Ejecucion(id_ejecucion="e1", semestre="2026-II", corte="Final", estado="completada")
    ej2 = Ejecucion(id_ejecucion="e2", semestre="2026-II", corte="Final", estado="completada")
    ej1.parametros = {
        "ajuste_proporcion_final": {
            "habilitado": True,
            "modo": "carreras_iguales",
            "tolerancia_pct": 5,
            "ignorar_fuentes": True,
        }
    }
    sesion.add_all([ej1, ej2])
    batch = []
    for i in range(150):
        batch.append(_oferta(f"a{i}", "LinkedIn", "Administración de Empresas", "e1"))
    for i in range(80):
        batch.append(_oferta(f"c{i}", "Indeed", "Contaduría Pública", "e2"))
    for i in range(60):
        batch.append(_oferta(f"ec{i}", "Computrabajo", "Economía", "e2"))
    sesion.add_all(batch)
    sesion.commit()
    res = recomputar_ajuste_proporcion(sesion, ej1, cfg)
    assert res["aplicado"] and res["modo"] == "carreras_iguales"
    assert res["total_incluidas"] == 60 + 63 + 63  # min=60, tope 63
    omitidas = sesion.query(Oferta).filter(Oferta.motivo_exclusion_corrida == MOTIVO_AJUSTE).count()
    assert omitidas == 150 + 80 + 60 - res["total_incluidas"]