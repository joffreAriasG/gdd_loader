"""
Llena el MOLDE de la plantilla con datos, sin abrirlo con openpyxl.

Por que no openpyxl: el molde real trae partes que openpyxl descarta al
guardar y que son necesarias en el banco:
  - customXml/item1.xml  -> referencias a los Office Scripts compartidos con
                            el libro (sin esto desaparecen de "Automatizar")
  - docMetadata/LabelInfo.xml, docProps/custom.xml -> clasificacion de la
                            informacion (etiqueta de sensibilidad)
  - customXml/item2..4    -> tipo de contenido / metadatos de SharePoint

Tecnica: el .xlsx es un zip. Se copian TODAS las partes del molde byte a byte
y solo se reescriben:
  - la <sheetData> de cada hoja que recibe datos (el encabezado y los estilos
    de columna se toman del propio molde),
  - el rango (ref) de la tabla de Excel de esa hoja y su autofiltro,
  - la hoja oculta `_Control` (se crea si el molde no la tiene).

Los valores de texto se escriben como "inline strings" (no se toca
sharedStrings.xml); Excel los convierte al guardar.
"""

from __future__ import annotations

import posixpath
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from gdd_loader.domain.plantilla import HOJA_CONTROL

_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_REL_WORKSHEET = _NS_REL + "/worksheet"
_CT_WORKSHEET = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
_BUILTIN_FECHA = set(range(14, 23)) | {45, 46, 47}
_XML_INVALIDO = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
_EPOCH = datetime(1899, 12, 30)


class MoldeInvalidoError(Exception):
    pass


@dataclass
class ResultadoEscritura:
    filas_por_hoja: dict[str, int]
    advertencias: list[str]


# --- utilidades de celdas -------------------------------------------------------


def _col_letras(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _col_numero(letras: str) -> int:
    n = 0
    for ch in letras:
        n = n * 26 + (ord(ch) - 64)
    return n


def _attr(tag: str, nombre: str) -> str | None:
    m = re.search(rf'\b{nombre}="([^"]*)"', tag)
    return m.group(1) if m else None


def _serial_excel(valor: date | datetime) -> float:
    if not isinstance(valor, datetime):
        valor = datetime(valor.year, valor.month, valor.day)
    delta = valor - _EPOCH
    return delta.days + delta.seconds / 86400


def _num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else repr(float(v))


# --- lectura de la estructura del paquete -------------------------------------


class _Paquete:
    def __init__(self, molde: Path):
        self.zin = zipfile.ZipFile(molde)
        self.nombres = self.zin.namelist()
        self.cambios: dict[str, bytes] = {}
        self.nuevos: list[str] = []

    def leer(self, parte: str) -> str:
        if parte in self.cambios:
            return self.cambios[parte].decode("utf-8")
        return self.zin.read(parte).decode("utf-8")

    def escribir(self, parte: str, contenido: str) -> None:
        if parte not in self.nombres and parte not in self.nuevos:
            self.nuevos.append(parte)
        self.cambios[parte] = contenido.encode("utf-8")

    @staticmethod
    def _rels_de(parte: str) -> str:
        d, f = posixpath.split(parte)
        return posixpath.join(d, "_rels", f + ".rels")

    def relaciones(self, parte: str) -> list[dict]:
        rels = self._rels_de(parte)
        if rels not in self.nombres and rels not in self.cambios:
            return []
        base = posixpath.dirname(parte)
        salida = []
        for tag in re.findall(r"<Relationship\b[^>]*/?>", self.leer(rels)):
            destino = _attr(tag, "Target")
            ruta = destino.lstrip("/") if destino.startswith("/") else posixpath.normpath(posixpath.join(base, destino))
            salida.append({"id": _attr(tag, "Id"), "tipo": _attr(tag, "Type"), "ruta": ruta, "target": destino})
        return salida

    def hojas(self) -> dict[str, str]:
        wb = self.leer("xl/workbook.xml")
        rid_a_ruta = {r["id"]: r["ruta"] for r in self.relaciones("xl/workbook.xml")}
        hojas = {}
        for tag in re.findall(r"<sheet\b[^>]*/>", wb):
            hojas[_unescape(_attr(tag, "name"))] = rid_a_ruta[_attr(tag, "r:id")]
        return hojas

    def guardar(self, destino: Path) -> None:
        destino.parent.mkdir(parents=True, exist_ok=True)
        tmp = destino.with_suffix(destino.suffix + ".tmp")
        with zipfile.ZipFile(tmp, "w") as zout:
            for info in self.zin.infolist():
                datos = self.cambios.get(info.filename)
                zout.writestr(info, datos if datos is not None else self.zin.read(info.filename))
            for parte in self.nuevos:
                zout.writestr(parte, self.cambios[parte], compress_type=zipfile.ZIP_DEFLATED)
        tmp.replace(destino)


def _unescape(s: str) -> str:
    return s.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&apos;", "'")


def _estilos_fecha(paquete: _Paquete) -> set[int]:
    """Indices de cellXfs cuyo formato numerico es de fecha."""
    estilos = paquete.leer("xl/styles.xml")
    formatos = {}
    for tag, codigo in re.findall(r'(<numFmt\b[^>]*formatCode="([^"]*)"[^>]*/>)', estilos):
        formatos[int(_attr(tag, "numFmtId"))] = _unescape(codigo)
    xfs = re.search(r"<cellXfs\b[^>]*>(.*?)</cellXfs>", estilos, re.S)
    fechas = set()
    if not xfs:
        return fechas
    for i, xf in enumerate(re.findall(r"<xf\b[^>]*?(?:/>|>.*?</xf>)", xfs.group(1), re.S)):
        nid = int(_attr(xf, "numFmtId") or 0)
        codigo = re.sub(r'"[^"]*"|\[[^\]]*\]', "", formatos.get(nid, "")).lower()
        if nid in _BUILTIN_FECHA or (codigo and re.search(r"[dmy]", codigo) and "general" not in codigo):
            fechas.add(i)
    return fechas


# --- escritura de una hoja ------------------------------------------------------


def _celda(ref: str, estilo: str | None, valor, estilos_fecha: set[int], avisos: list[str], hoja: str) -> str:
    s = f' s="{estilo}"' if estilo is not None else ""
    if valor is None or (isinstance(valor, str) and valor == ""):
        return f'<c r="{ref}"{s}/>'
    if isinstance(valor, bool):
        return f'<c r="{ref}"{s} t="b"><v>{int(valor)}</v></c>'
    if isinstance(valor, (int, float, Decimal)):
        return f'<c r="{ref}"{s}><v>{_num(float(valor))}</v></c>'
    if isinstance(valor, (date, datetime)):
        if estilo is not None and int(estilo) in estilos_fecha:
            return f'<c r="{ref}"{s}><v>{_num(_serial_excel(valor))}</v></c>'
        avisos.append(f"{hoja}!{ref}: la columna no tiene formato de fecha en el molde; se escribio como texto")
        # Mismo texto que produce una fecha real de Excel leida con dtype=str:
        # el loader lo acepta en cualquier columna de columnas_fecha.
        if not isinstance(valor, datetime):
            valor = datetime(valor.year, valor.month, valor.day)
        valor = valor.strftime("%Y-%m-%d %H:%M:%S")
    texto = _XML_INVALIDO.sub("", str(valor))
    preservar = ' xml:space="preserve"' if texto != texto.strip() or "\n" in texto else ""
    return f'<c r="{ref}"{s} t="inlineStr"><is><t{preservar}>{escape(texto)}</t></is></c>'


def _reescribir_hoja(paquete: _Paquete, parte: str, filas: list[list], estilos_fecha: set[int],
                     avisos: list[str], hoja: str) -> None:
    xml = paquete.leer(parte)
    m = re.search(r"<sheetData\s*/>|<sheetData\b[^>]*>(.*?)</sheetData>", xml, re.S)
    if not m:
        raise MoldeInvalidoError(f"Hoja '{hoja}': no se encontro <sheetData>")
    contenido = m.group(1) or ""
    filas_xml = re.findall(r"(<row\b[^>]*?(?:/>|>.*?</row>))", contenido, re.S)
    encabezado = next((f for f in filas_xml if _attr(f.split(">", 1)[0], "r") == "1"), None)
    if encabezado is None:
        raise MoldeInvalidoError(f"Hoja '{hoja}': el molde no tiene fila de encabezado")
    columnas = [_col_numero(re.match(r"[A-Z]+", r).group()) for r in re.findall(r'<c\b[^>]*\br="([A-Z]+)1"', encabezado)]
    ncols = max(columnas) if columnas else 0
    if ncols == 0:
        raise MoldeInvalidoError(f"Hoja '{hoja}': encabezado vacio")

    plantilla = next((f for f in filas_xml if _attr(f.split(">", 1)[0], "r") == "2"), None)
    estilos_col: dict[int, str] = {}
    attrs_fila = ""
    if plantilla is not None:
        apertura = re.match(r"<row\b[^>]*", plantilla).group(0)
        attrs_fila = re.sub(r'\s(r|spans)="[^"]*"', "", apertura[len("<row"):])
        for c in re.findall(r"<c\b[^>]*", plantilla):
            ref = _attr(c, "r")
            estilo = _attr(c, "s")
            if ref and estilo is not None:
                estilos_col[_col_numero(re.match(r"[A-Z]+", ref).group())] = estilo

    nuevas = [encabezado]
    total = max(len(filas), 1)  # una tabla de Excel necesita al menos una fila de datos
    for i in range(total):
        fila = filas[i] if i < len(filas) else []
        if len(fila) > ncols:
            raise MoldeInvalidoError(f"Hoja '{hoja}': la fila {i + 2} trae {len(fila)} valores y el molde tiene {ncols} columnas")
        r = i + 2
        celdas = "".join(
            _celda(f"{_col_letras(j)}{r}", estilos_col.get(j), fila[j - 1] if j - 1 < len(fila) else None,
                   estilos_fecha, avisos, hoja)
            for j in range(1, ncols + 1)
        )
        nuevas.append(f'<row r="{r}" spans="1:{ncols}"{attrs_fila}>{celdas}</row>')

    ultima = total + 1
    xml = xml[:m.start()] + "<sheetData>" + "".join(nuevas) + "</sheetData>" + xml[m.end():]
    xml = re.sub(r'<dimension ref="[^"]*"', f'<dimension ref="A1:{_col_letras(ncols)}{ultima}"', xml, count=1)
    paquete.escribir(parte, xml)

    for rel in paquete.relaciones(parte):
        if rel["tipo"] and rel["tipo"].endswith("/table"):
            tabla = paquete.leer(rel["ruta"])
            ref = re.search(r'<table\b[^>]*\bref="([A-Z]+)(\d+):([A-Z]+)(\d+)"', tabla)
            if ref:
                nuevo = f"{ref.group(1)}{ref.group(2)}:{ref.group(3)}{ultima}"
                tabla = re.sub(r'(<table\b[^>]*\bref=")[^"]*"', rf'\g<1>{nuevo}"', tabla, count=1)
                tabla = re.sub(r'(<autoFilter\b[^>]*\bref=")[^"]*"', rf'\g<1>{nuevo}"', tabla, count=1)
                paquete.escribir(rel["ruta"], tabla)


# --- [GDD-09] columnas dinamicas (conceptos) ------------------------------------

_REF_CELDA = re.compile(r"(\$?)([A-Z]{1,3})(\$?)(\d+)")


def _desplazar_ref(ref: str, desde: int, n: int) -> str:
    """Corre `n` columnas a la derecha las referencias de celda (A1, $B$2,
    A1:C9) cuya columna es >= `desde`."""
    def mover(m):
        col = _col_numero(m.group(2))
        if col >= desde:
            col += n
        return f"{m.group(1)}{_col_letras(col)}{m.group(3)}{m.group(4)}"
    return _REF_CELDA.sub(mover, ref)


def _insertar_columnas(paquete: _Paquete, parte: str, hoja: str, despues_de: str,
                       nombres: list[str]) -> None:
    """Inserta en el MOLDE (antes de llenarlo) una columna por cada nombre de
    `nombres`, a la derecha de la columna `despues_de`: encabezado, estilos,
    anchos, tabla de Excel (tableColumns, ref, autofiltro) y una lista
    desplegable "X,-". Corre a la derecha las celdas, anchos, validaciones,
    formatos condicionales y celdas combinadas que estaban despues.
    Probado con Excel 2016 (GDD-09, 2026-12-02): abre sin reparar."""
    if not nombres:
        return
    n = len(nombres)
    xml = paquete.leer(parte)
    m = re.search(r"<sheetData\b[^>]*>(.*?)</sheetData>", xml, re.S)
    if not m:
        raise MoldeInvalidoError(f"Hoja '{hoja}': no se encontro <sheetData>")
    filas_xml = re.findall(r"(<row\b[^>]*?(?:/>|>.*?</row>))", m.group(1), re.S)
    encabezado = next((f for f in filas_xml if _attr(f.split(">", 1)[0], "r") == "1"), None)
    if encabezado is None:
        raise MoldeInvalidoError(f"Hoja '{hoja}': el molde no tiene fila de encabezado")

    # Columna ancla: se busca por su texto (inline o sharedStrings).
    textos = _textos_compartidos(paquete)
    pos_ancla = None
    for c in re.findall(r"<c\b[^>]*?(?:/>|>.*?</c>)", encabezado, re.S):
        if normalizar_texto_celda(c, textos) == despues_de:
            pos_ancla = _col_numero(re.match(r"[A-Z]+", _attr(c, "r")).group())
    if pos_ancla is None:
        raise MoldeInvalidoError(f"Hoja '{hoja}': el molde no tiene la columna '{despues_de}'")
    desde = pos_ancla + 1

    def estilo_en(fila_xml: str, col: int) -> str | None:
        for c in re.findall(r"<c\b[^>]*", fila_xml):
            ref = _attr(c, "r")
            if ref and _col_numero(re.match(r"[A-Z]+", ref).group()) == col:
                return _attr(c, "s")
        return None

    nuevas_filas = []
    for f in filas_xml:
        apertura = re.match(r"<row\b[^>]*?/?>", f).group(0)
        r = _attr(apertura, "r")
        celdas = re.findall(r"<c\b[^>]*?(?:/>|>.*?</c>)", f, re.S)
        estilo = estilo_en(f, pos_ancla)
        s = f' s="{estilo}"' if estilo is not None else ""
        salida = []
        insertado = False
        for c in celdas:
            col = _col_numero(re.match(r"[A-Z]+", _attr(c, "r")).group())
            if col >= desde and not insertado:
                salida.extend(_celdas_nuevas(r, desde, nombres, s))
                insertado = True
            if col >= desde:
                c = c.replace(f'r="{_attr(c, "r")}"', f'r="{_desplazar_ref(_attr(c, "r"), desde, n)}"', 1)
            salida.append(c)
        if not insertado:
            salida.extend(_celdas_nuevas(r, desde, nombres, s))
        apertura_sin_spans = re.sub(r'\sspans="[^"]*"', "", apertura).rstrip("/>").rstrip(">")
        nuevas_filas.append(f"{apertura_sin_spans}>{''.join(salida)}</row>")
    xml = xml[:m.start(1)] + "".join(nuevas_filas) + xml[m.end(1):]

    # Anchos (<cols>): se corren los rangos y se agregan los nuevos.
    mc = re.search(r"<cols>(.*?)</cols>", xml, re.S)
    if mc:
        items = []
        for col in re.findall(r"<col\b[^>]*/>", mc.group(1)):
            mn, mx = int(_attr(col, "min")), int(_attr(col, "max"))
            if mn >= desde:
                mn, mx = mn + n, mx + n
            elif mx >= desde:
                mx += n  # el rango cubre el punto de insercion: se estira
            col = re.sub(r'\bmin="\d+"', f'min="{mn}"', col)
            col = re.sub(r'\bmax="\d+"', f'max="{mx}"', col)
            items.append((mn, col))
        for i in range(n):
            k = desde + i
            if not any(int(_attr(c, "min")) <= k <= int(_attr(c, "max")) for _, c in items):
                items.append((k, f'<col min="{k}" max="{k}" width="24" customWidth="1"/>'))
        xml = xml[:mc.start(1)] + "".join(c for _, c in sorted(items)) + xml[mc.end(1):]

    # Referencias de rangos que estaban despues del punto de insercion.
    for etiqueta in ("dataValidation", "conditionalFormatting", "mergeCell"):
        xml = re.sub(
            rf'(<{etiqueta}\b[^>]*\b(?:sqref|ref)=")([^"]*)"',
            lambda mm: f'{mm.group(1)}{_desplazar_ref(mm.group(2), desde, n)}"', xml)

    # Lista desplegable X,- en las columnas nuevas (filas de datos).
    rango = f"{_col_letras(desde)}2:{_col_letras(desde + n - 1)}1048576"
    dv = (f'<dataValidation type="list" allowBlank="1" showErrorMessage="1" errorTitle="Concepto" '
          f'error="Use X (vinculado) o - (no vinculado)." sqref="{rango}"><formula1>"X,-"</formula1>'
          f'</dataValidation>')
    if "<dataValidations" in xml:
        xml = re.sub(r'<dataValidations count="(\d+)"',
                     lambda mm: f'<dataValidations count="{int(mm.group(1)) + 1}"', xml, count=1)
        xml = xml.replace("</dataValidations>", dv + "</dataValidations>", 1)
    else:
        # Orden del esquema: dataValidations va antes de hyperlinks/printOptions/pageMargins/...
        sig = re.search(r"<(hyperlinks|printOptions|pageMargins|pageSetup|headerFooter|rowBreaks|colBreaks|"
                        r"customProperties|cellWatches|ignoredErrors|smartTags|drawing|legacyDrawing|"
                        r"picture|oleObjects|controls|webPublishItems|tableParts|extLst)\b", xml)
        bloque = f'<dataValidations count="1">{dv}</dataValidations>'
        xml = xml[:sig.start()] + bloque + xml[sig.start():] if sig else xml.replace("</worksheet>", bloque + "</worksheet>")
    paquete.escribir(parte, xml)

    # Tabla de Excel: columnas nuevas en su lugar y rango corrido.
    for rel in paquete.relaciones(parte):
        if rel["tipo"] and rel["tipo"].endswith("/table"):
            tabla = paquete.leer(rel["ruta"])
            ref = re.search(r'<table\b[^>]*\bref="([A-Z]+)(\d+):([A-Z]+)(\d+)"', tabla)
            if not ref or not (_col_numero(ref.group(1)) <= pos_ancla <= _col_numero(ref.group(3))):
                continue
            nuevo = f"{ref.group(1)}{ref.group(2)}:{_col_letras(_col_numero(ref.group(3)) + n)}{ref.group(4)}"
            tabla = re.sub(r'(<table\b[^>]*\bref=")[^"]*"', rf'\g<1>{nuevo}"', tabla, count=1)
            tabla = re.sub(r'(<autoFilter\b[^>]*\bref=")[^"]*"', rf'\g<1>{nuevo}"', tabla, count=1)
            tcs = re.findall(r"<tableColumn\b[^>]*?(?:/>|>.*?</tableColumn>)", tabla, re.S)
            ids = [int(_attr(t, "id")) for t in tcs]
            idx_ancla = pos_ancla - _col_numero(ref.group(1))  # posicion 0-based de la ancla
            nuevas_tc = [f'<tableColumn id="{max(ids) + 1 + i}" name="{escape(nm, {chr(34): "&quot;"})}"/>'
                         for i, nm in enumerate(nombres)]
            todas = tcs[:idx_ancla + 1] + nuevas_tc + tcs[idx_ancla + 1:]
            tabla = re.sub(r'<tableColumns count="\d+">.*?</tableColumns>',
                           lambda _: f'<tableColumns count="{len(todas)}">' + "".join(todas) + "</tableColumns>",
                           tabla, count=1, flags=re.S)
            paquete.escribir(rel["ruta"], tabla)


def _celdas_nuevas(r: str, desde: int, nombres: list[str], s: str) -> list[str]:
    if r == "1":
        return [f'<c r="{_col_letras(desde + i)}1"{s} t="inlineStr"><is><t>{escape(nm)}</t></is></c>'
                for i, nm in enumerate(nombres)]
    return [f'<c r="{_col_letras(desde + i)}{r}"{s}/>' for i in range(len(nombres))]


def _textos_compartidos(paquete: _Paquete) -> list[str]:
    if "xl/sharedStrings.xml" not in paquete.nombres:
        return []
    xml = paquete.leer("xl/sharedStrings.xml")
    return [_unescape("".join(re.findall(r"<t\b[^>]*>(.*?)</t>", si, re.S)))
            for si in re.findall(r"<si>(.*?)</si>", xml, re.S)]


def normalizar_texto_celda(celda_xml: str, textos: list[str]) -> str:
    """Texto de una celda de encabezado (shared string o inline), recortado."""
    tipo = _attr(celda_xml.split(">", 1)[0], "t")
    if tipo == "s":
        v = re.search(r"<v>(\d+)</v>", celda_xml)
        return textos[int(v.group(1))].strip() if v else ""
    if tipo == "inlineStr":
        return _unescape("".join(re.findall(r"<t\b[^>]*>(.*?)</t>", celda_xml, re.S))).strip()
    v = re.search(r"<v>(.*?)</v>", celda_xml)
    return _unescape(v.group(1)).strip() if v else ""


# --- hoja _Control --------------------------------------------------------------


def _xml_control(valores: dict[str, str | None]) -> str:
    filas = [("clave", "valor")] + [(k, "" if v is None else str(v)) for k, v in valores.items()]
    rows = []
    for i, (k, v) in enumerate(filas, start=1):
        rows.append(
            f'<row r="{i}"><c r="A{i}" t="inlineStr"><is><t>{escape(k)}</t></is></c>'
            f'<c r="B{i}" t="inlineStr"><is><t>{escape(v)}</t></is></c></row>'
        )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<dimension ref="A1:B{len(filas)}"/><sheetData>{"".join(rows)}</sheetData>'
        '<sheetProtection sheet="1" objects="1" scenarios="1"/></worksheet>'
    )


def _escribir_control(paquete: _Paquete, hojas: dict[str, str], valores: dict[str, str | None]) -> None:
    if HOJA_CONTROL in hojas:
        paquete.escribir(hojas[HOJA_CONTROL], _xml_control(valores))
        return
    existentes = [int(n) for n in re.findall(r"xl/worksheets/sheet(\d+)\.xml$", "\n".join(paquete.nombres), re.M)]
    parte = f"xl/worksheets/sheet{max(existentes, default=0) + 1}.xml"
    paquete.escribir(parte, _xml_control(valores))

    rels_parte = "xl/_rels/workbook.xml.rels"
    rels = paquete.leer(rels_parte)
    ids = [int(x) for x in re.findall(r'Id="rId(\d+)"', rels)]
    rid = f"rId{max(ids, default=0) + 1}"
    target = parte[len("xl/"):]
    rels = rels.replace("</Relationships>",
                        f'<Relationship Id="{rid}" Type="{_NS_REL_WORKSHEET}" Target="{target}"/></Relationships>')
    paquete.escribir(rels_parte, rels)

    wb = paquete.leer("xl/workbook.xml")
    sheet_ids = [int(x) for x in re.findall(r'<sheet\b[^>]*\bsheetId="(\d+)"', wb)]
    wb = wb.replace("</sheets>",
                    # xmlns:r se declara en el propio elemento: el molde puede declararlo
                    # en la raiz (Excel) o en cada <sheet> (otras herramientas).
                    f'<sheet xmlns:r="{_NS_REL}" name="{HOJA_CONTROL}" '
                    f'sheetId="{max(sheet_ids, default=0) + 1}" state="veryHidden" r:id="{rid}"/></sheets>', 1)
    paquete.escribir("xl/workbook.xml", wb)

    ct = paquete.leer("[Content_Types].xml")
    ct = ct.replace("</Types>", f'<Override PartName="/{parte}" ContentType="{_CT_WORKSHEET}"/></Types>')
    paquete.escribir("[Content_Types].xml", ct)


# --- API ---------------------------------------------------------------------------


def llenar_molde(
    molde: Path,
    destino: Path,
    datos: dict[str, list[list]],
    control: dict[str, str | None] | None,
    columnas_insertadas: dict[str, tuple[str, list[str]]] | None = None,
) -> ResultadoEscritura:
    """Genera `destino` a partir de `molde`, reemplazando las filas de datos
    de cada hoja de `datos` (hoja -> filas, cada fila en el orden de columnas
    del encabezado del molde) y escribiendo la hoja `_Control`. Las hojas que
    no vienen en `datos` quedan exactamente como en el molde. Con
    control=None no se toca la hoja _Control (p. ej. al limpiar un molde).

    [GDD-09] `columnas_insertadas` (hoja -> (columna ancla, nombres)): antes de
    llenar, inserta esas columnas en el molde a la derecha de la ancla (los
    conceptos de MetadataTecnica). Las filas de `datos` ya deben traer esas
    columnas en su lugar."""
    paquete = _Paquete(molde)
    try:
        hojas = paquete.hojas()
        faltan = [h for h in datos if h not in hojas]
        if faltan:
            raise MoldeInvalidoError(f"El molde no tiene las hojas {faltan}")
        for hoja, (ancla, nombres) in (columnas_insertadas or {}).items():
            if hoja not in hojas:
                raise MoldeInvalidoError(f"El molde no tiene la hoja {hoja}")
            _insertar_columnas(paquete, hojas[hoja], hoja, ancla, nombres)
        estilos_fecha = _estilos_fecha(paquete)
        avisos: list[str] = []
        for hoja, filas in datos.items():
            _reescribir_hoja(paquete, hojas[hoja], filas, estilos_fecha, avisos, hoja)
        if control is not None:
            _escribir_control(paquete, hojas, control)
        paquete.guardar(destino)
        return ResultadoEscritura({h: len(f) for h, f in datos.items()}, avisos)
    finally:
        paquete.zin.close()
