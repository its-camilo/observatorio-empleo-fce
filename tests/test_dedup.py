from datetime import date

from observatorio.pipeline.dedup import clave_dedup, deduplicar


def oferta(idf, empresa, cargo, ciudad, fecha, desc, termino="t", id_fuente=None, fuente="LinkedIn", url=""):
    return {
        "id_oferta": idf,
        "fuente": fuente,
        "id_fuente": id_fuente or idf,
        "url": url,
        "clave_dedup": clave_dedup(empresa, cargo, ciudad, desc),
        "fecha_publicacion": fecha,
        "descripcion": desc,
        "termino_busqueda": termino,
        "cargo": cargo,
        "empresa": empresa,
        "ciudad": ciudad,
    }


def test_misma_fuente_y_id_fuente_es_duplicado():
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", date(2026, 11, 1), "corta", id_fuente="X-9")
    b = oferta("LI-2", "Empresa", "Analista", "Bogotá", date(2026, 11, 5), "descripción más larga", id_fuente="X-9")
    unicas, dup = deduplicar([a, b])
    assert dup == 1 and len(unicas) == 1
    assert unicas[0]["descripcion"] == "descripción más larga"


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
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", date(2026, 10, 1), "misma oferta", id_fuente="a")
    b = oferta("LI-2", "Empresa", "Analista", "Bogotá", date(2026, 10, 5), "misma oferta republicada", id_fuente="b")
    unicas, dup = deduplicar([a, b], dias=7)
    assert dup == 0 and len(unicas) == 2


def test_distinta_ciudad_no_es_duplicado():
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", date(2026, 10, 1), "x", id_fuente="1")
    b = oferta("LI-2", "Empresa", "Analista", "Medellín", date(2026, 10, 2), "x", id_fuente="2")
    assert deduplicar([a, b])[1] == 0


def test_mismo_id_oferta_es_duplicado():
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", None, "x")
    b = oferta("LI-1", "Empresa", "Analista", "Bogotá", None, "xx")
    unicas, dup = deduplicar([a, b])
    assert dup == 1 and unicas[0]["descripcion"] == "xx"


def test_misma_url_es_duplicado():
    u = "https://example.com/j/abc"
    a = oferta("LI-1", "Empresa", "Analista", "Bogotá", date(2026, 11, 1), "corta", url=u, id_fuente="1")
    b = oferta("LI-2", "Empresa", "Analista", "Bogotá", date(2026, 11, 2), "descripción mucho más larga", url=u, id_fuente="2")
    unicas, dup = deduplicar([a, b])
    assert dup == 1 and unicas[0]["descripcion"] == "descripción mucho más larga"


def test_texto_identico_misma_fuente_distinto_id_fuente_fusiona():
    desc = "Buscamos contador con experiencia en NIIF y conciliaciones tributarias."
    a = oferta("LI-1", "Empresa SAS", "Analista contable", "Bogotá", date(2026, 11, 1), desc, id_fuente="id-a")
    b = oferta("LI-2", "Empresa SAS", "Analista contable", "Bogotá", date(2026, 11, 2), desc, id_fuente="id-b")
    unicas, dup = deduplicar([a, b])
    assert dup == 1 and len(unicas) == 1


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
        id_fuente="SRC-10",
    )
    unicas, dup = deduplicar([a, b], dias=7)
    assert dup == 0 and len(unicas) == 2


def test_empresa_generica_no_fusiona_ofertas_distintas():
    a = oferta("CT-1", "Importante empresa del sector", "Auxiliar contable", "Bogotá", date(2026, 11, 1), "Empresa de transporte busca", id_fuente="1")
    b = oferta("CT-2", "Importante empresa del sector", "Auxiliar contable", "Bogotá", date(2026, 11, 1), "Clínica odontológica requiere", id_fuente="2")
    assert deduplicar([a, b])[1] == 0