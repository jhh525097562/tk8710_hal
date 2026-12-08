from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree as ET
import html
import re
import zipfile

from src.production import MAX_SEQUENCE


HEADERS = [
    "记录时间",
    "网关ID",
    "MAC地址",
    "产测年份",
    "产测周",
    "生成序号",
    "ADB设备",
    "结果",
    "固件版本",
    "固件编译时间",
    "APP版本",
    "APP编译时间",
    "CAT1厂商",
    "CAT1版本号",
    "CAT1编号",
    "WiFi MAC",
    "GPS APP版本",
    "证据目录",
    "产测日期",
]

SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
SHEET_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_TYPES_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
DOC_PROPS_NS = "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"
VT_NS = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"
CORE_NS = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
DC_NS = "http://purl.org/dc/elements/1.1/"
DCTERMS_NS = "http://purl.org/dc/terms/"
DCTYPE_NS = "http://purl.org/dc/dcmitype/"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"


@dataclass(frozen=True)
class ProductionRecord:
    timestamp: str
    gateway_id: str
    mac: str
    year: int
    week: int
    sequence: int
    adb_serial: str
    result: str = "PASS"
    firmware_version: str = ""
    firmware_build_time: str = ""
    app_version: str = ""
    app_build_time: str = ""
    cat1_vendor: str = ""
    cat1_revision: str = ""
    cat1_imei: str = ""
    wifi_mac: str = ""
    gps_version: str = ""
    evidence_directory: str = ""
    production_date: str = ""

    def to_row(self) -> list[str]:
        return [
            self.timestamp,
            self.gateway_id,
            self.mac,
            str(self.year),
            str(self.week),
            str(self.sequence),
            self.adb_serial,
            self.result,
            self.firmware_version,
            self.firmware_build_time,
            self.app_version,
            self.app_build_time,
            self.cat1_vendor,
            self.cat1_revision,
            self.cat1_imei,
            self.wifi_mac,
            self.gps_version,
            self.evidence_directory,
            self.production_date,
        ]


def default_record_path(base_dir: Path) -> Path:
    return base_dir / "records" / "TKG880_产测记录.xlsx"


def ensure_workbook(path: Path) -> None:
    if path.exists():
        _ensure_headers(path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_workbook(path, [HEADERS])


def append_record(path: Path, record: ProductionRecord) -> None:
    ensure_workbook(path)
    rows = read_rows(path) if path.exists() else [HEADERS]
    if not rows:
        rows = [HEADERS]
    if rows[0] != HEADERS:
        raise ValueError("记录文件表头不匹配")
    rows.append(record.to_row())
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_workbook(path, rows)


def mark_used_builtin_ns(path: Path, gateway_id: str, value: str = "V") -> None:
    _update_gateway_column(path, gateway_id, "使用内置NS", value)


def _update_gateway_column(path: Path, gateway_id: str, header: str, value: str) -> None:
    ensure_workbook(path)
    rows = read_rows(path)
    if not rows:
        rows = [HEADERS]
    if rows[0] != HEADERS:
        raise ValueError("记录文件表头不匹配")

    try:
        gateway_index = rows[0].index("网关ID")
        target_index = rows[0].index(header)
    except ValueError as exc:
        raise ValueError("记录文件表头缺少必要字段") from exc

    for row in rows[1:]:
        while len(row) < len(HEADERS):
            row.append("")
        if row[gateway_index] == gateway_id:
            row[target_index] = value
            _write_workbook(path, rows)
            return
    raise ValueError(f"记录文件中未找到网关ID: {gateway_id}")


def _ensure_headers(path: Path) -> None:
    rows = read_rows(path)
    if not rows:
        _write_workbook(path, [HEADERS])
        return
    if rows[0] == HEADERS:
        return
    if rows[0] == HEADERS[: len(rows[0])]:
        missing_headers = HEADERS[len(rows[0]):]
        rows[0].extend(missing_headers)
        for row in rows[1:]:
            while len(row) < len(HEADERS):
                row.append("")
        _write_workbook(path, rows)
        return
    raise ValueError("记录文件表头不匹配")


def next_sequence_for_week(path: Path, year: int, week: int) -> tuple[int, bool]:
    rows = read_rows(path) if path.exists() else []
    if len(rows) <= 1:
        return 1, False

    max_sequence = 0
    seen: set[int] = set()
    duplicate = False
    for row in rows[1:]:
        if len(row) < 6:
            continue
        try:
            row_year = int(row[3])
            row_week = int(row[4])
            row_sequence = int(row[5])
        except ValueError:
            continue
        if row_year == year and row_week == week:
            if row_sequence in seen:
                duplicate = True
            seen.add(row_sequence)
            max_sequence = max(max_sequence, row_sequence)

    next_sequence = max_sequence + 1
    if next_sequence > MAX_SEQUENCE:
        raise ValueError("本周序号已超过FFF")
    return next_sequence, duplicate


def read_rows(path: Path) -> list[list[str]]:
    if not path.exists():
        return []
    with zipfile.ZipFile(path, "r") as archive:
        shared_strings = _read_shared_strings(archive)
        sheet_xml = archive.read("xl/worksheets/sheet1.xml")
    root = ET.fromstring(sheet_xml)
    ns = {"s": SHEET_NS}
    rows: list[list[str]] = []
    for row_node in root.findall(".//s:sheetData/s:row", ns):
        values_by_column: dict[int, str] = {}
        for cell_node in row_node.findall("s:c", ns):
            ref = cell_node.attrib.get("r", "")
            column = _column_index(ref)
            values_by_column[column] = _read_cell_value(cell_node, shared_strings)
        if not values_by_column:
            rows.append([])
            continue
        max_column = max(values_by_column)
        rows.append([values_by_column.get(index, "") for index in range(1, max_column + 1)])
    return rows


def _read_shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        xml = archive.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ET.fromstring(xml)
    ns = {"s": SHEET_NS}
    strings: list[str] = []
    for item in root.findall("s:si", ns):
        parts = [text_node.text or "" for text_node in item.findall(".//s:t", ns)]
        strings.append("".join(parts))
    return strings


def _read_cell_value(cell_node: ET.Element, shared_strings: list[str]) -> str:
    ns = {"s": SHEET_NS}
    value_node = cell_node.find("s:v", ns)
    if value_node is None or value_node.text is None:
        return ""
    value = value_node.text
    cell_type = cell_node.attrib.get("t")
    if cell_type == "s":
        index = int(value)
        return shared_strings[index] if index < len(shared_strings) else ""
    return value


def _column_index(cell_ref: str) -> int:
    letters = re.sub(r"[^A-Z]", "", cell_ref.upper())
    value = 0
    for letter in letters:
        value = value * 26 + (ord(letter) - ord("A") + 1)
    return value or 1


def _column_name(index: int) -> str:
    name = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(ord("A") + remainder) + name
    return name


def _write_workbook(path: Path, rows: list[list[str]]) -> None:
    shared_strings = _unique_strings(rows)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _content_types_xml())
        archive.writestr("_rels/.rels", _root_rels_xml())
        archive.writestr("docProps/app.xml", _app_xml())
        archive.writestr("docProps/core.xml", _core_xml())
        archive.writestr("xl/workbook.xml", _workbook_xml())
        archive.writestr("xl/_rels/workbook.xml.rels", _workbook_rels_xml())
        archive.writestr("xl/styles.xml", _styles_xml())
        archive.writestr("xl/sharedStrings.xml", _shared_strings_xml(shared_strings))
        archive.writestr("xl/worksheets/sheet1.xml", _sheet_xml(rows, shared_strings))


def _unique_strings(rows: Iterable[Iterable[str]]) -> list[str]:
    seen: dict[str, int] = {}
    values: list[str] = []
    for row in rows:
        for value in row:
            text = str(value)
            if text not in seen:
                seen[text] = len(values)
                values.append(text)
    return values


def _xml_escape(value: str) -> str:
    return html.escape(value, quote=True)


def _content_types_xml() -> str:
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="{CONTENT_TYPES_NS}">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>
</Types>'''


def _root_rels_xml() -> str:
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="{PACKAGE_REL_NS}">
  <Relationship Id="rId1" Type="{SHEET_REL_NS}/officeDocument" Target="xl/workbook.xml"/>
  <Relationship Id="rId2" Type="{SHEET_REL_NS}/extended-properties" Target="docProps/app.xml"/>
  <Relationship Id="rId3" Type="{SHEET_REL_NS}/metadata/core-properties" Target="docProps/core.xml"/>
</Relationships>'''


def _app_xml() -> str:
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="{DOC_PROPS_NS}" xmlns:vt="{VT_NS}">
  <Application>TLG-510 产测上位机</Application>
</Properties>'''


def _core_xml() -> str:
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="{CORE_NS}" xmlns:dc="{DC_NS}" xmlns:dcterms="{DCTERMS_NS}" xmlns:dcmitype="{DCTYPE_NS}" xmlns:xsi="{XSI_NS}">
  <dc:creator>TLG-510 产测上位机</dc:creator>
  <cp:lastModifiedBy>TLG-510 产测上位机</cp:lastModifiedBy>
  <dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created>
  <dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified>
</cp:coreProperties>'''


def _workbook_xml() -> str:
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="{SHEET_NS}" xmlns:r="{SHEET_REL_NS}">
  <sheets>
    <sheet name="产测记录" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>'''


def _workbook_rels_xml() -> str:
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="{PACKAGE_REL_NS}">
  <Relationship Id="rId1" Type="{SHEET_REL_NS}/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="{SHEET_REL_NS}/styles" Target="styles.xml"/>
  <Relationship Id="rId3" Type="{SHEET_REL_NS}/sharedStrings" Target="sharedStrings.xml"/>
</Relationships>'''


def _styles_xml() -> str:
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="{SHEET_NS}">
  <fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>
  <fills count="1"><fill><patternFill patternType="none"/></fill></fills>
  <borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>'''


def _shared_strings_xml(shared_strings: list[str]) -> str:
    items = "\n".join(
        f'  <si><t>{_xml_escape(value)}</t></si>'
        for value in shared_strings
    )
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<sst xmlns="{SHEET_NS}" count="{len(shared_strings)}" uniqueCount="{len(shared_strings)}">
{items}
</sst>'''


def _sheet_xml(rows: list[list[str]], shared_strings: list[str]) -> str:
    index_by_value = {value: index for index, value in enumerate(shared_strings)}
    row_nodes: list[str] = []
    for row_index, row in enumerate(rows, start=1):
        cell_nodes: list[str] = []
        for column_index, value in enumerate(row, start=1):
            cell_ref = f"{_column_name(column_index)}{row_index}"
            shared_index = index_by_value[str(value)]
            cell_nodes.append(f'<c r="{cell_ref}" t="s"><v>{shared_index}</v></c>')
        row_nodes.append(f'<row r="{row_index}">{"".join(cell_nodes)}</row>')
    sheet_data = "\n".join(row_nodes)
    return f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="{SHEET_NS}" xmlns:r="{SHEET_REL_NS}">
  <sheetViews><sheetView workbookViewId="0"/></sheetViews>
  <sheetFormatPr defaultRowHeight="15"/>
  <sheetData>
{sheet_data}
  </sheetData>
</worksheet>'''
