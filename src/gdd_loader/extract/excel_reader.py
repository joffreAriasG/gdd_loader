"""
Capa de extraccion: lee una hoja de un Excel y la deja como DataFrame
ya validado contra las columnas esperadas. No sabe nada de SQL Server.

Si en el futuro se reemplaza "carpeta sincronizada" por "Microsoft
Graph API", este es el unico modulo que cambia — el resto del
pipeline sigue recibiendo un DataFrame igual que ahora.
"""

from __future__ import annotations

import unicodedata
from pathlib import Path

import pandas as pd

from gdd_loader.domain.sheet_config import SheetConfig


class ColumnasFaltantesError(Exception):
    """La hoja no tiene las columnas que el dominio espera."""


class ValoresObligatoriosError(ValueError):
    """Alguna fila trae vacia o con "-" una columna de
    SheetConfig.columnas_obligatorias."""


# Marcador de "sin valor" de la plantilla (mismo que gdd_mapping.VACIO).
_MARCADOR_VACIO = "-"


def _validar_obligatorias(df: pd.DataFrame, cfg: SheetConfig) -> None:
    """2026-10-05 (MetadataRepositorio): cada columna de
    cfg.columnas_obligatorias debe traer valor en TODAS las filas -- ni vacia
    ni "-". Las filas completamente vacias ya se quitaron antes (dropna), asi
    que una hoja sin filas es valida. Una fila toda "-" NO es vacia: es error
    (decision del usuario). Se reportan hasta 20 filas, con su numero de fila
    de Excel (encabezado = fila 1).
    """
    if not cfg.columnas_obligatorias or df.empty:
        return
    problemas: list[str] = []
    for idx, fila in df[list(cfg.columnas_obligatorias)].iterrows():
        faltan = [
            c for c, v in fila.items()
            if v is None or (isinstance(v, float) and pd.isna(v))
            or str(v).strip() in ("", _MARCADOR_VACIO)
        ]
        if faltan:
            problemas.append(f"fila {idx + 2}: {', '.join(faltan)}")
    if problemas:
        extra = f" (y {len(problemas) - 20} filas mas)" if len(problemas) > 20 else ""
        raise ValoresObligatoriosError(
            f"Hoja '{cfg.nombre_hoja}': todas las columnas son obligatorias (sin vacios ni '-'). "
            f"Faltan valores en {'; '.join(problemas[:20])}{extra}."
        )


class ConceptosInvalidosError(ValueError):
    """[GDD-09] La zona de conceptos de MetadataTecnica no es consistente con
    los Conceptos de la hoja Investigacion (encabezado vacio, repetido o sin
    Concepto que le corresponda)."""


# [GDD-09] Columnas de la clave de la fuente oficial que acompanan a cada
# concepto marcado (mismas de staging.metadata_tecnica_concepto, sin
# `concepto`). Deben coincidir con sheet_config.HOJA_CONCEPTOS.columnas.
COLUMNAS_CLAVE_FUENTE = (
    "codigo_dominio_atributo", "formula_calculo", "servidor_fuente_oficial",
    "base_datos_fuente_oficial", "tabla_fuente_oficial", "nombre_campo_fuente_oficial",
)
HOJA_METADATA = "MetadataTecnica"
HOJA_INVESTIGACION = "Investigacion"
CLASIFICACION_CONCEPTO = "Concepto"
MARCA_VINCULO = "X"


def _limpio(valor: object) -> str:
    """Texto comparable: sin espacios en los extremos y en forma NFC. Celda
    vacia -> "". (D7: comparacion exacta salvo espacios en los extremos.)"""
    if valor is None or (isinstance(valor, float) and pd.isna(valor)):
        return ""
    return unicodedata.normalize("NFC", str(valor).strip())


def conceptos_de_investigacion(archivo: Path) -> list[str]:
    """Nombres de los registros de la hoja Investigacion con clasificacion
    Concepto, en el orden de la hoja y sin repetidos (D3: un nombre repetido
    se toma una vez). La clasificacion se compara sin distinguir mayusculas,
    igual que el catalogo en SQL Server (collation CI_AI)."""
    df = pd.read_excel(archivo, sheet_name=HOJA_INVESTIGACION, dtype=str)
    df.columns = [str(c).strip() for c in df.columns]
    if "clasificacion" not in df.columns or "nombre" not in df.columns:
        return []
    vistos: list[str] = []
    for clasif, nombre in zip(df["clasificacion"], df["nombre"]):
        if _limpio(clasif).casefold() != CLASIFICACION_CONCEPTO.casefold():
            continue
        n = _limpio(nombre)
        if n and n not in vistos:
            vistos.append(n)
    return vistos


def leer_matriz_conceptos(archivo: Path) -> pd.DataFrame:
    """[GDD-09] Convierte la zona de conceptos de MetadataTecnica (columnas
    entre `tipo_campo` y `fecha_aprobada`, una por Concepto del dominio, con
    "X" o "-") en filas: una fila por cada X, con la clave de la fuente
    oficial y el nombre del concepto (formato de
    staging.metadata_tecnica_concepto).

    Sin zona (plantilla 2.0.0 o dominio sin conceptos) -> DataFrame vacio con
    las columnas esperadas: el borrado de staging igual se ejecuta y el merge
    da de baja los vinculos que hubiera.

    Errores (ConceptosInvalidosError; el archivo no se mergea):
      - D6: encabezado que no es un Concepto de la hoja Investigacion.
      - D10: encabezado repetido o vacio dentro de la zona.
    Valores: "X" (sin distinguir mayusculas) = vinculado; cualquier otro valor
    ("-" o vacio) = no vinculado. El Office Script exige X o - (D5); el loader
    no revalida esa regla.
    """
    # Imports aqui para no crear un ciclo extract -> domain.plantilla al importar.
    from gdd_loader.domain.plantilla import zona_dinamica

    columnas_salida = list(COLUMNAS_CLAVE_FUENTE) + ["concepto"]
    crudo = pd.read_excel(archivo, sheet_name=HOJA_METADATA, header=None, dtype=str)
    if crudo.empty:
        return pd.DataFrame(columns=columnas_salida)
    encabezados = [_limpio(v) for v in crudo.iloc[0].tolist()]
    while encabezados and encabezados[-1] == "":
        encabezados.pop()
    zona = zona_dinamica(HOJA_METADATA, encabezados)
    if zona is None:
        return pd.DataFrame(columns=columnas_salida)
    inicio, fin = zona
    nombres_zona = encabezados[inicio:fin]

    conceptos = set(conceptos_de_investigacion(archivo))
    problemas: list[str] = []
    vistos: set[str] = set()
    for pos, nombre in enumerate(nombres_zona, start=inicio + 1):
        if nombre == "":
            problemas.append(f"columna {pos}: encabezado vacio")
        elif nombre in vistos:
            problemas.append(f"columna {pos}: '{nombre}' esta repetido")
        elif nombre not in conceptos:
            problemas.append(
                f"columna {pos}: '{nombre}' no es un Concepto de la hoja Investigacion")
        vistos.add(nombre)
    if problemas:
        disponibles = ", ".join(f"'{c}'" for c in sorted(conceptos)) or "(ninguno)"
        raise ConceptosInvalidosError(
            f"Hoja '{HOJA_METADATA}': columnas de concepto invalidas -- {'; '.join(problemas)}. "
            f"Conceptos en Investigacion: {disponibles}. Los encabezados deben escribirse "
            "exactamente igual que el nombre del Concepto."
        )

    idx = {c: encabezados.index(c) for c in COLUMNAS_CLAVE_FUENTE if c in encabezados}
    faltan = [c for c in COLUMNAS_CLAVE_FUENTE if c not in idx]
    if faltan:
        raise ColumnasFaltantesError(f"Hoja '{HOJA_METADATA}': faltan columnas esperadas {faltan}.")

    filas: list[dict] = []
    for _, fila in crudo.iloc[1:].iterrows():
        valores = fila.tolist()
        if all(_limpio(v) == "" for v in valores):
            continue  # fila completamente vacia
        clave = {c: (None if _limpio(valores[i]) == "" else str(valores[i]).strip())
                 for c, i in idx.items()}
        for desplazamiento, nombre in enumerate(nombres_zona):
            celda = valores[inicio + desplazamiento] if inicio + desplazamiento < len(valores) else None
            if _limpio(celda).upper() == MARCA_VINCULO:
                filas.append({**clave, "concepto": nombre})
    return pd.DataFrame(filas, columns=columnas_salida)


def leer_hoja(archivo: Path, cfg: SheetConfig) -> pd.DataFrame:
    if not archivo.exists():
        raise FileNotFoundError(f"No se encontro el archivo: {archivo}")

    df = pd.read_excel(archivo, sheet_name=cfg.nombre_hoja, dtype=str)
    df.columns = [str(c).strip() for c in df.columns]

    faltantes = [c for c in cfg.columnas if c not in df.columns]
    if faltantes:
        raise ColumnasFaltantesError(
            f"Hoja '{cfg.nombre_hoja}': faltan columnas esperadas {faltantes}. "
            "No se procesa hasta confirmar el cambio de estructura de la plantilla."
        )

    df = df[cfg.columnas].copy()
    df = df.dropna(how="all")  # filas completamente vacias al final de la hoja
    _validar_obligatorias(df, cfg)

    for columna, tipo in cfg.tipos.items():
        try:
            df[columna] = df[columna].astype(tipo)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"Hoja '{cfg.nombre_hoja}', columna '{columna}': no se pudo convertir a {tipo}. "
                f"Detalle: {exc}"
            ) from exc

    # Formato de respaldo para celdas de FECHA REAL de Excel dentro de una
    # columna configurada como TEXTO (ej. PlanDeRemediacion.fecha_finaliza
    # cion_definitiva, documentada como texto "%m/%d/%Y" -- pero detectado
    # 2026-09-21: al menos una fila trae la celda como fecha real de Excel,
    # que con dtype=str llega como "2028-09-22 00:00:00", no como
    # "09/22/2028"). Mismo patron ya visto y resuelto en
    # metadata_tecnica.fecha_aprobada (gdd_mapping._parsear_fecha_aprobada_
    # metadata) -- aqui se generaliza para cualquier columna de
    # columnas_fecha, sin relajar la seguridad de usar format= explicito
    # (no se prueba con el parser automatico de pandas, que puede
    # interpretar mal fechas ambiguas dd-mm-yyyy vs mm-dd-yyyy).
    _FORMATO_FECHA_REAL_EXCEL = "%Y-%m-%d %H:%M:%S"
    # 2026-10-01 (CLI.xlsx, Estructura): celdas escritas como TEXTO
    # "dd/mm/aaaa" (ej. "03/08/2026") en columnas cuya fecha principal es
    # fecha real de Excel. Convencion dd/mm/aaaa confirmada por los propios
    # datos (MetadataTecnica del mismo archivo trae "14/07/2026",
    # "22/11/2023"). Solo se agrega como respaldo cuando el formato principal
    # es el de fecha real de Excel: columnas con otro formato declarado (ej.
    # un "%m/%d/%Y" mes primero; desde 2026-10-05 ninguna hoja real lo usa) NO lo usan, para no
    # interpretar una fecha ambigua con la convencion equivocada.
    _FORMATO_TEXTO_DD_MM_AAAA = "%d/%m/%Y"

    for columna, formato in cfg.columnas_fecha.items():
        texto = df[columna].where(df[columna].isna(), df[columna].astype(str).str.strip())
        parsed = pd.to_datetime(texto, format=formato, errors="coerce")
        sin_parsear = parsed.isna() & texto.notna()

        respaldos = ([_FORMATO_TEXTO_DD_MM_AAAA] if formato == _FORMATO_FECHA_REAL_EXCEL
                     else [_FORMATO_FECHA_REAL_EXCEL])
        for respaldo in respaldos:
            if not sin_parsear.any():
                break
            parsed.loc[sin_parsear] = pd.to_datetime(
                texto.loc[sin_parsear], format=respaldo, errors="coerce")
            sin_parsear = parsed.isna() & texto.notna()

        if sin_parsear.any():
            valores_malos = sorted(df.loc[sin_parsear, columna].unique().tolist())
            raise ValueError(
                f"Hoja '{cfg.nombre_hoja}', columna '{columna}': no se pudo parsear como fecha "
                f"con formato '{formato}' ni con {' / '.join(repr(r) for r in respaldos)}. "
                f"Valores sin parsear: {valores_malos}"
            )

        df[columna] = parsed.dt.date

    return df
