"""
Pruebas del orquestador staging -> gdd. No usan una base de datos real:
`gdd_repository` se reemplaza por completo con MagicMock (via
monkeypatch), asi se prueba que `ejecutar_merge_dominio` orquesta bien
lectura de staging + resolucion de catalogos + plan de merge + escritura,
sin depender de SQL Server. La logica fina de INSERTAR/ACTUALIZAR/
REEMPLAZAR/ELIMINAR ya esta cubierta a fondo en test_gdd_merge_logic.py.
"""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock

import pytest

from gdd_loader.domain.gdd_merge_logic import ExistenteVersionado
from gdd_loader.load.gdd_repository import CatalogoNoEncontradoError
from gdd_loader.pipeline import carga_gdd


def _fila_detalle(codigo_atributo="1", fecha=datetime.date(2025, 1, 31)) -> dict:
    return {
        "codigo_dominio": "ADS",
        "codigo_atributo": codigo_atributo,
        "atributo": "Un atributo",
        "descripcion_atributo": "Una descripcion",
        "nivel_criticidad": "Crítico",
        "reporte": "X",
        "proyecto": "-",
        "proceso": "-",
        "estructura": "-",
        "es_dato_personal": "No",
        "categoria_nivel_1": "-",
        "tipo_dato": "-",
        "sensibilidad": "-",
        "tipo_atributo": "Maestro",
        "compartido_similar": "-",
        "atributo_primario": "-",
        "dominio_primario": "-",
        "fecha_aprobada": fecha,
    }


@pytest.fixture
def staging_repo_vacio():
    repo = MagicMock()
    repo.leer.return_value = [_fila_detalle()]
    repo.leer_por_prefijo.return_value = []  # sin metadata_tecnica en este test
    return repo


def _parchear_repo_gdd(monkeypatch, *, id_dominio=99, existentes_atributo=None):
    """Reemplaza gdd_repository completo con mocks controlados; retorna el
    modulo mockeado para hacer asserts sobre las llamadas.
    """
    mock_repo = MagicMock()
    mock_repo.resolver_dominio_id.return_value = id_dominio
    mock_repo.atributos_existentes.return_value = existentes_atributo or {}
    mock_repo.resolver_catalogo_controlado.return_value = 1
    mock_repo.resolver_dato_personal.return_value = None
    mock_repo.buscar_atributo_primario.return_value = (None, None)
    mock_repo.insertar_atributo.return_value = 555
    mock_repo.fuente_oficial_existentes.return_value = {}
    mock_repo.version_release_atributo.return_value = (None, None)
    mock_repo.version_release_fuente_oficial.return_value = (None, None)
    # consumo_existentes debe ser un dict real (no un MagicMock) incluso
    # cuando el test no le presta atencion -- calcular_plan_merge itera
    # sobre el resultado con .get()/.items(), que rompe si queda como
    # MagicMock por defecto.
    mock_repo.consumo_existentes.return_value = {}
    # Destino de consumo por defecto (REFACTOR 2026-09-18, segunda vuelta):
    # resolver_bdd_controlado devuelve solo id_bdd (ya no tupla con tipo);
    # resolver_tabla_controlada se mockea aca tambien para no repetirlo en
    # cada test de consumo.
    mock_repo.resolver_bdd_controlado.return_value = 10
    mock_repo.resolver_tabla_controlada.return_value = 30

    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    return mock_repo


def test_atributo_nuevo_se_inserta_con_los_catalogos_resueltos(monkeypatch, staging_repo_vacio):
    mock_repo = _parchear_repo_gdd(monkeypatch, id_dominio=99)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert resultado.ok
    assert resultado.atributos_insertados == 1
    assert resultado.atributos_actualizados == 0
    mock_repo.insertar_atributo.assert_called_once()
    campos = mock_repo.insertar_atributo.call_args.args[1]
    assert campos["id_dominio"] == 99
    assert campos["codigo_dominio"] == "ADS"
    assert campos["codigo_atributo"] == 1
    assert campos["version"] == "1"  # primera carga -> version inicial
    # id_clasificacion se elimino del modelo (columna sin catalogo/FK ni
    # fuente en el Excel real, siempre se escribia como NULL) -- no debe
    # aparecer en los campos que se mandan a insertar_atributo.
    assert "id_clasificacion" not in campos
    # Bitacora: una linea por la operacion, con el id nuevo y la version.
    mock_repo.registrar_bitacora.assert_called_once()
    assert mock_repo.registrar_bitacora.call_args.args[1:] == (
        "atributo", 555, "INSERTAR", "ADS", "ADS-1", "1",
    )


def test_atributo_primario_busca_por_nombre_y_dominio_juntos(monkeypatch, staging_repo_vacio):
    """Ajuste 2026-09-22: id_atributo_primario/id_dominio_primario se
    resuelven en UNA sola llamada con los dos textos juntos (antes eran dos
    busquedas independientes sin cruce entre si) -- ver
    gdd_repository.buscar_atributo_primario."""
    fila = _fila_detalle()
    fila["atributo_primario"] = "Cupo Aprobado"
    fila["dominio_primario"] = "Cupos"
    staging_repo_vacio.leer.return_value = [fila]
    mock_repo = _parchear_repo_gdd(monkeypatch, id_dominio=99)
    mock_repo.buscar_atributo_primario.return_value = (777, 88)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert resultado.ok, resultado.error
    conn_usada = engine.begin.return_value.__enter__.return_value
    mock_repo.buscar_atributo_primario.assert_called_once_with(
        conn_usada, "Cupo Aprobado", "Cupos"
    )
    campos = mock_repo.insertar_atributo.call_args.args[1]
    assert campos["id_atributo_primario"] == 777
    assert campos["id_dominio_primario"] == 88


def test_atributo_primario_pasa_none_si_falta_uno_de_los_dos_textos(monkeypatch, staging_repo_vacio):
    """Si el Excel solo trae uno de los dos textos (el otro es "-" ->
    None), carga_gdd igual delega la decision en buscar_atributo_primario
    pasandole el None tal cual -- es ESA funcion (gdd_repository.py) la que
    corta y devuelve (None, None) sin resolver parcialmente el que si esta
    informado. Aqui solo se verifica que la orquestacion no resuelve nada
    por su cuenta ni omite la llamada."""
    fila = _fila_detalle()
    fila["atributo_primario"] = "Cupo Aprobado"
    fila["dominio_primario"] = "-"
    staging_repo_vacio.leer.return_value = [fila]
    mock_repo = _parchear_repo_gdd(monkeypatch, id_dominio=99)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert resultado.ok, resultado.error
    conn_usada = engine.begin.return_value.__enter__.return_value
    mock_repo.buscar_atributo_primario.assert_called_once_with(
        conn_usada, "Cupo Aprobado", None
    )
    campos = mock_repo.insertar_atributo.call_args.args[1]
    assert campos["id_atributo_primario"] is None
    assert campos["id_dominio_primario"] is None


def test_bitacora_registra_baja_logica_de_atributo(monkeypatch, staging_repo_vacio):
    staging_repo_vacio.leer.return_value = []  # nada entrante -> el existente se da de baja
    existentes = {("ADS", 1): ExistenteVersionado(id=42, fecha_aprobacion=datetime.date(2025, 1, 31))}
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=existentes)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert resultado.ok
    assert resultado.atributos_eliminados == 1
    mock_repo.registrar_bitacora.assert_called_once()
    args = mock_repo.registrar_bitacora.call_args.args
    assert args[1:] == ("atributo", 42, "ELIMINAR", "ADS", "ADS-1", None)


def test_atributo_reemplazado_incrementa_version_y_conserva_release(monkeypatch, staging_repo_vacio):
    staging_repo_vacio.leer.return_value = [_fila_detalle(fecha=datetime.date(2026, 6, 5))]
    existentes = {("ADS", 1): ExistenteVersionado(id=42, fecha_aprobacion=datetime.date(2025, 1, 31))}
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=existentes)
    mock_repo.version_release_atributo.return_value = ("3", "R2")
    mock_repo.insertar_atributo.return_value = 777
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert resultado.ok
    assert resultado.atributos_reemplazados == 1
    mock_repo.eliminar_atributo.assert_called_once()
    campos = mock_repo.insertar_atributo.call_args.args[1]
    assert campos["version"] == "4"  # 3 + 1
    assert campos["release"] == "R2"  # se conserva, no se pierde en el reemplazo


def test_atributo_actualizado_no_toca_version_ni_release(monkeypatch, staging_repo_vacio):
    """Misma fecha_aprobacion = correccion, no nueva version -- version y
    release no deben aparecer en los campos que se mandan a UPDATE.
    """
    staging_repo_vacio.leer.return_value = [_fila_detalle(fecha=datetime.date(2025, 1, 31))]
    existentes = {("ADS", 1): ExistenteVersionado(id=42, fecha_aprobacion=datetime.date(2025, 1, 31))}
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=existentes)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert resultado.ok
    assert resultado.atributos_actualizados == 1
    mock_repo.version_release_atributo.assert_not_called()
    campos = mock_repo.actualizar_atributo.call_args.args[2]
    assert "version" not in campos
    assert "release" not in campos


def test_atributo_sin_cambios_reales_no_actualiza_ni_loguea(monkeypatch, staging_repo_vacio):
    """Misma fecha_aprobacion Y mismos valores -- corrida repetida sin
    cambios reales (ej. el proceso corre 3 veces al dia con el mismo
    Excel). No debe haber UPDATE ni linea de bitacora, solo el contador
    atributos_sin_cambios.
    """
    staging_repo_vacio.leer.return_value = [_fila_detalle(fecha=datetime.date(2025, 1, 31))]
    existentes = {("ADS", 1): ExistenteVersionado(id=42, fecha_aprobacion=datetime.date(2025, 1, 31))}
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=existentes)
    campos_fijos = {"nombre_atributo": "Un atributo", "reporte": True}
    monkeypatch.setattr(carga_gdd, "_resolver_campos_atributo", lambda *a, **k: dict(campos_fijos))
    mock_repo.campos_actuales.return_value = dict(campos_fijos)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert resultado.ok
    assert resultado.atributos_actualizados == 0
    assert resultado.atributos_sin_cambios == 1
    mock_repo.actualizar_atributo.assert_not_called()
    mock_repo.registrar_bitacora.assert_not_called()


def test_atributo_ausente_en_staging_se_elimina(monkeypatch, staging_repo_vacio):
    staging_repo_vacio.leer.return_value = []  # nada entrante para ADS
    existentes = {("ADS", 1): ExistenteVersionado(id=42, fecha_aprobacion=datetime.date(2025, 1, 31))}
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=existentes)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert resultado.ok
    assert resultado.atributos_eliminados == 1
    conn_usada = engine.begin.return_value.__enter__.return_value
    mock_repo.eliminar_atributo.assert_called_once_with(conn_usada, 42)


def test_reemplazar_atributo_mueve_sus_planes_a_la_version_nueva(monkeypatch, staging_repo_vacio):
    """Regresion BL-04 (v0.14.1, caso real ATH): al REEMPLAZAR el atributo
    (fecha_aprobada mas reciente -> version nueva con id nuevo), sus planes
    de remediacion activos NO se dan de baja: se mueven a la version nueva,
    en la misma transaccion. Antes quedaban ligados a la version inactiva."""
    staging_repo_vacio.leer.return_value = [_fila_detalle(fecha=datetime.date(2026, 6, 5))]
    existentes = {("ADS", 1): ExistenteVersionado(id=42, fecha_aprobacion=datetime.date(2025, 1, 31))}
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=existentes)
    mock_repo.version_release_atributo.return_value = ("1", None)
    mock_repo.insertar_atributo.return_value = 777
    mock_repo.mover_planes_remediacion.return_value = 25
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.atributos_reemplazados == 1
    conn_usada = engine.begin.return_value.__enter__.return_value
    mock_repo.eliminar_atributo.assert_called_once_with(conn_usada, 42, baja_planes=False)
    mock_repo.mover_planes_remediacion.assert_called_once_with(conn_usada, 42, 777)


def test_eliminar_atributo_ausente_da_de_baja_sus_planes(monkeypatch, staging_repo_vacio):
    """Regresion BL-05 (v0.14.1): el atributo que desaparece del Excel se da
    de baja con baja_planes en su valor por defecto (True): la baja va en
    cascada a sus planes de remediacion. No se mueve ningun plan."""
    staging_repo_vacio.leer.return_value = []
    existentes = {("ADS", 1): ExistenteVersionado(id=42, fecha_aprobacion=datetime.date(2025, 1, 31))}
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=existentes)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert resultado.ok, resultado.error
    conn_usada = engine.begin.return_value.__enter__.return_value
    mock_repo.eliminar_atributo.assert_called_once_with(conn_usada, 42)
    mock_repo.mover_planes_remediacion.assert_not_called()


def test_atributo_actualizado_o_sin_cambios_no_mueve_planes(monkeypatch, staging_repo_vacio):
    """Misma fecha_aprobada: el atributo conserva su id, los planes no se tocan."""
    staging_repo_vacio.leer.return_value = [_fila_detalle(fecha=datetime.date(2025, 1, 31))]
    existentes = {("ADS", 1): ExistenteVersionado(id=42, fecha_aprobacion=datetime.date(2025, 1, 31))}
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=existentes)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert resultado.ok, resultado.error
    mock_repo.eliminar_atributo.assert_not_called()
    mock_repo.mover_planes_remediacion.assert_not_called()


@pytest.mark.parametrize(
    "version_actual,version_esperada",
    [(None, "1"), ("1", "2"), ("9", "10"), ("1.0", "1"), ("abc", "1")],
)
def test_siguiente_version(version_actual, version_esperada):
    assert carga_gdd._siguiente_version(version_actual) == version_esperada


def _fila_metadata(**overrides) -> dict:
    """Fila de staging.metadata_tecnica, plantilla 2.0.0 (2026-10-05): sin
    `clase` ni columnas "_foc" (pasaron a MetadataRepositorio)."""
    base = {
        "codigo_dominio_atributo": "ADS-1",
        "servidor_fuente_oficial": "Servidor de archivos",
        "base_datos_fuente_oficial": "BDD_A",
        "tabla_fuente_oficial": "-",
        "nombre_campo_fuente_oficial": "CAMPO_A",
        "longitud_campo_fuente_oficial": "50",
        "lista_valores_validos": "-",
        "acepta_valores_nulos": "No",
        "tipo_campo": "VARCHAR",
        "formula_calculo": "-",
        "fecha_aprobada": "31-01-2025",
    }
    base.update(overrides)
    return base


def _fila_repositorio(**overrides) -> dict:
    """Fila de staging.metadata_repositorio (2026-10-05): un destino de
    consumo por fila; fecha_aprobada ya llega como date (la parsea el lector)."""
    base = {
        "codigo_dominio_atributo": "ADS-1",
        "clase": "Ventas",
        "coleccion_foc": "BDD_VENTAS",
        "servidor_foc": "BI01",
        "tabla_bv_foc": "VW_VENTAS",
        "nombre_campo_foc": "ID_PRODUCTO",
        "fecha_aprobada": datetime.date(2025, 6, 18),
    }
    base.update(overrides)
    return base


def _staging(metadata=(), repositorio=()):
    """staging_repo simulado: leer_por_prefijo devuelve filas segun la tabla."""
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_detalle()]
    tablas = {
        "staging.metadata_tecnica": list(metadata),
        "staging.metadata_repositorio": list(repositorio),
    }
    staging_repo.leer_por_prefijo.side_effect = lambda tabla, *a, **k: tablas[tabla]
    return staging_repo


_ATRIBUTO_EXISTENTE = {("ADS", 1): ExistenteVersionado(id=42, fecha_aprobacion=datetime.date(2025, 1, 31))}


def test_merge_lee_consumo_de_metadata_repositorio(monkeypatch):
    staging_repo = _staging()
    _parchear_repo_gdd(monkeypatch)

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    tablas_leidas = [c.args[0] for c in staging_repo.leer_por_prefijo.call_args_list]
    assert tablas_leidas == ["staging.metadata_tecnica", "staging.metadata_repositorio"]


def test_fuente_sin_cambios_reales_no_actualiza_ni_loguea(monkeypatch):
    """Misma logica que para atributo, aplicada a atributo_fuente_oficial:
    misma fecha_aprobacion Y mismos valores no debe generar UPDATE ni
    linea de bitacora para la fuente.
    """
    staging_repo = _staging(metadata=[_fila_metadata()])
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=_ATRIBUTO_EXISTENTE)
    mock_repo.resolver_o_crear_servidor.return_value = 1
    mock_repo.resolver_o_crear_bdd.return_value = 10

    # Clave sin clase (2026-10-05): (nombre_campo, id_bdd, es_fuente_primaria, nombre_tabla)
    clave_fuente = ("CAMPO_A", 10, True, "")
    mock_repo.fuente_oficial_existentes.return_value = {
        clave_fuente: ExistenteVersionado(id=77, fecha_aprobacion=datetime.date(2025, 1, 31))
    }

    campos_fijos = {"nombre_campo": "CAMPO_A"}
    monkeypatch.setattr(carga_gdd, "_resolver_campos_fuente", lambda *a, **k: dict(campos_fijos))
    mock_repo.campos_actuales.return_value = dict(campos_fijos)

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.fuentes_actualizadas == 0
    assert resultado.fuentes_sin_cambios == 1
    mock_repo.actualizar_fuente_oficial.assert_not_called()
    llamadas_fuente = [
        c for c in mock_repo.registrar_bitacora.call_args_list
        if c.args[1] == "atributo_fuente_oficial"
    ]
    assert llamadas_fuente == []


def test_fuente_oficial_ya_no_escribe_clase(monkeypatch):
    """2026-10-05: `clase` salio de MetadataTecnica -- la fuente oficial no la
    escribe (la columna en gdd conserva sus valores historicos)."""
    staging_repo = _staging(metadata=[_fila_metadata()])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_o_crear_servidor.return_value = 1
    mock_repo.resolver_o_crear_bdd.return_value = 10

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    campos = mock_repo.insertar_fuente_oficial.call_args.args[1]
    assert "clase" not in campos


def test_fuentes_con_distinto_campo_no_se_colapsan(monkeypatch):
    """Regresion del bug real: (clase, es_fuente_primaria) como clave
    natural colapsaba filas de metadata_tecnica de sistemas/campos fuente
    distintos (confirmado: 210 filas reales de ADS colapsaban a 94). La clave
    usa nombre_campo e id_bdd.
    """
    staging_repo = _staging(metadata=[
        _fila_metadata(nombre_campo_fuente_oficial="CAMPO_A", base_datos_fuente_oficial="BDD_A"),
        _fila_metadata(nombre_campo_fuente_oficial="CAMPO_B", base_datos_fuente_oficial="BDD_B"),
    ])
    mock_repo = _parchear_repo_gdd(monkeypatch, id_dominio=99)
    mock_repo.resolver_o_crear_servidor.return_value = 1
    mock_repo.resolver_o_crear_bdd.side_effect = [10, 20]

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.fuentes_insertadas == 2
    assert mock_repo.insertar_fuente_oficial.call_count == 2
    llamadas_fuente = [
        c for c in mock_repo.registrar_bitacora.call_args_list
        if c.args[1] == "atributo_fuente_oficial"
    ]
    assert len(llamadas_fuente) == 2
    assert {c.args[3] for c in llamadas_fuente} == {"INSERTAR"}


def test_fuentes_con_misma_clave_anterior_pero_distinta_tabla_no_se_colapsan(monkeypatch):
    """Regresion 2026-10-01 (datos reales: category_id de Catalogo_compras en
    PROD1 venia de 3 tablas distintas y quedaba 1 sola fuente): mismo
    servidor, base y campo, distinta tabla_fuente_oficial -> 3 fuentes,
    cada una con su nombre_tabla."""
    staging_repo = _staging(metadata=[
        _fila_metadata(tabla_fuente_oficial=t) for t in ("MTL_CATEGORIES", "MTL_ITEM_CATEGORIES", "PO_LINES")
    ])
    mock_repo = _parchear_repo_gdd(monkeypatch, id_dominio=99)
    mock_repo.resolver_o_crear_servidor.return_value = 1
    mock_repo.resolver_o_crear_bdd.return_value = 10

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.fuentes_insertadas == 3
    tablas = [c.args[1]["nombre_tabla"] for c in mock_repo.insertar_fuente_oficial.call_args_list]
    assert sorted(tablas) == ["MTL_CATEGORIES", "MTL_ITEM_CATEGORIES", "PO_LINES"]


def test_fuente_duplicada_exacta_se_toma_una_vez(monkeypatch):
    """Sin clase en la clave, dos filas que antes solo diferian por clase son
    la misma fuente; si el resto es igual, se inserta una sola vez."""
    staging_repo = _staging(metadata=[_fila_metadata(), _fila_metadata()])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_o_crear_servidor.return_value = 1
    mock_repo.resolver_o_crear_bdd.return_value = 10

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.fuentes_insertadas == 1


def test_fuente_duplicada_con_valores_distintos_aborta_el_dominio(monkeypatch):
    """Caso atributo 349 (Facturacion/Catalogo): misma fuente con fechas
    distintas -> ambiguo, se rechaza en vez de quedarse con la ultima."""
    staging_repo = _staging(metadata=[
        _fila_metadata(fecha_aprobada="31-01-2025"),
        _fila_metadata(fecha_aprobada="18-06-2025"),
    ])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_o_crear_servidor.return_value = 1
    mock_repo.resolver_o_crear_bdd.return_value = 10

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert not resultado.ok
    assert "mas de una vez" in resultado.error
    mock_repo.insertar_fuente_oficial.assert_not_called()


def test_fuente_existente_con_misma_tabla_se_actualiza_no_se_reinserta(monkeypatch):
    staging_repo = _staging(metadata=[_fila_metadata(tabla_fuente_oficial="PO_LINES")])
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=_ATRIBUTO_EXISTENTE)
    mock_repo.resolver_o_crear_servidor.return_value = 1
    mock_repo.resolver_o_crear_bdd.return_value = 10
    mock_repo.fuente_oficial_existentes.return_value = {
        ("CAMPO_A", 10, True, "PO_LINES"): ExistenteVersionado(
            id=77, fecha_aprobacion=datetime.date(2025, 1, 31))
    }
    mock_repo.campos_actuales.return_value = {}

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.fuentes_insertadas == 0 and resultado.fuentes_eliminadas == 0
    mock_repo.insertar_fuente_oficial.assert_not_called()


def test_fuente_oficial_y_consumo_salen_de_hojas_distintas(monkeypatch):
    """2026-10-05: la fuente oficial sale de MetadataTecnica y el consumo de
    MetadataRepositorio. Ningun valor de consumo pasa por el get-or-create de
    servidor/base de datos de la fuente oficial."""
    staging_repo = _staging(
        metadata=[_fila_metadata()],
        repositorio=[_fila_repositorio(
            servidor_foc="Stratio", coleccion_foc="ZB_ZN_TN_CAT",
            tabla_bv_foc="ZP_BP_Acp_Fin_TD_Articulo", nombre_campo_foc="COD_ARTICULO")],
    )
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_o_crear_servidor.side_effect = lambda conn, nombre: {"Servidor de archivos": 1, "Stratio": 2}[nombre]
    mock_repo.resolver_o_crear_bdd.return_value = 10

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.fuentes_insertadas == 1 and resultado.consumos_insertados == 1
    [insercion] = mock_repo.insertar_fuente_oficial.call_args_list
    assert insercion.args[1]["es_fuente_primaria"] is True
    assert insercion.args[1]["nombre_campo"] == "CAMPO_A"
    assert [c.args[2] for c in mock_repo.resolver_o_crear_bdd.call_args_list] == ["BDD_A"]
    mock_repo.resolver_bdd_controlado.assert_called_once()
    assert mock_repo.resolver_bdd_controlado.call_args.args[1:] == (2, "ZB_ZN_TN_CAT")
    assert mock_repo.resolver_tabla_controlada.call_args.args[1:] == (10, "ZP_BP_Acp_Fin_TD_Articulo")


def test_fuente_secundaria_foc_existente_se_da_de_baja(monkeypatch):
    """Una fuente secundaria (es_fuente_primaria=0) que quedo de la logica
    anterior ya no viene del Excel -> ELIMINAR (baja logica) en la carga."""
    staging_repo = _staging(metadata=[_fila_metadata()])
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=_ATRIBUTO_EXISTENTE)
    mock_repo.resolver_o_crear_servidor.return_value = 1
    mock_repo.resolver_o_crear_bdd.return_value = 10
    mock_repo.campos_actuales.return_value = {}
    mock_repo.fuente_oficial_existentes.return_value = {
        ("CAMPO_A", 10, True, "", ""): ExistenteVersionado(id=77, fecha_aprobacion=datetime.date(2025, 1, 31)),
        ("COD_ARTICULO", 34, False, "", ""): ExistenteVersionado(
            id=88, fecha_aprobacion=datetime.date(2025, 1, 31)),
    }

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.fuentes_eliminadas == 1
    mock_repo.eliminar_fuente_oficial.assert_called_once_with(mock_repo.eliminar_fuente_oficial.call_args.args[0], 88)
    mock_repo.insertar_fuente_oficial.assert_not_called()

# --- atributo_fuente_consumo (2026-09-17; REFACTORIZADA 2026-09-18; fuente
# MetadataRepositorio con clase/fecha_aprobacion desde 2026-10-05) ---
#
# Se mergea DENTRO de ejecutar_merge_dominio (misma transaccion que
# atributo/fuente_oficial). coleccion_foc/tabla_bv_foc se resuelven SIEMPRE
# contra catalogos controlados; id_servidor NO se guarda. clase y
# fecha_aprobacion son mutables: UPDATE en sitio si cambian.


def test_consumo_hoja_vacia_no_genera_operaciones(monkeypatch):
    staging_repo = _staging(repositorio=[])
    mock_repo = _parchear_repo_gdd(monkeypatch)

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.consumos_insertados == 0
    mock_repo.insertar_atributo_fuente_consumo.assert_not_called()


def test_consumo_nuevo_resuelve_bdd_y_tabla_controladas_con_clase_y_fecha(monkeypatch):
    """tabla_bv_foc se resuelve SIEMPRE contra gdd.base_datos_fuente_tabla. El
    servidor se resuelve solo como paso intermedio y NO aparece en los
    campos a insertar. clase y fecha_aprobacion (2026-10-05) si."""
    staging_repo = _staging(repositorio=[_fila_repositorio()])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_o_crear_servidor.return_value = 5
    mock_repo.resolver_bdd_controlado.return_value = 10
    mock_repo.resolver_tabla_controlada.return_value = 300
    mock_repo.insertar_atributo_fuente_consumo.return_value = 900
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.consumos_insertados == 1
    conn_usada = engine.begin.return_value.__enter__.return_value
    mock_repo.resolver_bdd_controlado.assert_called_once_with(conn_usada, 5, "BDD_VENTAS")
    mock_repo.resolver_tabla_controlada.assert_called_once_with(conn_usada, 10, "VW_VENTAS")
    campos = mock_repo.insertar_atributo_fuente_consumo.call_args.args[1]
    assert campos == {
        "id_atributo": 555, "id_bdd": 10, "id_tabla": 300, "nombre_campo": "ID_PRODUCTO",
        "clase": "Ventas", "fecha_aprobacion": datetime.date(2025, 6, 18),
    }
    llamadas_consumo = [
        c for c in mock_repo.registrar_bitacora.call_args_list
        if c.args[1] == "atributo_fuente_consumo"
    ]
    assert llamadas_consumo == []


def test_consumo_coleccion_foc_no_encontrada_aborta_el_dominio(monkeypatch):
    staging_repo = _staging(repositorio=[_fila_repositorio(coleccion_foc="NO_EXISTE")])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_bdd_controlado.side_effect = CatalogoNoEncontradoError("no existe")

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert not resultado.ok
    assert "no existe" in resultado.error


def test_consumo_tabla_bv_foc_no_encontrada_aborta_el_dominio(monkeypatch):
    staging_repo = _staging(repositorio=[_fila_repositorio(tabla_bv_foc="NO_EXISTE")])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_tabla_controlada.side_effect = CatalogoNoEncontradoError("no existe")

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert not resultado.ok
    assert "no existe" in resultado.error


def test_consumo_existente_sin_cambios_no_actualiza(monkeypatch):
    staging_repo = _staging(repositorio=[_fila_repositorio()])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_bdd_controlado.return_value = 10
    mock_repo.resolver_tabla_controlada.return_value = 300
    mock_repo.consumo_existentes.return_value = {
        (10, 300, "ID_PRODUCTO", "Ventas"): ExistenteVersionado(id=88, fecha_aprobacion=None)
    }
    mock_repo.campos_actuales.return_value = {"fecha_aprobacion": datetime.date(2025, 6, 18)}

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.consumos_sin_cambios == 1
    assert resultado.consumos_actualizados == 0
    mock_repo.insertar_atributo_fuente_consumo.assert_not_called()
    mock_repo.actualizar_atributo_fuente_consumo.assert_not_called()


def test_consumo_existente_con_otra_fecha_se_actualiza_en_sitio(monkeypatch):
    """Misma clave (destino + clase) y otra fecha_aprobacion: UPDATE de la
    misma fila (mismo id), solo fecha_aprobacion, sin versionar ni bitacora."""
    staging_repo = _staging(repositorio=[_fila_repositorio(fecha_aprobada=datetime.date(2026, 8, 21))])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_bdd_controlado.return_value = 10
    mock_repo.resolver_tabla_controlada.return_value = 300
    mock_repo.consumo_existentes.return_value = {
        (10, 300, "ID_PRODUCTO", "Ventas"): ExistenteVersionado(id=88, fecha_aprobacion=None)
    }
    mock_repo.campos_actuales.return_value = {"fecha_aprobacion": None}

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.consumos_actualizados == 1
    args = mock_repo.actualizar_atributo_fuente_consumo.call_args.args
    assert args[1] == 88
    assert args[2] == {"fecha_aprobacion": datetime.date(2026, 8, 21)}
    mock_repo.insertar_atributo_fuente_consumo.assert_not_called()
    mock_repo.eliminar_atributo_fuente_consumo.assert_not_called()


def test_consumo_cambio_de_clase_es_baja_mas_alta(monkeypatch):
    """Regla R6 (2026-10-06): clase es parte de la clave. Si un destino
    cambia de clase, se da de baja la fila vieja y se inserta una nueva."""
    staging_repo = _staging(repositorio=[_fila_repositorio(clase="Ventas_nueva")])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_bdd_controlado.return_value = 10
    mock_repo.resolver_tabla_controlada.return_value = 300
    mock_repo.consumo_existentes.return_value = {
        (10, 300, "ID_PRODUCTO", "Ventas"): ExistenteVersionado(id=88, fecha_aprobacion=None)
    }

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert (resultado.consumos_eliminados, resultado.consumos_insertados) == (1, 1)
    assert mock_repo.eliminar_atributo_fuente_consumo.call_args.args[1] == 88
    assert mock_repo.insertar_atributo_fuente_consumo.call_args.args[1]["clase"] == "Ventas_nueva"
    mock_repo.actualizar_atributo_fuente_consumo.assert_not_called()


def test_consumo_mismo_destino_en_dos_clases_se_insertan_dos(monkeypatch):
    staging_repo = _staging(repositorio=[_fila_repositorio(clase="Ventas"), _fila_repositorio(clase="Catalogo")])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_bdd_controlado.return_value = 10
    mock_repo.resolver_tabla_controlada.return_value = 300

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.consumos_insertados == 2
    clases = sorted(c.args[1]["clase"] for c in mock_repo.insertar_atributo_fuente_consumo.call_args_list)
    assert clases == ["Catalogo", "Ventas"]


def test_consumo_ausente_del_excel_se_da_de_baja(monkeypatch):
    """El destino de consumo ya no aparece en MetadataRepositorio (incluida
    la hoja sin filas, decision 2026-10-05) -- baja logica."""
    staging_repo = _staging(repositorio=[])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.consumo_existentes.return_value = {
        (10, 300, "ID_PRODUCTO"): ExistenteVersionado(id=88, fecha_aprobacion=None)
    }

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.consumos_eliminados == 1
    mock_repo.eliminar_atributo_fuente_consumo.assert_called_once()
    assert mock_repo.eliminar_atributo_fuente_consumo.call_args.args[1] == 88


def test_consumo_se_agrupa_por_atributo_dos_filas_dos_destinos(monkeypatch):
    """Un atributo puede tener mas de un destino de consumo, repitiendo
    codigo_dominio_atributo en varias filas."""
    staging_repo = _staging(repositorio=[
        _fila_repositorio(servidor_foc="BI01", tabla_bv_foc="VW_VENTAS", nombre_campo_foc="ID_PRODUCTO"),
        _fila_repositorio(servidor_foc="BI02", tabla_bv_foc="VW_REPORTES", nombre_campo_foc="COD_PRODUCTO"),
    ])
    mock_repo = _parchear_repo_gdd(monkeypatch)
    mock_repo.resolver_o_crear_servidor.return_value = 7

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.consumos_insertados == 2
    assert mock_repo.insertar_atributo_fuente_consumo.call_count == 2


def test_dominio_no_encontrado_aborta_solo_ese_dominio(monkeypatch, staging_repo_vacio):
    mock_repo = MagicMock()
    mock_repo.resolver_dominio_id.side_effect = CatalogoNoEncontradoError("no existe")
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_dominio(engine, staging_repo_vacio, "ADS")

    assert not resultado.ok
    assert "no existe" in resultado.error
    assert resultado.atributos_insertados == 0


# --- ejecutar_merge_investigacion_dominio: funcion aparte, transaccion aparte
# (no comparte fixtures con ejecutar_merge_dominio -- gdd.investigacion no
# tiene FK hacia atributo/fuente_oficial). ---


def _fila_investigacion(**overrides) -> dict:
    base = {
        "codigo_dominio": "ADS",
        "clasificacion": "Normativas e instructivos",
        "nombre": "Código de comercio",
        "descripcion": "Rige las obligaciones de los comerciantes.",
        "referencia_normativa": "Resolución de la Superintendencia de Compañías 6.",
    }
    base.update(overrides)
    return base


def _parchear_repo_investigacion(monkeypatch, *, id_dominio=99, existentes=None):
    mock_repo = MagicMock()
    mock_repo.resolver_dominio_id.return_value = id_dominio
    mock_repo.resolver_catalogo_controlado.return_value = 7
    mock_repo.investigacion_existentes.return_value = existentes or {}
    mock_repo.insertar_investigacion.return_value = 555
    mock_repo.campos_actuales.return_value = {}
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    return mock_repo


def test_investigacion_nueva_se_inserta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_investigacion()]
    mock_repo = _parchear_repo_investigacion(monkeypatch)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_investigacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.insertadas == 1
    assert resultado.actualizadas == 0
    assert resultado.eliminadas == 0
    assert mock_repo.insertar_investigacion.call_args.args[1] == {
        "id_dominio": 99,
        "codigo_dominio": "ADS",
        "id_clasificacion": 7,
        "nombre": "Código de comercio",
        "descripcion": "Rige las obligaciones de los comerciantes.",
        "referencia_normativa": "Resolución de la Superintendencia de Compañías 6.",
    }
    mock_repo.actualizar_investigacion.assert_not_called()
    mock_repo.eliminar_investigacion.assert_not_called()


def test_investigacion_existente_con_cambios_se_actualiza_in_place(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_investigacion(descripcion="Descripcion nueva")]
    existentes = {(7, "Código de comercio"): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_investigacion(monkeypatch, existentes=existentes)
    # lo que hay hoy en BD (distinto a lo que trae el Excel -> hay cambio real)
    mock_repo.campos_actuales.return_value = {
        "id_clasificacion": 7, "descripcion": "Descripcion vieja",
        "referencia_normativa": "Resolución de la Superintendencia de Compañías 6.",
    }
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_investigacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.actualizadas == 1
    assert resultado.sin_cambios == 0
    assert resultado.insertadas == 0
    mock_repo.actualizar_investigacion.assert_called_once()
    assert mock_repo.actualizar_investigacion.call_args.args[1] == 42
    # NO se inserta una fila nueva ni se da de baja la existente -- UPDATE in-place
    mock_repo.insertar_investigacion.assert_not_called()
    mock_repo.eliminar_investigacion.assert_not_called()


def test_investigacion_existente_sin_cambios_no_actualiza(monkeypatch):
    """El bug real que detecto el usuario probando la version anterior
    (reemplazo completo por dominio): correr el merge varias veces al dia
    sin cambios en el Excel no debe tocar filas que ya estan iguales en BD.
    """
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_investigacion()]
    existentes = {(7, "Código de comercio"): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_investigacion(monkeypatch, existentes=existentes)
    # lo que hay hoy en BD ya coincide con lo que trae el Excel
    mock_repo.campos_actuales.return_value = {
        "id_clasificacion": 7, "descripcion": "Rige las obligaciones de los comerciantes.",
        "referencia_normativa": "Resolución de la Superintendencia de Compañías 6.",
    }
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_investigacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.sin_cambios == 1
    assert resultado.actualizadas == 0
    mock_repo.actualizar_investigacion.assert_not_called()
    mock_repo.insertar_investigacion.assert_not_called()
    mock_repo.eliminar_investigacion.assert_not_called()


def test_investigacion_solo_referencia_normativa_distinta_se_actualiza(monkeypatch):
    # referencia_normativa es mutable igual que descripcion -- un cambio
    # solo ahi (mismo resto de campos) debe disparar ACTUALIZAR.
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_investigacion(referencia_normativa="Referencia nueva.")]
    existentes = {(7, "Código de comercio"): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_investigacion(monkeypatch, existentes=existentes)
    mock_repo.campos_actuales.return_value = {
        "id_clasificacion": 7, "descripcion": "Rige las obligaciones de los comerciantes.",
        "referencia_normativa": "Referencia vieja.",
    }
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_investigacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.actualizadas == 1
    assert resultado.sin_cambios == 0
    mock_repo.actualizar_investigacion.assert_called_once()


def test_investigacion_ausente_del_excel_se_da_de_baja(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = []  # el Excel ya no trae esta fila
    existentes = {(7, "Código de comercio"): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_investigacion(monkeypatch, existentes=existentes)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_investigacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.eliminadas == 1
    mock_repo.eliminar_investigacion.assert_called_once()
    assert mock_repo.eliminar_investigacion.call_args.args[1] == 42
    mock_repo.insertar_investigacion.assert_not_called()
    mock_repo.actualizar_investigacion.assert_not_called()


def test_investigacion_dominio_no_encontrado_aborta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_investigacion()]

    mock_repo = MagicMock()
    mock_repo.resolver_dominio_id.side_effect = CatalogoNoEncontradoError("no existe")
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_investigacion_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    assert "no existe" in resultado.error
    mock_repo.insertar_investigacion.assert_not_called()


def test_investigacion_clasificacion_desconocida_aborta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_investigacion(clasificacion="Inventada")]

    mock_repo = _parchear_repo_investigacion(monkeypatch)
    mock_repo.resolver_catalogo_controlado.side_effect = CatalogoNoEncontradoError(
        "gdd.cat_clasificacion_investigacion: no existe ninguna fila con nombre_clasificacion = 'Inventada'."
    )
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_investigacion_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    assert "Inventada" in resultado.error
    mock_repo.insertar_investigacion.assert_not_called()


def _clasificacion_por_texto(ids: dict):
    def resolver(conn, tabla, columna, valor):
        return ids[valor]
    return resolver


def test_investigacion_concepto_y_termino_mismo_nombre_son_dos_registros(monkeypatch):
    """[GDD-09, D2] Clave (dominio, clasificacion, nombre): un Concepto y un
    Termino con el mismo nombre se insertan los dos. Con la clave vieja
    (dominio, nombre) el segundo pisaba al primero (caso real CND)."""
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [
        _fila_investigacion(clasificacion="Término", nombre="Transacciones consultivas"),
        _fila_investigacion(clasificacion="Concepto", nombre="Transacciones consultivas"),
    ]
    mock_repo = _parchear_repo_investigacion(monkeypatch)
    mock_repo.resolver_catalogo_controlado.side_effect = _clasificacion_por_texto(
        {"Término": 5, "Concepto": 7})
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_investigacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.insertadas == 2
    assert resultado.advertencias == []
    insertadas = sorted(c.args[1]["id_clasificacion"] for c in mock_repo.insertar_investigacion.call_args_list)
    assert insertadas == [5, 7]


def test_investigacion_repetido_en_misma_clasificacion_toma_la_primera_y_avisa(monkeypatch):
    """[GDD-09, D3] No bloquea: se toma la primera fila y se avisa."""
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [
        _fila_investigacion(clasificacion="Concepto", nombre="Transacciones de servicios",
                            descripcion="Primera"),
        _fila_investigacion(clasificacion="Concepto", nombre="Transacciones de servicios",
                            descripcion="Segunda"),
    ]
    mock_repo = _parchear_repo_investigacion(monkeypatch)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_investigacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.insertadas == 1
    assert mock_repo.insertar_investigacion.call_args.args[1]["descripcion"] == "Primera"
    assert len(resultado.advertencias) == 1
    assert "Transacciones de servicios" in resultado.advertencias[0]


def test_investigacion_cambio_de_clasificacion_es_baja_y_alta(monkeypatch):
    """[GDD-09] La clasificacion es parte de la clave: si cambia, el registro
    viejo se da de baja y se inserta uno nuevo (ya no es UPDATE)."""
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_investigacion(clasificacion="Concepto")]
    existentes = {(5, "Código de comercio"): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_investigacion(monkeypatch, existentes=existentes)
    mock_repo.resolver_catalogo_controlado.side_effect = _clasificacion_por_texto({"Concepto": 7})
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_investigacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert (resultado.insertadas, resultado.eliminadas, resultado.actualizadas) == (1, 1, 0)
    assert mock_repo.eliminar_investigacion.call_args.args[1] == 42


def test_investigacion_fila_sin_nombre_aborta_antes_de_tocar_bd(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_investigacion(nombre=None)]

    mock_repo = MagicMock()
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_investigacion_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    mock_repo.resolver_dominio_id.assert_not_called()


# --- ejecutar_merge_estructura_dominio: funcion aparte, transaccion aparte
# (no comparte fixtures con ejecutar_merge_dominio/investigacion --
# gdd.dominio_responsable no tiene FK hacia esas tablas). ---


def _fila_estructura(**overrides) -> dict:
    base = {
        "codigo_dominio": "ADS",
        "rol": "Dueño de Dominio",
        "area": "Tribu Producto Banca Relacional",
        "codigo_plaza": "1000921",
        "nombre_plaza": "Dueño de Producto Sr",
        "nombre_responsable": "Xavier Santiago Cabrera Rivadeneira",
        "fecha_aprobada": datetime.date(2024, 5, 10),
    }
    base.update(overrides)
    return base


def _parchear_repo_estructura(monkeypatch, *, id_dominio=99, existentes=None):
    mock_repo = MagicMock()
    mock_repo.resolver_dominio_id.return_value = id_dominio
    mock_repo.resolver_catalogo_controlado.return_value = 7
    mock_repo.dominio_responsable_existentes.return_value = existentes or {}
    mock_repo.dominio_responsable_sobrantes.return_value = []
    mock_repo.insertar_dominio_responsable.return_value = 555
    mock_repo.campos_actuales.return_value = {}
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    return mock_repo


def test_estructura_nueva_se_inserta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_estructura()]
    mock_repo = _parchear_repo_estructura(monkeypatch)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_estructura_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.insertadas == 1
    assert resultado.actualizadas == 0
    assert resultado.eliminadas == 0
    assert mock_repo.insertar_dominio_responsable.call_args.args[1] == {
        "id_dominio": 99,
        "id_rol": 7,
        "area": "Tribu Producto Banca Relacional",
        "codigo_plaza": "1000921",
        "nombre_plaza": "Dueño de Producto Sr",
        "nombre_responsable": "Xavier Santiago Cabrera Rivadeneira",
        "fecha_aprobada": datetime.date(2024, 5, 10),
    }
    mock_repo.actualizar_dominio_responsable.assert_not_called()
    mock_repo.eliminar_dominio_responsable.assert_not_called()


def test_estructura_existente_con_cambios_se_actualiza_in_place(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_estructura(nombre_responsable="Otra Persona")]
    existentes = {"1000921": ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_estructura(monkeypatch, existentes=existentes)
    # lo que hay hoy en BD (distinto a lo que trae el Excel -> hay cambio real)
    mock_repo.campos_actuales.return_value = {
        "id_rol": 7,
        "area": "Tribu Producto Banca Relacional",
        "nombre_plaza": "Dueño de Producto Sr",
        "nombre_responsable": "Xavier Santiago Cabrera Rivadeneira",
        "fecha_aprobada": datetime.date(2024, 5, 10),
    }
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_estructura_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.actualizadas == 1
    assert resultado.sin_cambios == 0
    assert resultado.insertadas == 0
    mock_repo.actualizar_dominio_responsable.assert_called_once()
    assert mock_repo.actualizar_dominio_responsable.call_args.args[1] == 42
    # NO se inserta una fila nueva ni se da de baja la existente -- UPDATE in-place
    mock_repo.insertar_dominio_responsable.assert_not_called()
    mock_repo.eliminar_dominio_responsable.assert_not_called()


def test_estructura_existente_sin_cambios_no_actualiza(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_estructura()]
    existentes = {"1000921": ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_estructura(monkeypatch, existentes=existentes)
    # lo que hay hoy en BD ya coincide con lo que trae el Excel
    mock_repo.campos_actuales.return_value = {
        "id_rol": 7,
        "area": "Tribu Producto Banca Relacional",
        "nombre_plaza": "Dueño de Producto Sr",
        "nombre_responsable": "Xavier Santiago Cabrera Rivadeneira",
        "fecha_aprobada": datetime.date(2024, 5, 10),
    }
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_estructura_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.sin_cambios == 1
    assert resultado.actualizadas == 0
    mock_repo.actualizar_dominio_responsable.assert_not_called()
    mock_repo.insertar_dominio_responsable.assert_not_called()
    mock_repo.eliminar_dominio_responsable.assert_not_called()


def test_estructura_ausente_del_excel_se_da_de_baja(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = []  # el Excel ya no trae esta plaza
    existentes = {"1000921": ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_estructura(monkeypatch, existentes=existentes)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_estructura_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.eliminadas == 1
    mock_repo.eliminar_dominio_responsable.assert_called_once()
    assert mock_repo.eliminar_dominio_responsable.call_args.args[1] == 42
    mock_repo.insertar_dominio_responsable.assert_not_called()
    mock_repo.actualizar_dominio_responsable.assert_not_called()


def test_estructura_dominio_no_encontrado_aborta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_estructura()]

    mock_repo = MagicMock()
    mock_repo.resolver_dominio_id.side_effect = CatalogoNoEncontradoError("no existe")
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_estructura_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    assert "no existe" in resultado.error
    mock_repo.insertar_dominio_responsable.assert_not_called()


def test_estructura_rol_desconocido_aborta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_estructura(rol="Rol Inventado")]

    mock_repo = _parchear_repo_estructura(monkeypatch)
    mock_repo.resolver_catalogo_controlado.side_effect = CatalogoNoEncontradoError(
        "gdd.cat_rol: no existe ninguna fila con nombre_rol = 'Rol Inventado'."
    )
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_estructura_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    assert "Rol Inventado" in resultado.error
    mock_repo.insertar_dominio_responsable.assert_not_called()


def test_estructura_fila_sin_codigo_plaza_aborta_antes_de_tocar_bd(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_estructura(codigo_plaza=None)]

    mock_repo = MagicMock()
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_estructura_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    mock_repo.resolver_dominio_id.assert_not_called()


def test_estructura_plaza_repetida_con_otra_persona_aborta_sin_tocar_bd(monkeypatch):
    """Regresion GDD-01 (v0.14.3, casos reales ATH/GCR/GDC/SMC): el Excel trae
    la misma plaza dos veces con personas distintas. Antes el merge guardaba
    la ultima fila y descartaba la otra sin avisar; ahora es un error claro
    (decision del usuario: una plaza tiene un solo responsable)."""
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [
        _fila_estructura(),
        _fila_estructura(nombre_responsable="Otra Persona"),
        _fila_estructura(codigo_plaza="2000"),
    ]
    mock_repo = _parchear_repo_estructura(monkeypatch)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_estructura_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    assert "codigo_plaza 1000921" in resultado.error
    assert "Otra Persona" not in resultado.error  # sin nombres de personas en el mensaje
    mock_repo.resolver_dominio_id.assert_not_called()
    mock_repo.insertar_dominio_responsable.assert_not_called()


def test_estructura_fila_repetida_identica_se_toma_una_vez(monkeypatch):
    """Caso real TRA: la misma fila dos veces (misma persona y datos) no es un
    error; se inserta una sola vez."""
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_estructura(), _fila_estructura()]
    mock_repo = _parchear_repo_estructura(monkeypatch)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_estructura_dominio(engine, staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.insertadas == 1
    mock_repo.insertar_dominio_responsable.assert_called_once()


def test_estructura_plaza_repetida_en_gdd_da_de_baja_las_sobrantes(monkeypatch):
    """Regresion GDD-01 (caso real CND, plaza 41376, ids 5 y 63): gdd ya tiene
    dos responsables activos con la misma plaza. El merge compara contra el
    mas reciente (63) y da de baja el otro (5); antes el 5 quedaba activo
    para siempre."""
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_estructura(codigo_plaza="41376")]
    existentes = {"41376": ExistenteVersionado(id=63, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_estructura(monkeypatch, existentes=existentes)
    mock_repo.dominio_responsable_sobrantes.return_value = [5]
    mock_repo.campos_actuales.return_value = {
        "id_rol": 7,
        "area": "Tribu Producto Banca Relacional",
        "nombre_plaza": "Dueño de Producto Sr",
        "nombre_responsable": "Xavier Santiago Cabrera Rivadeneira",
        "fecha_aprobada": datetime.date(2024, 5, 10),
    }
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_estructura_dominio(engine, staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.eliminadas == 1
    assert resultado.sin_cambios == 1
    conn_usada = engine.begin.return_value.__enter__.return_value
    mock_repo.dominio_responsable_sobrantes.assert_called_once_with(conn_usada, 99)
    mock_repo.eliminar_dominio_responsable.assert_called_once_with(conn_usada, 5)
    mock_repo.insertar_dominio_responsable.assert_not_called()


# --- ejecutar_merge_respaldos_dominio: funcion aparte, transaccion aparte
# (no comparte fixtures con ejecutar_merge_dominio/investigacion/estructura
# -- gdd.respaldo no tiene FK hacia esas tablas). A diferencia de esas, la
# clave natural incluye la parte resuelta contra catalogo (id_tipo_respaldo),
# ver _clave_respaldo. ---

_ENLACE = "https://ejemplo.atlassian.net/wiki/spaces/DEMO/pages/1000"


def _fila_respaldo(**overrides) -> dict:
    base = {
        "codigo_dominio": "ADS",
        "tipo_respaldo": "Correo",
        "enlace_respaldo": _ENLACE,
        "observaciones": "Ninguna",
        "fecha_aprobada": "2026/15/09",
    }
    base.update(overrides)
    return base


def _parchear_repo_respaldos(monkeypatch, *, id_dominio=99, id_tipo_respaldo=7, existentes=None):
    mock_repo = MagicMock()
    mock_repo.resolver_dominio_id.return_value = id_dominio
    mock_repo.resolver_catalogo_controlado.return_value = id_tipo_respaldo
    mock_repo.respaldo_existentes.return_value = existentes or {}
    mock_repo.insertar_respaldo.return_value = 555
    mock_repo.campos_actuales.return_value = {}
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    return mock_repo


def test_respaldo_nuevo_se_inserta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_respaldo()]
    mock_repo = _parchear_repo_respaldos(monkeypatch)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_respaldos_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.insertadas == 1
    assert resultado.actualizadas == 0
    assert resultado.eliminadas == 0
    assert mock_repo.insertar_respaldo.call_args.args[1] == {
        "id_dominio": 99,
        "codigo_dominio": "ADS",
        "id_tipo_respaldo": 7,
        "enlace_respaldo": _ENLACE,
        "observaciones": "Ninguna",
        "fecha_aprobada": "2026/15/09",
    }
    mock_repo.actualizar_respaldo.assert_not_called()
    mock_repo.eliminar_respaldo.assert_not_called()


def test_respaldo_mismo_enlace_distinto_tipo_no_colisiona(monkeypatch):
    # El caso real del Excel: 2 filas con el MISMO enlace_respaldo,
    # diferenciadas solo por tipo_respaldo -- deben generar 2 inserts, no 1.
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [
        _fila_respaldo(tipo_respaldo="Correo"),
        _fila_respaldo(tipo_respaldo="Minuta"),
    ]
    mock_repo = _parchear_repo_respaldos(monkeypatch)
    # cada tipo_respaldo resuelve a un id distinto en gdd.cat_tipo_respaldo
    mock_repo.resolver_catalogo_controlado.side_effect = [7, 8]
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_respaldos_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.insertadas == 2
    assert mock_repo.insertar_respaldo.call_count == 2


def test_respaldo_existente_con_cambios_se_actualiza_in_place(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_respaldo(observaciones="Observacion nueva")]
    existentes = {(7, _ENLACE): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_respaldos(monkeypatch, existentes=existentes)
    mock_repo.campos_actuales.return_value = {
        "observaciones": "Ninguna", "fecha_aprobada": "2026/15/09",
    }
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_respaldos_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.actualizadas == 1
    assert resultado.sin_cambios == 0
    assert resultado.insertadas == 0
    mock_repo.actualizar_respaldo.assert_called_once()
    assert mock_repo.actualizar_respaldo.call_args.args[1] == 42
    mock_repo.insertar_respaldo.assert_not_called()
    mock_repo.eliminar_respaldo.assert_not_called()


def test_respaldo_existente_sin_cambios_no_actualiza(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_respaldo()]
    existentes = {(7, _ENLACE): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_respaldos(monkeypatch, existentes=existentes)
    mock_repo.campos_actuales.return_value = {
        "observaciones": "Ninguna", "fecha_aprobada": "2026/15/09",
    }
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_respaldos_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.sin_cambios == 1
    assert resultado.actualizadas == 0
    mock_repo.actualizar_respaldo.assert_not_called()
    mock_repo.insertar_respaldo.assert_not_called()
    mock_repo.eliminar_respaldo.assert_not_called()


def test_respaldo_ausente_del_excel_se_da_de_baja(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = []
    existentes = {(7, _ENLACE): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_respaldos(monkeypatch, existentes=existentes)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_respaldos_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.eliminadas == 1
    mock_repo.eliminar_respaldo.assert_called_once()
    assert mock_repo.eliminar_respaldo.call_args.args[1] == 42
    mock_repo.insertar_respaldo.assert_not_called()
    mock_repo.actualizar_respaldo.assert_not_called()


def test_respaldo_dominio_no_encontrado_aborta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_respaldo()]

    mock_repo = MagicMock()
    mock_repo.resolver_dominio_id.side_effect = CatalogoNoEncontradoError("no existe")
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_respaldos_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    assert "no existe" in resultado.error
    mock_repo.insertar_respaldo.assert_not_called()


def test_respaldo_tipo_desconocido_aborta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_respaldo(tipo_respaldo="Tipo Inventado")]

    mock_repo = _parchear_repo_respaldos(monkeypatch)
    mock_repo.resolver_catalogo_controlado.side_effect = CatalogoNoEncontradoError(
        "gdd.cat_tipo_respaldo: no existe ninguna fila con nombre_tipo_respaldo = 'Tipo Inventado'."
    )
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_respaldos_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    assert "Tipo Inventado" in resultado.error
    mock_repo.insertar_respaldo.assert_not_called()


def test_respaldo_fila_sin_enlace_aborta_antes_de_tocar_bd(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer.return_value = [_fila_respaldo(enlace_respaldo=None)]

    mock_repo = MagicMock()
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_respaldos_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    mock_repo.resolver_dominio_id.assert_not_called()


def _fila_plan_remediacion(**overrides) -> dict:
    base = {
        "codigo_dominio_atributo": "ADS-4",
        "dimension": "Implementación",
        "categoria": "Registro de modelos analíticos",
        "fuente_oficial_sistema": "Bancs",
        "tipo_plan": "Tecnológico",
        "categoria_plan": "Ajusta Aplicaciones",
        "subcategoria_plan": "Ajusta Aplicaciones",
        "priorizacion": "1",
        "id_problema": "PR1",
        "estado_actual": "Alertado",
        "fecha_identificacion": datetime.date(2025, 9, 15),
        "fecha_finalizacion_definitiva": datetime.date(2026, 1, 30),
        "descripcion_causa_raíz": "Una causa cualquiera.",
        "persona_responsable_ejecución_plan_remediación": "Sebastian Tamayo, Santiago Hidalgo",
        "dependencias": "Cambio del servicio de actualización en OnBoard y SIMA",
        "observacion": None,
        "acciones_resolucion_corto_plazo": "Accion de corto plazo.",
        "acciones_resolucion_definitivo": "Accion definitiva.",
        "avance": "70",
        "fecha_ultima_modificacion": datetime.date(2026, 3, 15),
        "siro": "4566546546",
    }
    base.update(overrides)
    return base


_CAMPOS_MUTABLES_PLAN_REMEDIACION = {
    "id_dimension": 1,
    "categoria": "Registro de modelos analíticos",
    "fuente_oficial_sistema": "Bancs",
    "id_tipo_plan": 1,
    "id_categoria_plan": 1,
    "id_sub_categoria_plan": 1,
    "priorizacion": "1",
    "id_estado_plan": 1,
    "fecha_identificacion": datetime.date(2025, 9, 15),
    "fecha_finalizacion_definitiva": datetime.date(2026, 1, 30),
    "descripcion_causa_raiz": "Una causa cualquiera.",
    "persona_responsable": "Sebastian Tamayo, Santiago Hidalgo",
    "dependencias": "Cambio del servicio de actualización en OnBoard y SIMA",
    "observacion": None,
    "acciones_corto_plazo": "Accion de corto plazo.",
    "acciones_definitivo": "Accion definitiva.",
    "avance": 70,
    "fecha_ultima_modificacion": datetime.date(2026, 3, 15),
    "siro": "4566546546",
}


def _parchear_repo_plan_remediacion(monkeypatch, *, id_atributo=321, existentes=None):
    mock_repo = MagicMock()
    mock_repo.resolver_atributo_por_codigo.return_value = id_atributo
    mock_repo.resolver_catalogo_controlado.return_value = 1
    mock_repo.plan_remediacion_existentes.return_value = existentes or {}
    mock_repo.insertar_plan_remediacion.return_value = 555
    mock_repo.campos_actuales.return_value = {}
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    return mock_repo


def test_plan_remediacion_nuevo_se_inserta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer_por_prefijo.return_value = [_fila_plan_remediacion()]
    mock_repo = _parchear_repo_plan_remediacion(monkeypatch)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_plan_remediacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.insertadas == 1
    assert resultado.actualizadas == 0
    assert resultado.eliminadas == 0
    staging_repo.leer_por_prefijo.assert_called_once_with(
        "staging.plan_remediacion", "codigo_dominio_atributo", "ADS"
    )
    campos = mock_repo.insertar_plan_remediacion.call_args.args[1]
    assert campos == {
        "id_atributo": 321,
        "codigo_dominio": "ADS",
        "codigo_dominio_atributo": "ADS-4",
        "id_problema": "PR1",
        **_CAMPOS_MUTABLES_PLAN_REMEDIACION,
    }
    mock_repo.actualizar_plan_remediacion.assert_not_called()
    mock_repo.eliminar_plan_remediacion.assert_not_called()


def test_plan_remediacion_existente_con_cambios_se_actualiza_in_place(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer_por_prefijo.return_value = [_fila_plan_remediacion(avance="80")]
    existentes = {("ADS-4", "PR1"): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_plan_remediacion(monkeypatch, existentes=existentes)
    mock_repo.campos_actuales.return_value = {"id_atributo": 321, **_CAMPOS_MUTABLES_PLAN_REMEDIACION}
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_plan_remediacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.actualizadas == 1
    assert resultado.sin_cambios == 0
    assert resultado.insertadas == 0
    mock_repo.actualizar_plan_remediacion.assert_called_once()
    assert mock_repo.actualizar_plan_remediacion.call_args.args[1] == 42
    campos_actualizados = mock_repo.actualizar_plan_remediacion.call_args.args[2]
    assert campos_actualizados["avance"] == 80
    # codigo_dominio/codigo_dominio_atributo/id_problema son la clave -- no
    # van en el UPDATE. id_atributo SI (v0.14.1, BL-04): liga el plan a la
    # version vigente del atributo (aqui no cambia: 321).
    assert campos_actualizados["id_atributo"] == 321
    assert "codigo_dominio" not in campos_actualizados
    assert "codigo_dominio_atributo" not in campos_actualizados
    assert "id_problema" not in campos_actualizados
    mock_repo.insertar_plan_remediacion.assert_not_called()
    mock_repo.eliminar_plan_remediacion.assert_not_called()


def test_plan_remediacion_ligado_a_version_vieja_se_religa_a_la_vigente(monkeypatch):
    """Regresion BL-04 (v0.14.1, caso real ATH): el plan existe y sus campos
    no cambiaron, pero apunta a la version 1 del atributo (id 100, dada de
    baja por un REEMPLAZAR). resolver_atributo_por_codigo devuelve la version
    activa (321): el merge debe actualizar id_atributo."""
    staging_repo = MagicMock()
    staging_repo.leer_por_prefijo.return_value = [_fila_plan_remediacion()]
    existentes = {("ADS-4", "PR1"): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_plan_remediacion(monkeypatch, id_atributo=321, existentes=existentes)
    mock_repo.campos_actuales.return_value = {"id_atributo": 100, **_CAMPOS_MUTABLES_PLAN_REMEDIACION}
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_plan_remediacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.actualizadas == 1
    assert resultado.sin_cambios == 0
    # campos_actuales debe pedir id_atributo para poder compararlo.
    assert "id_atributo" in list(mock_repo.campos_actuales.call_args.args[3])
    mock_repo.actualizar_plan_remediacion.assert_called_once()
    assert mock_repo.actualizar_plan_remediacion.call_args.args[1] == 42
    assert mock_repo.actualizar_plan_remediacion.call_args.args[2]["id_atributo"] == 321
    mock_repo.insertar_plan_remediacion.assert_not_called()
    mock_repo.eliminar_plan_remediacion.assert_not_called()


def test_plan_remediacion_existente_sin_cambios_no_actualiza(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer_por_prefijo.return_value = [_fila_plan_remediacion()]
    existentes = {("ADS-4", "PR1"): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_plan_remediacion(monkeypatch, existentes=existentes)
    mock_repo.campos_actuales.return_value = {"id_atributo": 321, **_CAMPOS_MUTABLES_PLAN_REMEDIACION}
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_plan_remediacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.sin_cambios == 1
    assert resultado.actualizadas == 0
    mock_repo.actualizar_plan_remediacion.assert_not_called()
    mock_repo.insertar_plan_remediacion.assert_not_called()
    mock_repo.eliminar_plan_remediacion.assert_not_called()


def test_plan_remediacion_ausente_del_excel_se_da_de_baja(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer_por_prefijo.return_value = []
    existentes = {("ADS-4", "PR1"): ExistenteVersionado(id=42, fecha_aprobacion=None)}
    mock_repo = _parchear_repo_plan_remediacion(monkeypatch, existentes=existentes)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_plan_remediacion_dominio(engine, staging_repo, "ADS")

    assert resultado.ok
    assert resultado.eliminadas == 1
    mock_repo.eliminar_plan_remediacion.assert_called_once()
    assert mock_repo.eliminar_plan_remediacion.call_args.args[1] == 42
    mock_repo.insertar_plan_remediacion.assert_not_called()
    mock_repo.actualizar_plan_remediacion.assert_not_called()


def test_plan_remediacion_atributo_no_encontrado_aborta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer_por_prefijo.return_value = [_fila_plan_remediacion()]

    mock_repo = MagicMock()
    mock_repo.plan_remediacion_existentes.return_value = {}
    mock_repo.resolver_atributo_por_codigo.side_effect = CatalogoNoEncontradoError(
        "gdd.atributo: no existe una fila activa con codigo_dominio='ADS', codigo_atributo=4."
    )
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_plan_remediacion_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    assert "codigo_atributo=4" in resultado.error
    mock_repo.insertar_plan_remediacion.assert_not_called()


def test_plan_de_atributo_quitado_del_excel_aborta_con_mensaje_claro(monkeypatch):
    """BL-05 (v0.14.1), decision del usuario: si el Excel quita el atributo
    de DetalleAtributos y deja su plan, el merge de planes del dominio sigue
    abortando (la cascada ya dio de baja el plan en la transaccion del
    atributo), pero el error dice que plan es y que hacer."""
    staging_repo = MagicMock()
    staging_repo.leer_por_prefijo.return_value = [
        _fila_plan_remediacion(),
        _fila_plan_remediacion(codigo_dominio_atributo="ADS-5", id_problema="PR2"),
    ]
    mock_repo = _parchear_repo_plan_remediacion(monkeypatch)

    def _resolver(conn, codigo_dominio, codigo_atributo):
        # ADS-4 ya no tiene version activa; ADS-5 si.
        if codigo_atributo == 5:
            return 321
        raise CatalogoNoEncontradoError(
            f"gdd.atributo: no existe una fila activa con codigo_dominio='{codigo_dominio}', "
            f"codigo_atributo={codigo_atributo}."
        )

    mock_repo.resolver_atributo_por_codigo.side_effect = _resolver
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_plan_remediacion_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    assert "PlanDeRemediacion ADS-4 (id_problema PR1)" in resultado.error
    assert "quitar tambien el plan" in resultado.error
    assert "codigo_atributo=4" in resultado.error
    # Todo o nada: la excepcion sale del bloque `with engine.begin()`, asi que
    # la transaccion de planes del dominio se revierte completa.
    exc_type = engine.begin.return_value.__exit__.call_args.args[0]
    assert exc_type is CatalogoNoEncontradoError


def test_plan_remediacion_catalogo_desconocido_aborta(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer_por_prefijo.return_value = [_fila_plan_remediacion(estado_actual="Inventado")]

    mock_repo = _parchear_repo_plan_remediacion(monkeypatch)
    mock_repo.resolver_catalogo_controlado.side_effect = CatalogoNoEncontradoError(
        "gdd.cat_estado_plan: no existe ninguna fila con nombre_estado_plan = 'Inventado'."
    )
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_plan_remediacion_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    assert "Inventado" in resultado.error
    mock_repo.insertar_plan_remediacion.assert_not_called()


def test_plan_remediacion_fila_sin_id_problema_aborta_antes_de_tocar_bd(monkeypatch):
    staging_repo = MagicMock()
    staging_repo.leer_por_prefijo.return_value = [_fila_plan_remediacion(id_problema=None)]

    mock_repo = MagicMock()
    monkeypatch.setattr(carga_gdd, "repo", mock_repo)
    engine = MagicMock()

    resultado = carga_gdd.ejecutar_merge_plan_remediacion_dominio(engine, staging_repo, "ADS")

    assert not resultado.ok
    mock_repo.plan_remediacion_existentes.assert_not_called()
    mock_repo.resolver_atributo_por_codigo.assert_not_called()



# --- Regla T2 (2026-10-06, opcion B): formula_calculo distingue fuentes ---


def _fuente_cli125(formula, **kw):
    return _fila_metadata(codigo_dominio_atributo="ADS-1", servidor_fuente_oficial="PPRD",
                          base_datos_fuente_oficial="T06TC002", tabla_fuente_oficial="-",
                          nombre_campo_fuente_oficial="DEL_REGISTRO", formula_calculo=formula, **kw)


def _repo_fuentes(monkeypatch, existentes=None, version=("1", None)):
    mock_repo = _parchear_repo_gdd(monkeypatch, existentes_atributo=_ATRIBUTO_EXISTENTE)
    mock_repo.resolver_o_crear_servidor.return_value = 1
    mock_repo.resolver_o_crear_bdd.return_value = 10
    mock_repo.fuente_oficial_existentes.return_value = existentes or {}
    mock_repo.version_release_fuente_oficial.return_value = version
    mock_repo.campos_actuales.return_value = {}
    return mock_repo


def test_misma_fuente_con_dos_formulas_se_insertan_dos(monkeypatch):
    """Caso real CLI-125: misma fuente, formula distinta -> 2 registros."""
    staging_repo = _staging(metadata=[_fuente_cli125("SI X=1 ENTONCES 'S'"), _fuente_cli125("SUMA(Y)")])
    mock_repo = _repo_fuentes(monkeypatch)

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.fuentes_insertadas == 2
    formulas = sorted(c.args[1]["formula_calculo"] for c in mock_repo.insertar_fuente_oficial.call_args_list)
    assert formulas == ["SI X=1 ENTONCES 'S'", "SUMA(Y)"]


def test_misma_fuente_y_formula_con_otra_longitud_es_error(monkeypatch):
    staging_repo = _staging(metadata=[_fuente_cli125("SUMA(Y)", longitud_campo_fuente_oficial="10"),
                                      _fuente_cli125("SUMA(Y)", longitud_campo_fuente_oficial="20")])
    _repo_fuentes(monkeypatch)

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert not resultado.ok
    assert "misma formula_calculo" in resultado.error


def test_misma_fuente_duplicado_identico_se_toma_una_vez(monkeypatch):
    staging_repo = _staging(metadata=[_fuente_cli125("SUMA(Y)"), _fuente_cli125("SUMA(Y)")])
    mock_repo = _repo_fuentes(monkeypatch)

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert mock_repo.insertar_fuente_oficial.call_count == 1


def test_formula_corregida_con_fecha_mas_reciente_es_nueva_version(monkeypatch):
    """Opcion B: 1 fuente en gdd y 1 en el Excel con la misma clave base son
    la misma fuente aunque cambie la formula -> REEMPLAZAR (version + 1)."""
    staging_repo = _staging(metadata=[_fuente_cli125("SUMA(Y) / 2", fecha_aprobada="01-03-2026")])
    mock_repo = _repo_fuentes(monkeypatch, version=("2", "R1"), existentes={
        ("DEL_REGISTRO", 10, True, "", "SUMA(Y)"): ExistenteVersionado(id=77, fecha_aprobacion=datetime.date(2025, 1, 31)),
    })

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert (resultado.fuentes_reemplazadas, resultado.fuentes_insertadas, resultado.fuentes_eliminadas) == (1, 0, 0)
    campos = mock_repo.insertar_fuente_oficial.call_args.args[1]
    assert campos["version"] == "3" and campos["formula_calculo"] == "SUMA(Y) / 2"
    assert mock_repo.eliminar_fuente_oficial.call_args.args[1] == 77


def test_formula_corregida_con_la_misma_fecha_actualiza_en_sitio(monkeypatch):
    staging_repo = _staging(metadata=[_fuente_cli125("SUMA(Y) / 2")])
    mock_repo = _repo_fuentes(monkeypatch, existentes={
        ("DEL_REGISTRO", 10, True, "", "SUMA(Y)"): ExistenteVersionado(id=77, fecha_aprobacion=datetime.date(2025, 1, 31)),
    })
    mock_repo.campos_actuales.return_value = {"formula_calculo": "SUMA(Y)"}

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.fuentes_actualizadas == 1
    assert mock_repo.actualizar_fuente_oficial.call_args.args[1] == 77
    mock_repo.insertar_fuente_oficial.assert_not_called()


def test_una_fuente_en_gdd_y_dos_formulas_en_excel_conserva_la_que_coincide(monkeypatch):
    """gdd tenia 1 (antes ganaba la ultima); el Excel trae 2 formulas: la que
    coincide se mantiene (mismo id) y la otra se inserta."""
    staging_repo = _staging(metadata=[_fuente_cli125("SUMA(Y)"), _fuente_cli125("PROMEDIO(Y)")])
    mock_repo = _repo_fuentes(monkeypatch, existentes={
        ("DEL_REGISTRO", 10, True, "", "SUMA(Y)"): ExistenteVersionado(id=77, fecha_aprobacion=datetime.date(2025, 1, 31)),
    })

    resultado = carga_gdd.ejecutar_merge_dominio(MagicMock(), staging_repo, "ADS")

    assert resultado.ok, resultado.error
    assert resultado.fuentes_insertadas == 1 and resultado.fuentes_eliminadas == 0
    assert mock_repo.insertar_fuente_oficial.call_args.args[1]["formula_calculo"] == "PROMEDIO(Y)"


def test_emparejar_fuentes_par_unico_y_multiples():
    base = ("C", 10, True, "")
    ex = {base + ("F1",): "e1", ("D", 10, True, "") + ("F",): "e2", ("D", 10, True, "") + ("G",): "e3"}
    en = {base + ("F2",): "n1", ("D", 10, True, "") + ("F",): "n2"}
    ex_plan, en_plan = carga_gdd._emparejar_fuentes(ex, en)
    assert ex_plan[(base, carga_gdd._PAR_UNICO)] == "e1" and en_plan[(base, carga_gdd._PAR_UNICO)] == "n1"
    assert ex_plan[(("D", 10, True, ""), "G")] == "e3"
    assert en_plan[(("D", 10, True, ""), "F")] == "n2" and ex_plan[(("D", 10, True, ""), "F")] == "e2"
