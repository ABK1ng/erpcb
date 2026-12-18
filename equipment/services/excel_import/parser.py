from dataclasses import dataclass
from io import BytesIO
from pathlib import PurePath
from posixpath import normpath
import re
from xml.etree import ElementTree as XML
from zipfile import BadZipFile, ZipFile
from zlib import error as CompressionError


MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_EXPANDED_BYTES = 32 * 1024 * 1024
MAX_ROWS = 10_000
MAX_MEMBERS = 512
_NS = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
_RID = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
_REL = '{http://schemas.openxmlformats.org/package/2006/relationships}Relationship'
_TYPES = '{http://schemas.openxmlformats.org/package/2006/content-types}'
_WORKBOOK_TYPES = {
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml',
    '.xlsm': 'application/vnd.ms-excel.sheet.macroEnabled.main+xml',
}
_ADDRESS = re.compile(r'([A-Z]{1,3})([1-9][0-9]{0,6})')
_HEADERS = {
    'n': 'number', '№': 'number', 'номер позиции': 'number', '№ п/п': 'number',
    'обозначение': 'drawing', 'наименование': 'name', 'характер работы': 'work',
    'материал': 'material', 'количество': 'quantity',
    'количество на узел': 'quantity', 'количество на оборудование': 'quantity',
    'единица измерения': 'unit', 'ед. изм.': 'unit',
    'примечание': 'notes', 'примечания': 'notes',
}
_LENGTH_HEADER = re.compile(r'длин{1,2}а заготовки(?:[, ]*\(?\s*(мм|м)\s*\)?)?')
_REQUIRED = {'number', 'drawing', 'name', 'work', 'material', 'length', 'quantity'}


class WorkbookError(ValueError):
    pass


class _WorkbookTree(XML.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise WorkbookError('DTD в XML книги Excel не поддерживается.')


def normalized(text):
    return ' '.join(text.casefold().replace('ё', 'е').split())


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    row: int | None = None
    number: str = ''
    field: str = ''


@dataclass(frozen=True)
class SourceRow:
    row: int
    number: str = ''
    drawing: str = ''
    name: str = ''
    work: str = ''
    material: str = ''
    length: str = ''
    quantity: str = ''
    unit: str = ''
    notes: str = ''


@dataclass(frozen=True)
class WorkbookRows:
    sheet: str
    header_row: int
    rows: tuple[SourceRow, ...]
    blank_rows: int
    quantity_basis: str
    length_unit: str
    warnings: tuple[Diagnostic, ...]
    errors: tuple[Diagnostic, ...]


@dataclass(frozen=True)
class _Cell:
    text: str
    kind: str
    formula: bool


def _read_xml(archive, path):
    return XML.fromstring(archive.read(path), parser=XML.XMLParser(target=_WorkbookTree()))


def _path(target):
    path = normpath(target.lstrip('/') if target.startswith('/') else f'xl/{target}')
    if not path.startswith('xl/'):
        raise WorkbookError('Компонент книги находится вне каталога xl.')
    return path


def _text(element):
    if element is None:
        return ''
    return ''.join(node.text or '' for tag in ('t', 'r/t')
                   for node in element.findall('/'.join(_NS + part for part in tag.split('/'))))


def _cells(element, row, strings):
    cells = {}
    for cell in element.findall(f'{_NS}c'):
        address = _ADDRESS.fullmatch(cell.get('r', ''))
        if address is None or int(address[2]) != row or address[1] in cells:
            raise WorkbookError('Некорректный или повторный адрес ячейки Excel.')
        kind = cell.get('t', 'n')
        value = cell.findtext(f'{_NS}v', '')
        if kind == 's':
            index = int(value)
            if index < 0:
                raise WorkbookError('Некорректная ссылка на строку Excel.')
            value = strings[index]
        elif kind == 'inlineStr':
            value = _text(cell.find(f'{_NS}is'))
        cells[address[1]] = _Cell(value, kind, cell.find(f'{_NS}f') is not None)
    return cells


def _header(cells):
    columns, length_unit, quantity_basis = {}, '', ''
    for column, cell in cells.items():
        if cell.formula:
            continue
        text = normalized(cell.text)
        if match := _LENGTH_HEADER.fullmatch(text):
            field, length_unit = 'length', match[1] or ''
        elif field := _HEADERS.get(text):
            if text == 'количество на узел':
                quantity_basis = 'per_parent'
            elif text == 'количество на оборудование':
                quantity_basis = 'total'
        if field:
            columns[column] = field
    if not _REQUIRED.issubset(columns.values()):
        return None
    if len(set(columns.values())) != len(columns):
        raise WorkbookError('В таблице повторяются заголовки полей импорта.')
    return columns, length_unit, quantity_basis


def _read_sheet(root, strings, remaining_rows):
    rows = {}
    for element in root.findall(f'{_NS}sheetData/{_NS}row'):
        row = int(element.attrib['r'])
        if len(rows) >= remaining_rows or not 1 <= row <= MAX_ROWS:
            raise WorkbookError(f'Превышен предел строк Excel ({MAX_ROWS}).')
        if row in rows:
            raise WorkbookError('В листе повторяется адрес строки.')
        rows[row] = _cells(element, row, strings)
    return rows


def _column_index(column):
    index = 0
    for char in column:
        index = index * 26 + ord(char) - ord('A') + 1
    return index


def _read_table(sheet, header_row, header, sheet_rows, root):
    columns, length_unit, quantity_basis = header
    data, warnings, errors = [], [], []
    for row, cells in sorted(sheet_rows.items()):
        if row <= header_row:
            continue
        values = {field: cells[column].text for column, field in columns.items() if column in cells}
        for column, cell in cells.items():
            if column not in columns:
                if cell.text or cell.formula:
                    warnings.append(Diagnostic('extra_cell', f'Ячейка {column}{row} вне полей импорта.', row,
                                               values.get('number', '')))
                continue
            if columns[column] == 'number' and cell.kind == 'n' and '.' in cell.text:
                errors.append(Diagnostic('numeric_number', 'Дробный номер позиции должен быть текстом.', row, cell.text))
            if cell.formula:
                issue = ('cached_formula', f'Использовано сохранённое значение формулы {column}{row}.')
                if cell.text == '':
                    issue = ('missing_formula_cache', f'В {column}{row} нет сохранённого результата формулы.')
                target = errors if cell.text == '' else warnings
                target.append(Diagnostic(*issue, row, values.get('number', ''), columns[column]))
            if cell.kind not in ('n', 's', 'str', 'inlineStr'):
                errors.append(Diagnostic('unsupported_cell', f'Неподдерживаемое значение в {column}{row}.',
                                         row, values.get('number', ''), columns[column]))
        if any(value.strip() for value in values.values()) or any(
            cell.formula for column, cell in cells.items() if column in columns
        ):
            data.append(SourceRow(row, **values))
    indices = [_column_index(column) for column in columns]
    for merged in root.findall(f'{_NS}mergeCells/{_NS}mergeCell'):
        ref = merged.attrib['ref']
        start, end = (_ADDRESS.fullmatch(address) for address in ref.split(':', 1))
        if start is None or end is None:
            raise WorkbookError('Некорректный диапазон объединения ячеек.')
        if int(end[2]) > header_row and any(
            _column_index(start[1]) <= index <= _column_index(end[1]) for index in indices
        ):
            row = max(int(start[2]), header_row + 1)
            source = next((item for item in data if item.row == row), None)
            errors.append(Diagnostic('merged_data', f'Ячейки {ref} объединены в области данных.',
                                     row, source.number if source else ''))
    blank_rows = max(sheet_rows, default=header_row) - header_row - len(data)
    return WorkbookRows(sheet, header_row, tuple(data), blank_rows, quantity_basis, length_unit,
                        tuple(warnings), tuple(errors))


def _read_workbook(archive, suffix):
    members = archive.infolist()
    if len(members) > MAX_MEMBERS or sum(item.file_size for item in members) > MAX_EXPANDED_BYTES:
        raise WorkbookError('Превышен предел распакованного содержимого Excel.')
    if len({item.filename for item in members}) != len(members):
        raise WorkbookError('В книге Excel повторяются имена компонентов.')
    types = _read_xml(archive, '[Content_Types].xml')
    if not any(node.get('PartName') == '/xl/workbook.xml' and node.get('ContentType') == _WORKBOOK_TYPES[suffix]
               for node in types.findall(f'{_TYPES}Override')):
        raise WorkbookError('Тип книги Excel не соответствует расширению.')

    relations = _read_xml(archive, 'xl/_rels/workbook.xml.rels')
    internal = {
        rel.attrib['Id']: rel.attrib for rel in relations.findall(_REL)
        if rel.get('TargetMode', 'Internal') == 'Internal'
    }
    strings = []
    for rel in internal.values():
        if rel['Type'].endswith('/sharedStrings'):
            strings = [_text(item) for item in _read_xml(archive, _path(rel['Target']))]
    workbook = _read_xml(archive, 'xl/workbook.xml')
    remaining_rows, tables = MAX_ROWS, []
    for sheet in workbook.findall(f'{_NS}sheets/{_NS}sheet'):
        rel = internal.get(sheet.attrib[_RID])
        if rel is None or not rel['Type'].endswith('/worksheet'):
            continue
        root = _read_xml(archive, _path(rel['Target']))
        sheet_rows = _read_sheet(root, strings, remaining_rows)
        remaining_rows -= len(sheet_rows)
        for row, cells in sheet_rows.items():
            if header := _header(cells):
                tables.append((sheet.attrib['name'], row, header, sheet_rows, root))
                break
        if len(tables) > 1:
            raise WorkbookError('Обнаружено несколько листов с подходящими таблицами.')
    if not tables:
        raise WorkbookError('Заголовки производственного отчёта не найдены.')
    return _read_table(*tables[0])


def read_workbook(file, *, filename):
    """Прочитать сохранённые значения OOXML из бинарного потока."""
    suffix = PurePath(filename).suffix.lower()
    if suffix not in _WORKBOOK_TYPES:
        raise WorkbookError('Поддерживаются файлы XLSX и XLSM.')
    try:
        data = file.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise WorkbookError('Файл Excel превышает предел 8 МиБ.')
        with ZipFile(BytesIO(data)) as archive:
            return _read_workbook(archive, suffix)
    except WorkbookError:
        raise
    except (BadZipFile, XML.ParseError, KeyError, IndexError, TypeError, ValueError, OSError,
            NotImplementedError, RuntimeError, CompressionError, OverflowError) as exc:
        raise WorkbookError('Файл Excel повреждён или использует неподдерживаемый формат.') from exc
