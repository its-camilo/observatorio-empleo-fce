"""Colisiones de id_oferta con dedup literal (reconsolidación)."""
from __future__ import annotations

from datetime import date, timedelta

from observatorio import orquestador as orq
from observatorio.db.modelos import Ejecucion, Oferta, OfertaCruda
from observatorio.pipeline.dedup import es_misma_publicacion, sufijo_id_publicacion_distinta
from observatorio.pipeline.limpieza import id_oferta


_FECHA = (date.today() - timedelta(days=3)).isoformat()


def _cruda(id_ej, fuente, id_fuente, cargo, desc, url="https://example.com/j"):
    sesion = None
    return dict(
        fuente=fuente,
        id_fuente=id_fuente,
        url=url,
        cargo=cargo,
        empresa="Empresa SAS",
        ubicacion="Bogotá, Colombia",
        fecha_publicacion=_FECHA,
        descripcion=desc,
        carrera="Economía",
    )


def test_mismo_id_fuente_dos_contenidos_reproceso_dos_ids(sesion):
    """Una sola fila cruda por id_fuente; al reprocesar otro texto se asigna sufijo distinto."""
    from sqlalchemy import select

    idx = "col-bloque"
    orq.preparar(sesion, "2026-II", "final", idx, fuentes=["indeed"], limite_terminos=1, limite_ubicaciones=1, modo="prueba")
    sesion.commit()
    sesion.add(
        OfertaCruda(
            id_ejecucion=idx,
            fuente="Indeed",
            id_fuente="anchor-1",
            termino="x",
            datos=_cruda(
                idx,
                "Indeed",
                "anchor-1",
                "Analista contable",
                "Profesional en economía. Excel, NIIF y conciliaciones.",
            ),
        )
    )
    sesion.commit()
    orq.consolidar(sesion, idx, permitir_mini=False)
    assert sesion.query(Oferta).count() == 1
    cruda = sesion.scalars(select(OfertaCruda).where(OfertaCruda.id_ejecucion == idx)).first()
    cruda.datos = _cruda(
        idx,
        "Indeed",
        "anchor-1",
        "Analista contable",
        "Perfil distinto: auditoría interna y control de gestión sin NIIF.",
    )
    cruda.procesada = False
    sesion.commit()
    orq.consolidar(sesion, idx, permitir_mini=False)
    ids = [o.id_oferta for o in sesion.scalars(select(Oferta))]
    assert len(ids) == 2 and len(set(ids)) == 2


def test_id_fuente_con_hash_no_colisiona_con_sufijo_generado(sesion):
    """Regresión: id_fuente que ya lleva '#hash' vs otro con mismo anchor + sufijo calculado."""
    idx = "col-hash"
    orq.preparar(sesion, "2026-II", "final", idx, fuentes=["indeed"], limite_terminos=1, limite_ubicaciones=1, modo="prueba")
    sesion.commit()
    contenido = _cruda(
        idx,
        "Indeed",
        "6a1a8167e1def756",
        "Analista contable",
        "Profesional en economía. Excel, NIIF y conciliaciones.",
    )
    contenido_nuevo = _cruda(
        idx,
        "Indeed",
        "6a1a8167e1def756",
        "Analista contable",
        "Perfil distinto: auditoría interna y control de gestión sin NIIF.",
    )
    suf = sufijo_id_publicacion_distinta(
        {
            "fuente": "Indeed",
            "id_fuente": "6a1a8167e1def756",
            "cargo": contenido_nuevo["cargo"],
            "empresa": contenido_nuevo["empresa"],
            "ciudad": "Bogotá",
            "descripcion": contenido_nuevo["descripcion"],
            "url": contenido_nuevo["url"],
            "sector": None,
            "modalidad": "Presencial",
            "tipo_oferta": "Tiempo completo",
            "nivel_experiencia": "Junior",
            "fecha_publicacion": date.today() - timedelta(days=3),
        }
    )
    id_con_hash = f"6a1a8167e1def756{suf}"
    sesion.add(
        Ejecucion(
            id_ejecucion="col-prev",
            semestre="2026-II",
            corte="Final",
            estado="completada",
            fecha=date.today(),
        )
    )
    sesion.add(
        Oferta(
            id_oferta=id_oferta("Indeed", id_con_hash),
            fuente="Indeed",
            url=contenido["url"],
            fecha_publicacion=date.today() - timedelta(days=3),
            fecha_extraccion=date.today(),
            semestre="2026-II",
            corte="Final",
            cargo=contenido["cargo"],
            empresa=contenido["empresa"],
            ciudad="Bogotá",
            modalidad="Presencial",
            tipo_oferta="Tiempo completo",
            nivel_experiencia="Junior",
            carrera="Economía",
            termino_busqueda="x",
            descripcion=contenido_nuevo["descripcion"],
            carrera_principal="Economía",
            id_ejecucion="col-prev",
            id_fuente=id_con_hash,
            clave_dedup="k1",
            clasificado_por="reglas",
        )
    )
    sesion.add(
        OfertaCruda(
            id_ejecucion=idx,
            fuente="Indeed",
            id_fuente="6a1a8167e1def756",
            termino="x",
            datos=contenido_nuevo,
        )
    )
    sesion.commit()
    orq.consolidar(sesion, idx, permitir_mini=False)
    filas = list(sesion.scalars(__import__("sqlalchemy").select(Oferta)))
    assert len(filas) >= 2
    assert len({f.id_oferta for f in filas}) == len(filas)


def test_misma_publicacion_en_bd_cuenta_duplicado_no_inserta(sesion):
    from sqlalchemy import select

    idx = "col-dup"
    orq.preparar(sesion, "2026-II", "final", idx, fuentes=["indeed"], limite_terminos=1, limite_ubicaciones=1, modo="prueba")
    sesion.commit()
    d = _cruda(idx, "Indeed", "dup-id", "Analista contable", "Profesional en economía. Excel, NIIF y conciliaciones.")
    sesion.add(OfertaCruda(id_ejecucion=idx, fuente="Indeed", id_fuente="dup-id", termino="x", datos=d))
    sesion.commit()
    orq.consolidar(sesion, idx, permitir_mini=False)
    assert sesion.query(Oferta).count() == 1
    cruda = sesion.scalars(select(OfertaCruda).where(OfertaCruda.id_ejecucion == idx)).first()
    assert cruda.procesada
    cruda.procesada = False
    sesion.commit()
    ej = orq.consolidar(sesion, idx, permitir_mini=False)
    assert sesion.query(Oferta).count() == 1
    assert ej.duplicados_proceso >= 1


def test_es_misma_publicacion_coherente_con_id_generado():
    a = {"fuente": "Indeed", "id_fuente": "x", "url": "u", "cargo": "A", "empresa": "E", "ciudad": "Bogotá", "descripcion": "d",
         "sector": None, "modalidad": "Presencial", "tipo_oferta": "Full", "nivel_experiencia": "Junior", "fecha_publicacion": date(2026, 1, 1)}
    b = dict(a)
    b["id_fuente"] = "y"
    assert not es_misma_publicacion(a, b)
    assert id_oferta("Indeed", "x") != id_oferta("Indeed", "y")