"""Rebalanceo carreras_iguales: solo agrega, no baja el total ni el piso."""
from observatorio.db.modelos import Ejecucion, Oferta
from observatorio.parametros import valores_por_defecto
from observatorio.proporciones_finales import (
    MOTIVO_AJUSTE,
    dentro_tolerancia_carreras_iguales,
    rebalancear_carreras_iguales_solo_agregar,
    recomputar_ajuste_proporcion,
)

CARRERAS = ["Administración de Empresas", "Contaduría Pública", "Economía"]


def _oferta(i: str, fuente: str, carrera: str, id_ej="cg", clasif="reglas", desc_len=20) -> Oferta:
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
        clasificado_por=clasif,
        descripcion="d " * desc_len,
    )


def test_solo_agregar_equilibra_sin_bajar_total():
    incluidas = (
        [_oferta(f"a{i}", "LinkedIn", CARRERAS[0]) for i in range(100)]
        + [_oferta(f"c{i}", "Indeed", CARRERAS[1]) for i in range(50)]
        + [_oferta(f"e{i}", "Computrabajo", CARRERAS[2]) for i in range(40)]
    )
    candidatas = (
        [_oferta(f"ax{i}", "LinkedIn", CARRERAS[0]) for i in range(30)]
        + [_oferta(f"cx{i}", "Indeed", CARRERAS[1]) for i in range(80)]
        + [_oferta(f"ex{i}", "Computrabajo", CARRERAS[2]) for i in range(120)]
    )
    for o in candidatas:
        o.excluida_resultado_corrida = True
        o.motivo_exclusion_corrida = MOTIVO_AJUSTE
    piso = {o.id_oferta for o in incluidas}
    todas = incluidas + candidatas
    antes = len(incluidas)
    keep = rebalancear_carreras_iguales_solo_agregar(
        todas, piso_ids=piso, carreras=CARRERAS, tolerancia_pct=5.0
    )
    assert len(keep) >= antes
    assert piso <= keep
    por_c = {}
    by_id = {o.id_oferta: o for o in todas}
    for oid in keep:
        c = by_id[oid].carrera_principal
        por_c[c] = por_c.get(c, 0) + 1
    assert dentro_tolerancia_carreras_iguales(por_c, 5.0)


def test_piso_nunca_se_omite_en_recomputar(sesion):
    cfg = valores_por_defecto()
    ej = Ejecucion(id_ejecucion="e1", semestre="2026-II", corte="Final", estado="completada")
    batch = [_oferta(f"a{i}", "LinkedIn", CARRERAS[0], "e1") for i in range(30)]
    batch += [_oferta(f"c{i}", "Indeed", CARRERAS[1], "e1") for i in range(30)]
    batch += [_oferta(f"e{i}", "Computrabajo", CARRERAS[2], "e1") for i in range(30)]
    extras = [_oferta(f"ex{i}", "Computrabajo", CARRERAS[2], "e1", clasif="llm", desc_len=5) for i in range(40)]
    for o in extras:
        o.excluida_resultado_corrida = True
        o.motivo_exclusion_corrida = MOTIVO_AJUSTE
    piso_ids = [o.id_oferta for o in batch]
    ej.parametros = {
        "ajuste_proporcion_final": {
            "habilitado": True,
            "modo": "carreras_iguales",
            "tolerancia_pct": 5,
            "ignorar_fuentes": True,
        },
        "piso_carreras_iguales": {"id_ofertas": piso_ids, "total": len(piso_ids)},
    }
    sesion.add(ej)
    sesion.add_all(batch + extras)
    sesion.commit()
    total_antes = len([o for o in batch if o.excluida_resultado_corrida not in (True,)])
    res = recomputar_ajuste_proporcion(sesion, ej, cfg)
    assert res["aplicado"]
    assert res["total_incluidas"] >= total_antes
    assert res["agregadas_ajuste"] >= 0
    for oid in piso_ids:
        o = sesion.get(Oferta, oid)
        assert o is not None
        assert o.excluida_resultado_corrida not in (True,)
    omitidas_piso = sum(
        1 for oid in piso_ids if sesion.get(Oferta, oid).motivo_exclusion_corrida == MOTIVO_AJUSTE
    )
    assert omitidas_piso == 0