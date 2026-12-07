"""Cuadre de contadores por bloque de procesamiento."""
from observatorio.pipeline.procesar import ResultadoProceso


def test_contabilizadas_iguala_crudas_cuando_cuadra():
    r = ResultadoProceso(crudas=100)
    r.guardadas = 18
    r.duplicados = 22
    r.no_relevantes = 15
    r.fuera_de_colombia = 5
    r.fuera_de_capital = 8
    r.fuera_de_ventana = 7
    r.filtradas_tipo = 6
    r.filtradas_nivel = 9
    r.sin_cargo = 8
    r.limpieza_fallida = 2
    # no_relevantes incluye clasificación + sin_valor_formativo + excedente_cupo
    r.no_relevantes_clasificacion = 10
    r.sin_valor_formativo = 3
    r.excedente_cupo = 2
    assert r.contabilizadas() == r.crudas


def test_no_relevantes_subcontadores_no_duplican_contabilizadas():
    r = ResultadoProceso(crudas=12)
    r.guardadas = 4
    r.duplicados = 2
    r.no_relevantes = 6
    r.no_relevantes_clasificacion = 4
    r.sin_valor_formativo = 1
    r.excedente_cupo = 1
    assert r.no_relevantes_clasificacion + r.sin_valor_formativo + r.excedente_cupo == r.no_relevantes
    assert r.contabilizadas() == r.crudas