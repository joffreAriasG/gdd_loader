"""
[GDD-09, v0.18.0] Lectura de conceptos por fuente oficial para la plantilla
precargada. Solo SELECT sobre gdd.*.

Es una excepcion explicita a la regla del generador (no reconstruir desde
gdd, ver exportar/fuente_datos.py): las columnas de concepto de
MetadataTecnica y sus X salen de gdd, porque la lista de conceptos del
dominio la mantiene gdd (precedente: GDD_LISTAS_REFERENCIA=BD).
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Engine

from gdd_loader.domain.gdd_mapping import _texto_o_none, normalizar_nombre_concepto

CLASIFICACION_CONCEPTO = "Concepto"


def clave_fuente_concepto(codigo_dominio_atributo, servidor, base_datos, tabla, campo, formula) -> tuple:
    """Clave con la que se emparejan las filas de MetadataTecnica (textos del
    Excel) con los vinculos de gdd. Misma normalizacion que
    gdd_mapping.mapear_conceptos_fuente / mapear_metadata_tecnica."""
    return (
        str(codigo_dominio_atributo).strip(),
        _texto_o_none(servidor),
        _texto_o_none(base_datos),
        _texto_o_none(tabla),
        str(campo).strip(),
        _texto_o_none(formula),
    )


class ConceptosRepository:
    def __init__(self, engine: Engine):
        self._engine = engine

    def conceptos_de_dominio(self, codigo_dominio: str) -> tuple[list[str], set[tuple]]:
        """(nombres de los Conceptos activos del dominio, ordenados por nombre
        y sin repetidos exactos; claves (clave_fuente_concepto + concepto) de
        los vinculos activos)."""
        with self._engine.connect() as conn:
            filas = conn.execute(
                text(
                    "SELECT i.nombre FROM gdd.investigacion i "
                    "JOIN gdd.cat_clasificacion_investigacion c ON c.id = i.id_clasificacion "
                    "WHERE i.codigo_dominio = :cod AND i.activo = 1 AND c.nombre_clasificacion = :clasif"
                ),
                {"cod": codigo_dominio, "clasif": CLASIFICACION_CONCEPTO},
            ).all()
            nombres = sorted({normalizar_nombre_concepto(f.nombre) for f in filas}, key=str.casefold)

            vinculos = conn.execute(
                text(
                    "SELECT a.codigo_dominio, a.codigo_atributo, s.nombre_servidor, b.nombre_bdd, "
                    "f.nombre_tabla, f.nombre_campo, f.formula_calculo, i.nombre AS concepto "
                    "FROM gdd.atributo_fuente_oficial_concepto v "
                    "JOIN gdd.atributo_fuente_oficial f ON f.id = v.id_fuente_oficial AND f.activo = 1 "
                    "JOIN gdd.atributo a ON a.id = f.id_atributo AND a.activo = 1 "
                    "JOIN gdd.base_datos_fuente b ON b.id = f.id_bdd "
                    "JOIN gdd.servidor_fuente s ON s.id = b.id_servidor "
                    "JOIN gdd.investigacion i ON i.id = v.id_investigacion AND i.activo = 1 "
                    "WHERE v.activo = 1 AND a.codigo_dominio = :cod"
                ),
                {"cod": codigo_dominio},
            ).all()
        claves = {
            clave_fuente_concepto(f"{v.codigo_dominio}-{v.codigo_atributo}", v.nombre_servidor, v.nombre_bdd,
                                  v.nombre_tabla, v.nombre_campo, v.formula_calculo)
            + (normalizar_nombre_concepto(v.concepto),)
            for v in vinculos
        }
        return nombres, claves
