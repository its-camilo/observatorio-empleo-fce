"""Carga de `config` desde BD."""
from sqlalchemy import select

from observatorio.db.modelos import Config
from observatorio.parametros import leer_config, valores_por_defecto


def test_exclusion_operativa_clasificacion_en_bd_no_sobrescribe_codigo(sesion):
    largo_db = ["auxiliar administrativ", "asistente administrativ", "cajero"] * 5
    fila = sesion.scalars(select(Config).where(Config.clave == "exclusion_operativa_clasificacion")).one_or_none()
    if fila is None:
        sesion.add(Config(clave="exclusion_operativa_clasificacion", valor=largo_db))
    else:
        fila.valor = largo_db
    sesion.commit()
    cfg = leer_config(sesion)
    assert cfg["exclusion_operativa_clasificacion"] == valores_por_defecto()["exclusion_operativa_clasificacion"]


def test_solo_capitales_en_bd_no_reactiva_filtro(sesion):
    fila = sesion.scalars(select(Config).where(Config.clave == "solo_capitales_departamento")).one_or_none()
    if fila is None:
        sesion.add(Config(clave="solo_capitales_departamento", valor=True))
    else:
        fila.valor = True
    sesion.commit()
    cfg = leer_config(sesion)
    assert cfg["solo_capitales_departamento"] is False