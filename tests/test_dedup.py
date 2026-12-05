from datetime import date

from observatorio.pipeline.dedup import clave_dedup, deduplicar, es_misma_publicacion


def oferta(idf, empresa, cargo, ciudad, fecha, desc, termino="t", id_fuente=None, fuente="LinkedIn", url=""):
    return {
        "id_oferta": idf,
        "fuente": fuente,
        "id_fuente": id_fuente if id_fuente is not None else idf,
        "url": url,
        "clave_dedup": clave_dedup(empresa, cargo, ciudad, desc),
        "fecha_publicacion": fecha,
        "descripcion": desc,
        "termino_busqueda": termino,
        "cargo": cargo,
        "empresa": empresa,
        "ciudad": ciudad,
    }


def test_misma_fuente_id_y_texto_identico_es_duplicado():
    desc = "Buscamos analista con experiencia en NIIF."
    d = date(2026, 11, 1)
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", d, desc, id_fuente="X-9")
    b = oferta("LI-2", "Empresa", "Analista", "Bogotá", d, desc, id_fuente="X-9")
    unicas, dup = deduplicar([a, b])
    assert dup == 1 and len(unicas) == 1


def test_linkedin_mismo_id_fecha_distinta_no_es_duplicado():
    desc = "Buscamos analista con experiencia en NIIF."
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", date(2026, 11, 1), desc, id_fuente="X-9")
    b = oferta("LI-2", "Empresa", "Analista", "Bogotá", date(2026, 11, 5), desc, id_fuente="X-9")
    assert deduplicar([a, b])[1] == 0


def test_computrabajo_ignora_fecha_si_el_resto_es_igual():
    desc = "Oferta contable idéntica"
    a = oferta(
        "CT-1", "Empresa", "Analista", "Bogotá", date(2026, 11, 1), desc,
        id_fuente="K-1", fuente="Computrabajo",
    )
    b = oferta(
        "CT-2", "Empresa", "Analista", "Bogotá", date(2026, 11, 8), desc,
        id_fuente="K-1", fuente="Computrabajo",
    )
    unicas, dup = deduplicar([a, b])
    assert dup == 1 and len(unicas) == 1


def test_cargo_distinto_mayusculas_no_colapsa_en_dedup():
    """Dedup no aplica clave_cargo: solo igualdad literal del campo cargo."""
    d = date(2026, 11, 1)
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", d, "texto", id_fuente="id-1")
    b = oferta("LI-2", "Empresa", "ANALISTA", "Bogotá", d, "texto", id_fuente="id-1")
    assert deduplicar([a, b])[1] == 0


def test_mismo_id_fuente_texto_distinto_no_es_duplicado():
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", date(2026, 11, 1), "corta", id_fuente="X-9")
    b = oferta("LI-2", "Empresa", "Analista", "Bogotá", date(2026, 11, 5), "descripción actualizada", id_fuente="X-9")
    assert deduplicar([a, b])[1] == 0


def test_dos_fuentes_mismo_cargo_no_se_fusionan():
    a = oferta("LI-1", "Contadores Asociados S.A.S.", "Auxiliar Contable", "Bogotá", date(2026, 11, 1), "corta", fuente="LinkedIn")
    b = oferta(
        "IN-x",
        "CONTADORES ASOCIADOS SAS",
        "AUXILIAR CONTABLE (a)",
        "Bogotá",
        date(2026, 11, 3),
        "descripción mucho más larga",
        fuente="Indeed",
        termino="contador",
    )
    unicas, dup = deduplicar([a, b], dias=7)
    assert dup == 0 and len(unicas) == 2


def test_fechas_cercanas_mismo_texto_distinto_id_no_fusionan():
    desc = "misma oferta"
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", date(2026, 10, 1), desc, id_fuente="a")
    b = oferta("LI-2", "Empresa", "Analista", "Bogotá", date(2026, 10, 5), desc, id_fuente="b")
    unicas, dup = deduplicar([a, b], dias=7)
    assert dup == 0 and len(unicas) == 2


def test_distinta_ciudad_no_es_duplicado():
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", date(2026, 10, 1), "x", id_fuente="1")
    b = oferta("LI-2", "Empresa", "Analista", "Medellín", date(2026, 10, 2), "x", id_fuente="1")
    assert deduplicar([a, b])[1] == 0


def test_misma_url_sin_id_y_texto_identico_es_duplicado():
    u = "https://example.com/j/abc"
    desc = "Oferta contable"
    d = date(2026, 11, 1)
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", d, desc, url=u, id_fuente="")
    b = oferta("LI-2", "Empresa", "Analista", "Bogotá", d, desc, url=u, id_fuente="")
    unicas, dup = deduplicar([a, b])
    assert dup == 1 and len(unicas) == 1


def test_misma_url_texto_distinto_no_es_duplicado():
    u = "https://example.com/j/abc"
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", date(2026, 11, 1), "corta", url=u, id_fuente="1")
    b = oferta("LI-2", "Empresa", "Analista", "Bogotá", date(2026, 11, 2), "descripción mucho más larga", url=u, id_fuente="2")
    assert deduplicar([a, b])[1] == 0


def test_texto_identico_misma_fuente_distinto_id_fuente_no_fusiona():
    desc = "Buscamos contador con experiencia en NIIF y conciliaciones tributarias."
    a = oferta("LI-1", "Empresa SAS", "Analista contable", "Bogotá", date(2026, 11, 1), desc, id_fuente="id-a")
    b = oferta("LI-2", "Empresa SAS", "Analista contable", "Bogotá", date(2026, 11, 2), desc, id_fuente="id-b")
    assert deduplicar([a, b])[1] == 0


def test_texto_parecido_no_exacto_misma_fuente_no_fusiona():
    a = oferta(
        "LI-1",
        "Empresa",
        "Analista",
        "Bogotá",
        date(2026, 11, 1),
        "Buscamos profesional para auditoría interna, conciliaciones y cumplimiento NIIF en sector financiero",
        id_fuente="SRC-9",
    )
    b = oferta(
        "LI-2",
        "Empresa",
        "Analista",
        "Bogotá",
        date(2026, 11, 2),
        "Perfil comercial para desarrollo de clientes retail, metas de ventas y gestión de cartera B2C",
        id_fuente="SRC-9",
    )
    unicas, dup = deduplicar([a, b], dias=7)
    assert dup == 0 and len(unicas) == 2


def test_empresa_generica_texto_distinto_no_fusiona():
    a = oferta("CT-1", "Importante empresa del sector", "Auxiliar contable", "Bogotá", date(2026, 11, 1), "Empresa de transporte busca", id_fuente="1")
    b = oferta("CT-2", "Importante empresa del sector", "Auxiliar contable", "Bogotá", date(2026, 11, 1), "Clínica odontológica requiere", id_fuente="1")
    assert deduplicar([a, b])[1] == 0


def test_es_misma_publicacion_exige_fuente_y_ancla_y_texto():
    base = oferta("LI-1", "Empresa", "Analista", "Bogotá", None, "texto", id_fuente="k1")
    otra_fuente = {**base, "fuente": "Indeed"}
    otro_texto = {**base, "descripcion": "otro"}
    otro_id = {**base, "id_fuente": "k2"}
    assert es_misma_publicacion(base, dict(base))
    assert not es_misma_publicacion(base, otra_fuente)
    assert not es_misma_publicacion(base, otro_texto)
    assert not es_misma_publicacion(base, otro_id)