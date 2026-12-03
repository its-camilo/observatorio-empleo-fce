"""Scraper LinkedIn: detalle condicional, listado regional y encabezados."""
from __future__ import annotations

from unittest.mock import MagicMock

from observatorio.scraper.base import Consulta
from observatorio.scraper.http import ClienteHttp
from observatorio.scraper.linkedin import LinkedIn, parsear_tarjetas


HTML_TARJETA = """
<ul><li>
<div data-entity-urn="urn:li:jobPosting:12345">
<span class="base-search-card__title">Contador público</span>
<span class="base-search-card__subtitle">ACME</span>
<span class="job-search-card__location">Medellín, Antioquia, Colombia</span>
<time datetime="2026-12-01"></time>
</div></li></ul>
"""


def test_parsear_tarjetas_ciudad_por_oferta():
    tarjetas = parsear_tarjetas(HTML_TARJETA)
    assert len(tarjetas) == 1
    assert tarjetas[0]["id"] == "12345"
    assert "Medellín" in tarjetas[0]["ubicacion"]


def test_extraer_sin_detalle_si_ya_existe(monkeypatch):
    li = LinkedIn(retraso=(0.0, 0.0))
    monkeypatch.setattr(li, "buscar", lambda c: [{"id": "99", "cargo": "Contador", "empresa": "X", "ubicacion": "Bogotá"}])
    detalle_llamado = {"n": 0}

    def detalle(_id):
        detalle_llamado["n"] += 1
        return {"descripcion": "larga"}

    monkeypatch.setattr(li, "detalle", detalle)
    c = Consulta(
        fuente="linkedin",
        termino="contador",
        ubicacion="Colombia",
        carrera="Contaduría Pública",
        opciones={"linkedin_grupo": [{"termino": "contador", "carrera": "Contaduría Pública"}]},
    )
    out = list(li.extraer(c, lambda i: i == "99"))
    assert out == []
    assert detalle_llamado["n"] == 0


def test_extraer_guarda_listado_sin_descripcion_si_no_hay_detalle(monkeypatch):
    li = LinkedIn(retraso=(0.0, 0.0))
    monkeypatch.setattr(
        li,
        "buscar",
        lambda c: [{"id": "88", "cargo": "Economista", "empresa": "Y", "ubicacion": "Cali, Colombia"}],
    )
    monkeypatch.setattr(li, "detalle", lambda _id: None)
    c = Consulta(
        fuente="linkedin",
        termino="(economista OR analista)",
        ubicacion="Colombia",
        carrera="Economía",
        opciones={"linkedin_grupo": [{"termino": "economista", "carrera": "Economía"}]},
    )
    out = list(li.extraer(c, lambda _i: False))
    assert len(out) == 1
    assert out[0].descripcion == ""
    assert out[0].ubicacion.startswith("Cali")
    assert out[0].termino_busqueda == "economista"


def test_headers_navegador_invitado():
    http = ClienteHttp("linkedin", navegador_invitado=True, proxies=[])
    http.fijar_referer("https://www.linkedin.com/jobs/search/?keywords=contador")
    h = http._headers_pedido(
        "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords=contador",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0.0.0 Safari/537.36",
    )
    assert h["Accept-Language"].startswith("es-CO")
    assert "Referer" in h
    assert h["Sec-Fetch-Site"] == "same-origin"
    assert h["Sec-Fetch-Mode"] == "cors"


def test_calentar_sesion_una_vez(monkeypatch):
    li = LinkedIn(retraso=(0.0, 0.0))
    llamadas = {"n": 0}
    real_get = li.http.get

    def get(url, **kw):
        if "linkedin.com/jobs/" in url and "api" not in url:
            llamadas["n"] += 1
            return MagicMock(status_code=200, text="ok")
        return real_get(url, **kw)

    monkeypatch.setattr(li.http, "get", get)
    monkeypatch.setattr(li, "_buscar_jobspy", lambda *a, **k: [])
    monkeypatch.setattr(
        li.http,
        "pedir",
        lambda *a, **k: MagicMock(status_code=200, text=HTML_TARJETA, headers={}),
    )
    c = Consulta(fuente="linkedin", termino="contador", ubicacion="Colombia")
    li.buscar(c)
    li.buscar(c)
    assert llamadas["n"] == 1