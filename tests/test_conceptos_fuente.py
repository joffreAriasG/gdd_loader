"""
[GDD-09, v0.18.0] Conceptos por fuente oficial: zona dinamica de
MetadataTecnica (huella y lector), staging y merge de vinculos. No toca SQL
Server: Excel sintetico en tmp_path y MagicMock del repositorio.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from openpyxl import Workbook

from gdd_loader.domain import plantilla as pl
from gdd_loader.domain.gdd_mapping import mapear_conceptos_fuente
from gdd_loader.domain.gdd_merge_logic import ExistenteVersionado
from gdd_loader.domain.sheet_config import HOJA_CONCEPTOS, HOJAS_ADS
from gdd_loader.extract.excel_reader import ConceptosInvalidosError, leer_matriz_conceptos
from gdd_loader.pipeline import carga_gdd
from gdd_loader.pipeline.carga_staging import ejecutar

FIJAS = ["codigo_dominio_atributo", "formula_calculo", "servidor_fuente_oficial",
         "base_datos_fuente_oficial", "tabla_fuente_oficial", "nombre_campo_fuente_oficial",
         "longitud_campo_fuente_oficial", "lista_valores_validos", "acepta_valores_nulos", "tipo_campo"]


def _fila_fuente(codigo="CND-1", campo="LTR_FECHA", formula="-"):
    return [codigo, formula, "srv1", "BD1", "tabla1", campo, "10", "-", "No", "string"]


def _excel(tmp_path, conceptos_cols, filas, conceptos_inv=("Servicios", "Consultivas"),
           nombre="prueba.xlsx"):
    """MetadataTecnica: 10 fijas + columnas de concepto + fecha_aprobada.
    Investigacion: un Termino y los Conceptos indicados. DetalleAtributos con
    un dominio (para el borrado de staging)."""
    wb = Workbook()
    wb.remove(wb.active)
    da = wb.create_sheet("DetalleAtributos")
    cfg_det = next(c for c in HOJAS_ADS if c.nombre_hoja == "DetalleAtributos")
    da.append(cfg_det.columnas)
    da.append(["CND", 1] + ["-"] * (len(cfg_det.columnas) - 3) + ["2026-01-31 00:00:00"])
    mt = wb.create_sheet("MetadataTecnica")
    mt.append(FIJAS + list(conceptos_cols) + ["fecha_aprobada"])
    for f, marcas in filas:
        mt.append(f + list(marcas) + ["15/08/2023"])
    inv = wb.create_sheet("Investigacion")
    inv.append(["clasificacion", "nombre", "descripcion", "referencia_normativa"])
    inv.append(["Término", "Consultivas", "Un termino", "-"])
    for c in conceptos_inv:
        inv.append(["Concepto", c, "desc", "-"])
    p = tmp_path / nombre
    wb.save(p)
    return p


# --- Huella --------------------------------------------------------------------


def test_huella_ignora_columnas_de_concepto():
    base = FIJAS + ["fecha_aprobada"]
    con = FIJAS + ["Servicios", "Consultivas", "Cuentas"] + ["fecha_aprobada"]
    assert pl.restringir_a_contrato({"MetadataTecnica": con}, ["MetadataTecnica"]) == {"MetadataTecnica": base}
    assert (pl.calcular_hash_estructura(pl.restringir_a_contrato({"MetadataTecnica": con}, ["MetadataTecnica"]))
            == pl.calcular_hash_estructura({"MetadataTecnica": base}))


def test_huella_no_oculta_columnas_extra_despues_de_fecha_aprobada():
    """Si fecha_aprobada no es la ultima, no hay zona dinamica: la huella
    cambia (la estructura fija esta mal) y el archivo se rechaza."""
    mal = FIJAS + ["fecha_aprobada", "Servicios"]
    assert pl.restringir_a_contrato({"MetadataTecnica": mal}, ["MetadataTecnica"])["MetadataTecnica"] == mal


def test_otras_hojas_no_tienen_zona_dinamica():
    cols = ["a", "tipo_campo", "x", "fecha_aprobada"]
    assert pl.restringir_a_contrato({"Estructura": cols}, ["Estructura"])["Estructura"] == cols


# --- Lector --------------------------------------------------------------------


def test_lector_convierte_matriz_en_filas(tmp_path):
    p = _excel(tmp_path, ["Servicios", "Consultivas"], [
        (_fila_fuente(campo="A"), ["X", "-"]),
        (_fila_fuente(campo="B"), ["x", "X"]),   # x minuscula cuenta como X
        (_fila_fuente(campo="C"), ["-", "-"]),
    ])
    df = leer_matriz_conceptos(p)
    assert list(df.columns) == HOJA_CONCEPTOS.columnas
    assert sorted(zip(df.nombre_campo_fuente_oficial, df.concepto)) == [
        ("A", "Servicios"), ("B", "Consultivas"), ("B", "Servicios")]
    assert set(df.codigo_dominio_atributo) == {"CND-1"}


def test_lector_sin_columnas_de_concepto_devuelve_vacio(tmp_path):
    p = _excel(tmp_path, [], [(_fila_fuente(), [])])
    df = leer_matriz_conceptos(p)
    assert df.empty and list(df.columns) == HOJA_CONCEPTOS.columnas


def test_lector_encabezado_que_no_es_concepto_es_error(tmp_path):
    """D6: 'Monetarias' no existe como Concepto. D8: 'Consultivas' tambien es
    Termino, pero se compara solo contra Conceptos."""
    p = _excel(tmp_path, ["Monetarias", "Consultivas"], [(_fila_fuente(), ["X", "X"])],
               conceptos_inv=("Servicios",))
    with pytest.raises(ConceptosInvalidosError) as e:
        leer_matriz_conceptos(p)
    assert "'Monetarias'" in str(e.value) and "'Consultivas'" in str(e.value)


def test_lector_mayusculas_distintas_es_error(tmp_path):
    """D7: comparacion exacta (solo se ignoran espacios en los extremos)."""
    p = _excel(tmp_path, ["servicios", " Consultivas "], [(_fila_fuente(), ["X", "X"])])
    with pytest.raises(ConceptosInvalidosError) as e:
        leer_matriz_conceptos(p)
    assert "'servicios'" in str(e.value)
    assert "Consultivas" not in str(e.value).split("Conceptos en Investigacion")[0]


def test_lector_encabezado_repetido_es_error(tmp_path):
    """D10."""
    p = _excel(tmp_path, ["Servicios", "Servicios"], [(_fila_fuente(), ["X", "-"])])
    with pytest.raises(ConceptosInvalidosError, match="repetido"):
        leer_matriz_conceptos(p)


# --- Staging -------------------------------------------------------------------


def test_carga_staging_agrega_conceptos_y_borra_aunque_no_haya_x(tmp_path):
    p = _excel(tmp_path, ["Servicios"], [(_fila_fuente(), ["-"])])
    cfg_mt = next(c for c in HOJAS_ADS if c.nombre_hoja == "MetadataTecnica")
    cfg_det = next(c for c in HOJAS_ADS if c.nombre_hoja == "DetalleAtributos")
    repo = MagicMock()
    repo.cargar.side_effect = lambda df, *a, **k: len(df)

    resultados = ejecutar(p, [cfg_det, cfg_mt], repo, "DOMINIO", id_carga=7)

    r = resultados[-1]
    assert (r.hoja, r.tabla, r.filas_cargadas, r.error) == (
        "MetadataTecnica (conceptos)", "staging.metadata_tecnica_concepto", 0, None)
    args, kwargs = repo.cargar.call_args
    assert args[1] == "staging.metadata_tecnica_concepto"
    assert kwargs["columna_clave_prefijo_dominio"] is True
    assert kwargs["codigo_dominio_archivo"] == "CND"
    assert "id_carga" in args[0].columns


def test_carga_staging_conceptos_invalidos_marca_error(tmp_path):
    p = _excel(tmp_path, ["Monetarias"], [(_fila_fuente(), ["X"])])
    cfg_mt = next(c for c in HOJAS_ADS if c.nombre_hoja == "MetadataTecnica")
    cfg_det = next(c for c in HOJAS_ADS if c.nombre_hoja == "DetalleAtributos")
    repo = MagicMock()
    repo.cargar.side_effect = lambda df, *a, **k: len(df)

    resultados = ejecutar(p, [cfg_det, cfg_mt], repo, "DOMINIO")

    assert resultados[-1].error and "Monetarias" in resultados[-1].error


def test_carga_staging_sin_metadata_no_toca_conceptos(tmp_path):
    p = _excel(tmp_path, ["Servicios"], [(_fila_fuente(), ["X"])])
    cfg_det = next(c for c in HOJAS_ADS if c.nombre_hoja == "DetalleAtributos")
    repo = MagicMock()
    repo.cargar.side_effect = lambda df, *a, **k: len(df)

    resultados = ejecutar(p, [cfg_det], repo, "DOMINIO")

    assert [r.hoja for r in resultados] == ["DetalleAtributos"]


# --- Mapeo ---------------------------------------------------------------------


def _fila_stg(campo="A", concepto="Servicios", formula="-"):
    return {"codigo_dominio_atributo": "CND-1", "formula_calculo": formula,
            "servidor_fuente_oficial": "srv1", "base_datos_fuente_oficial": "BD1",
            "tabla_fuente_oficial": "tabla1", "nombre_campo_fuente_oficial": campo,
            "concepto": concepto}


def test_mapear_conceptos_normaliza_y_quita_repetidos():
    pend = mapear_conceptos_fuente([_fila_stg(), _fila_stg(), _fila_stg(concepto=" Consultivas ")])
    assert len(pend) == 2
    assert pend[0].formula_calculo is None  # "-" -> None, igual que la fuente oficial
    assert pend[1].concepto == "Consultivas"


# --- Merge ---------------------------------------------------------------------


def _repo_conceptos(monkeypatch, *, conceptos=((70, "Servicios"), (71, "Consultivas")),
                    fuentes=None, vinculos=None):
    mock_repo = MagicMock()
    mock_repo.conceptos_activos_dominio.return_value = list(conceptos)
    mock_repo.resolver_atributo_por_codigo.return_value = 500
    mock_repo.buscar_servidor.return_value = 3
    mock_repo.buscar_bdd.return_value = 4
    mock_repo.fuente_oficial_existentes.return_value = fuentes if fuentes is not None else {
        ("A", 4, True, "tabla1", ""): ExistenteVersionado(id=900, fecha_aprobacion=None),
        ("B", 4, True, "tabla1", ""): ExistenteVersionado(id=901, fecha_aprobacion=None),
    }
    mock_repo.vinculos_concepto_activos.return_value = vinculos or {}
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    return mock_repo


def _merge(filas):
    staging = MagicMock()
    staging.leer_por_prefijo.return_value = filas
    return carga_gdd.ejecutar_merge_conceptos_dominio(MagicMock(), staging, "CND"), staging


def test_merge_conceptos_inserta_vinculos_nuevos(monkeypatch):
    mock_repo = _repo_conceptos(monkeypatch)
    r, staging = _merge([_fila_stg("A", "Servicios"), _fila_stg("B", "Servicios"),
                         _fila_stg("B", "Consultivas")])
    assert r.ok, r.error
    assert (r.insertadas, r.eliminadas, r.sin_cambios) == (3, 0, 0)
    assert sorted(c.args[1:] for c in mock_repo.insertar_vinculo_concepto.call_args_list) == [
        (900, 70), (901, 70), (901, 71)]
    assert staging.leer_por_prefijo.call_args.args == (
        "staging.metadata_tecnica_concepto", "codigo_dominio_atributo", "CND")


def test_merge_conceptos_da_de_baja_lo_que_ya_no_viene(monkeypatch):
    """Incluye vinculos de fuentes que ya no estan activas (p. ej. tras un
    REEMPLAZAR): no estan entre los entrantes, se dan de baja."""
    mock_repo = _repo_conceptos(monkeypatch, vinculos={(900, 70): 1, (901, 71): 2, (777, 70): 3})
    r, _ = _merge([_fila_stg("A", "Servicios")])
    assert r.ok, r.error
    assert (r.insertadas, r.eliminadas, r.sin_cambios) == (0, 2, 1)
    assert sorted(c.args[1] for c in mock_repo.eliminar_vinculo_concepto.call_args_list) == [2, 3]


def test_merge_conceptos_sin_x_da_de_baja_todo(monkeypatch):
    mock_repo = _repo_conceptos(monkeypatch, vinculos={(900, 70): 1})
    r, _ = _merge([])
    assert r.ok and r.eliminadas == 1
    mock_repo.insertar_vinculo_concepto.assert_not_called()


def test_merge_conceptos_concepto_inexistente_aborta(monkeypatch):
    """D6 del lado de gdd: el concepto no esta activo en Investigacion."""
    mock_repo = _repo_conceptos(monkeypatch, conceptos=((70, "Servicios"),))
    r, _ = _merge([_fila_stg("A", "Servicios"), _fila_stg("A", "Cuentas")])
    assert not r.ok and "'Cuentas'" in r.error
    mock_repo.insertar_vinculo_concepto.assert_not_called()


def test_merge_conceptos_compara_nombre_exacto(monkeypatch):
    """D7: 'servicios' (gdd) no es 'Servicios' (Excel), aunque SQL Server
    (CI_AI) los consideraria iguales."""
    _repo_conceptos(monkeypatch, conceptos=((70, "servicios"),))
    r, _ = _merge([_fila_stg("A", "Servicios")])
    assert not r.ok and "'Servicios'" in r.error


def test_merge_conceptos_fuente_inexistente_aborta(monkeypatch):
    mock_repo = _repo_conceptos(monkeypatch)
    r, _ = _merge([_fila_stg("Z", "Servicios")])
    assert not r.ok and "campo='Z'" in r.error
    mock_repo.insertar_vinculo_concepto.assert_not_called()


def test_merge_conceptos_formula_es_parte_de_la_clave(monkeypatch):
    fuentes = {("A", 4, True, "tabla1", "SUM(x)"): ExistenteVersionado(id=950, fecha_aprobacion=None)}
    mock_repo = _repo_conceptos(monkeypatch, fuentes=fuentes)
    r, _ = _merge([_fila_stg("A", "Servicios", formula="SUM(x)")])
    assert r.ok, r.error
    assert mock_repo.insertar_vinculo_concepto.call_args.args[1:] == (950, 70)


# --- Bajas en cascada (repositorio, SQL sobre MagicMock) -----------------------


def _tablas_actualizadas(conn):
    import re
    return [re.match(r"UPDATE (\S+)", re.sub(r"\s+", " ", str(c.args[0])).strip()).group(1)
            for c in conn.execute.call_args_list]


def test_baja_de_fuente_oficial_arrastra_sus_conceptos():
    from gdd_loader.load import gdd_repository as repo
    conn = MagicMock()
    repo.eliminar_fuente_oficial(conn, 900)
    assert _tablas_actualizadas(conn) == ["gdd.atributo_fuente_oficial_concepto", "gdd.atributo_fuente_oficial"]
    assert conn.execute.call_args_list[0].args[1]["id"] == 900


def test_baja_de_investigacion_arrastra_sus_vinculos():
    from gdd_loader.load import gdd_repository as repo
    conn = MagicMock()
    repo.eliminar_investigacion(conn, 70)
    assert _tablas_actualizadas(conn) == ["gdd.atributo_fuente_oficial_concepto", "gdd.investigacion"]
    assert conn.execute.call_args_list[0].args[1]["id"] == 70


# --- Generador (plantilla precargada) ------------------------------------------


def _molde_mt(path, filas_mt=None, filas_det=None):
    """Molde (o archivo llenado) con DetalleAtributos y MetadataTecnica como
    tablas de Excel, y una parte customXml como el molde real."""
    import zipfile
    from openpyxl.worksheet.table import Table
    wb = Workbook()
    wb.remove(wb.active)
    for i, (hoja, cols, filas) in enumerate([
            ("DetalleAtributos", ["codigo_dominio", "codigo_atributo", "fecha_aprobada"], filas_det or []),
            ("MetadataTecnica", FIJAS + ["fecha_aprobada"], filas_mt or [])], start=1):
        ws = wb.create_sheet(hoja)
        ws.append(cols)
        for f in filas:
            ws.append(f)
        ultima = max(len(filas) + 1, 3)
        for r in range(2, ultima + 1):
            for c in range(1, len(cols) + 1):
                ws.cell(r, c).number_format = "@"
        ws.add_table(Table(displayName=f"tbl_{i}", ref=f"A1:{chr(64 + len(cols))}{ultima}"))
        ws.column_dimensions["K"].width = 19
    wb.save(path)
    tmp = path.with_suffix(".tmp")
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w") as zout:
        for info in zin.infolist():
            zout.writestr(info, zin.read(info.filename))
        zout.writestr("customXml/item1.xml", b"<scripts/>")
    tmp.replace(path)
    return path


class _ConceptosFalso:
    def __init__(self, nombres, vinculos):
        self.nombres, self.vinculos = nombres, vinculos

    def conceptos_de_dominio(self, codigo):
        return self.nombres, self.vinculos


class _ControlFalso:
    def __init__(self, version, carga):
        self._v, self._c = version, carga

    def versiones(self, _id):
        return [self._v]

    def ultima_carga_ok(self, _d):
        return self._c


def _generar(tmp_path, nombres, vinculos):
    import zipfile
    from gdd_loader.exportar.generador import ContextoGenerador, generar_plantilla
    from gdd_loader.extract.control_reader import leer_estructura
    from gdd_loader.load.conceptos_repository import clave_fuente_concepto
    from gdd_loader.load.control_repository import CargaAnterior
    moldes = tmp_path / "Moldes"
    moldes.mkdir()
    molde = _molde_mt(moldes / "molde.xlsx")
    base = _molde_mt(tmp_path / "base.xlsx",
                     filas_mt=[_fila_fuente(campo="A") + ["15/08/2023"], _fila_fuente(campo="B") + ["15/08/2023"]],
                     filas_det=[["CND", 1, "2026-01-31"]])
    cols = pl.restringir_a_contrato(leer_estructura(molde), ["DetalleAtributos", "MetadataTecnica"])
    version = pl.VersionPlantilla("GDD-DOMINIO", "2.0.1", "VIGENTE", pl.calcular_hash_estructura(cols), "0.18.0", cols)
    claves = {clave_fuente_concepto("CND-1", "srv1", "BD1", "tabla1", campo, "-") + (c,) for campo, c in vinculos}
    ctx = ContextoGenerador(_ControlFalso(version, CargaAnterior(5, "h", str(base))), MagicMock(), [],
                            "GDD-DOMINIO", moldes, tmp_path / "Plantillas",
                            conceptos_repo=_ConceptosFalso(nombres, claves))
    r = generar_plantilla("CND", ctx)
    with zipfile.ZipFile(r.ruta) as z:
        assert z.read("customXml/item1.xml") == b"<scripts/>"  # Office Scripts intactos
    return r, version


def test_generador_inserta_columnas_de_concepto_desde_gdd(tmp_path):
    from openpyxl import load_workbook
    from gdd_loader.extract.control_reader import leer_estructura
    r, version = _generar(tmp_path, ["Consultivas", "Servicios"],
                          [("A", "Servicios"), ("B", "Servicios"), ("B", "Consultivas")])
    est = leer_estructura(r.ruta)
    assert est["MetadataTecnica"] == FIJAS + ["Consultivas", "Servicios", "fecha_aprobada"]
    # la huella de la plantilla generada sigue siendo la de la version
    assert pl.calcular_hash_estructura(
        pl.restringir_a_contrato(est, version.columnas)) == version.hash_estructura
    ws = load_workbook(r.ruta)["MetadataTecnica"]
    assert [[ws.cell(f, c).value for c in (6, 11, 12, 13)] for f in (2, 3)] == [
        ["A", "-", "X", "15/08/2023"], ["B", "X", "X", "15/08/2023"]]
    tabla = ws.tables["tbl_2"]
    assert tabla.ref == "A1:M3" and [c.name for c in tabla.tableColumns][-3:] == [
        "Consultivas", "Servicios", "fecha_aprobada"]
    dv = ws.data_validations.dataValidation
    assert len(dv) == 1 and dv[0].formula1 == '"X,-"' and str(dv[0].sqref).startswith("K2:L")
    assert ws.column_dimensions["M"].width == 19  # el ancho de fecha_aprobada se corrio
    # y el loader lee la matriz de vuelta (D6 contra Investigacion no aplica aqui: sin hoja)
    assert r.advertencias == []


def test_generador_sin_conceptos_deja_la_hoja_como_el_molde(tmp_path):
    from gdd_loader.extract.control_reader import leer_estructura
    r, _ = _generar(tmp_path, [], [])
    assert leer_estructura(r.ruta)["MetadataTecnica"] == FIJAS + ["fecha_aprobada"]


def test_generador_avisa_vinculos_sin_fila(tmp_path):
    r, _ = _generar(tmp_path, ["Servicios"], [("A", "Servicios"), ("Z", "Servicios")])
    assert any("1 vinculo(s) de concepto en gdd sin fila" in a for a in r.advertencias)


# --- Minuta --------------------------------------------------------------------


def test_minuta_investigacion_distingue_concepto_y_termino():
    from gdd_loader.notificacion import instantanea as ins
    regs = ins.construir_registros(ins.INVESTIGACION, [
        {"nombre": "Consultivas", "clasificacion": "Término", "descripcion": "a", "referencia_normativa": None},
        {"nombre": "Consultivas", "clasificacion": "Concepto", "descripcion": "b", "referencia_normativa": None},
    ])
    assert len(regs) == 2


def test_minuta_conceptos_un_registro_por_vinculo():
    from gdd_loader.notificacion import instantanea as ins
    base = {"codigo_atributo": 1, "nombre_atributo": "Fecha", "servidor": "srv1", "base_datos": "BD1",
            "tabla": "tabla1", "nombre_campo": "A", "formula_calculo": None}
    regs = ins.construir_registros(ins.CONCEPTOS_FUENTE, [
        {**base, "concepto": "Servicios"}, {**base, "concepto": "Consultivas"}])
    assert len(regs) == 2
    assert {r.tabla["Concepto"] for r in regs.values()} == {"Servicios", "Consultivas"}
    assert ins.CONCEPTOS_FUENTE in ins.ENTIDADES
