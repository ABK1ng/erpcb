from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
import re
import unicodedata

from warehouse.models import GoodsNomenclature, MaterialGradeMatch, MaterialMark, MaterialType, MetalKind, MetalNomenclature
from warehouse.models.material_match import grade_key

from .parser import normalized


_NUMBER = r'[0-9]{1,10}(?:[.,][0-9]{1,8})?'
_SIZE = rf'{_NUMBER}(?:\s*[*xх×]\s*{_NUMBER}){{0,3}}'
_GEOMETRY = re.compile(
    rf'^(?:\s*\$\s*[dд]\s*|\s*[:=]?\s+|(?=[øØ⌀∅φфdд]))(?:[øØ⌀∅φфdд]\s*)?'
    rf'(?P<size>{_SIZE})(?:\s*мм\b)?(?=$|[\s;$–—-])', re.IGNORECASE,
)
_STANDARD = re.compile(
    r'\b(?P<code>[гg][оo][сs][тt](?:\s*[рp](?=\s*\d))?|ту)\s*'
    r'(?P<number>[0-9]+(?:\s*[.\-–—]\s*[0-9]+)*)', re.IGNORECASE,
)
_DEFAULT_KINDS = ('лист', 'труба', 'профиль', 'круг', 'квадрат', 'шестигранник', 'уголок')
_DEFAULT_TYPES = ('нержавейка', 'сталь', 'алюминий', 'бронза', 'пластик')
_SHAPE_ALIASES = {'труба профильная': 'профиль', 'труба круглая': 'труба', 'пруток': 'круг'}
_SHAPE_LABELS = {'профиль': 'Труба профильная', 'труба': 'Труба круглая'}
_TYPE_ALIASES = {
    'нержавеющая сталь': 'нержавейка', 'полиацеталь': 'пластик', 'полиамид': 'пластик',
    'смесь резиновая': 'резина',
}
_GRADE_TYPES = (
    (r'БР[А-Я]', 'бронза'),
    (r'AISI\d|\d{2}X\d+H\d+|\d{2}X13', 'нержавейка'),
    (r'(?:АД|АМГ|АК|Д|В)\d', 'алюминий'),
    (r'PE\d|ПОМ|ZEDEX|ФТОРОПЛАСТ', 'пластик'),
    (r'CT\d|\d{2}(?:X[А-ЯA-Z0-9]*)?$', 'сталь'),
)
_UNSPECIFIED = {'без указания материала', 'не определено', 'не указан материал'}


def _decimal(value):
    number = format(value, 'f')
    return number.rstrip('0').rstrip('.') if '.' in number else number


def format_material(kind, dimensions, mark, *, fallback=''):
    dimensions = tuple(dimensions)
    size = '×'.join(_decimal(number).replace('.', ',') for number in dimensions)
    shape = _SHAPE_LABELS.get(normalized(kind), kind.capitalize())
    if normalized(kind) == 'труба' and len(dimensions) != 2:
        shape = kind.capitalize()
    return ' '.join(filter(None, (shape, size, mark))) or fallback


@dataclass(frozen=True)
class MetalDescription:
    kind: str
    dimensions: tuple[Decimal, ...]
    mark: str
    rolling_standard: str = ''
    material_standard: str = ''
    material_type: str = ''
    warehouse_mark: str = ''
    technical_designation: str = ''
    rolling_standard_code: str = ''
    material_standard_code: str = ''
    label: str = ''
    standards: tuple[str, ...] = ()

    @property
    def name(self):
        if not self.kind and self.material_type == 'сталь' and self.mark.isdecimal() and not self.warehouse_mark:
            return f'Сталь {self.mark}'
        return format_material(self.kind, self.dimensions, self.warehouse_mark or self.mark,
                               fallback=self.label or self.material_type.capitalize())

    @property
    def identity(self):
        return (self.kind, tuple(map(_decimal, self.dimensions)),
                grade_key(self.warehouse_mark or self.mark), self.material_type, normalized(self.label))

    def as_data(self):
        return {
            'kind': self.kind, 'dimensions': list(map(_decimal, self.dimensions)),
            'mark': self.mark, 'rolling_standard': self.rolling_standard,
            'material_standard': self.material_standard, 'material_type': self.material_type,
            'warehouse_mark': self.warehouse_mark, 'technical_designation': self.technical_designation,
            'rolling_standard_code': self.rolling_standard_code, 'material_standard_code': self.material_standard_code,
            'label': self.label, 'standards': list(self.standards),
        }


def _standard(match):
    return re.sub(r'\s+', '', match['number']).replace('–', '-').replace('—', '-') if match else ''


def _standard_code(match):
    if not match:
        return ''
    code = normalized(match['code'])
    return 'ТУ' if code == 'ту' else 'ГОСТ Р' if code.endswith(('р', 'p')) else 'ГОСТ'


def _plain(text):
    return ' '.join(unicodedata.normalize('NFKC', text).replace('$', ' ').split())


def material_label(text, metal=None):
    if metal:
        return metal.name
    clean = re.sub(r'\$\s*[dд]', ' ', text, flags=re.IGNORECASE)
    clean = _STANDARD.sub('', clean).strip(' ;$–—-')
    return _plain(clean)


def _mark(text, types):
    standard = _STANDARD.search(text)
    name = text[:standard.start()] if standard else text
    name = _plain(name.strip(' \t\r\n;$:-–—'))
    labels = {**{item: item for item in types},
              **{item: kind for item, kind in _TYPE_ALIASES.items() if kind in types}}
    for candidate in sorted(labels, key=len, reverse=True):
        if normalized(name) == candidate or normalized(name).startswith(candidate + ' '):
            return name[len(candidate):].strip(), labels[candidate], standard
    return name, '', standard


def _infer_type(mark):
    return next((kind for pattern, kind in _GRADE_TYPES
                 if re.match(pattern, mark.upper()) or re.match(pattern, grade_key(mark))), '')


def describe_metal(description, kinds=_DEFAULT_KINDS, types=_DEFAULT_TYPES):
    value = ' '.join(unicodedata.normalize('NFKC', description).strip(' $\t\r\n').split())
    folded = normalized(value)
    if not folded or folded in _UNSPECIFIED:
        return None
    standards = tuple(f'{_standard_code(item)} {_standard(item)}' for item in _STANDARD.finditer(value))
    shapes = {**{kind: kind for kind in kinds}, **_SHAPE_ALIASES}
    for shape in sorted(shapes, key=len, reverse=True):
        if not folded.startswith(shape):
            continue
        kind = shapes[shape]
        tail = value[len(shape):]
        designation = ''
        if shape == 'пруток' and (token := re.match(r'\s+(ПКР[А-Я]+)(?=\s)', tail, re.IGNORECASE)):
            designation = token[1]
            tail = tail[token.end():]
        match = _GEOMETRY.match(tail)
        if not match and tail and not tail[0].isspace() and tail[0] not in ';$':
            continue
        tail = (tail[match.end():] if match else tail).lstrip()
        rolling = _STANDARD.match(tail)
        before, separator, after = tail.partition(';')
        if separator and (rolling or not before.strip()):
            tail = after
        elif rolling:
            tail = tail[rolling.end():]
        mark, material_type, standard = _mark(tail, types)
        dimensions = tuple(Decimal(bit.strip().replace(',', '.')) for bit in
                           re.split(r'[*xх×]', match['size'], flags=re.IGNORECASE)) if match else ()
        if shape == 'пруток' and len(dimensions) > 1:
            break
        if kind == 'труба' and len(dimensions) == 3:
            kind = 'профиль'
        if kind == 'квадрат' and len(dimensions) == 1:
            dimensions *= 2
        if kind == 'уголок' and len(dimensions) == 2:
            dimensions = (dimensions[0], *dimensions)
        return MetalDescription(
            kind, dimensions, mark, _standard(rolling), _standard(standard), material_type,
            technical_designation=designation, rolling_standard_code=_standard_code(rolling),
            material_standard_code=_standard_code(standard), standards=standards,
        )

    mark, material_type, standard = _mark(value, types)
    if mark or material_type or standard:
        return MetalDescription('', (), mark, material_standard=_standard(standard),
                                material_type=material_type, material_standard_code=_standard_code(standard),
                                standards=standards)
    return None


class MaterialClassifier:
    def __init__(self):
        self.kinds = tuple(normalized(name) for name in MetalKind.objects.values_list('name', flat=True))
        self.types = {normalized(name): pk for pk, name in MaterialType.objects.values_list('pk', 'name')}
        self.marks = defaultdict(list)
        for mark in MaterialMark.objects.select_related('material_type'):
            self.marks[grade_key(mark.name)].append(mark)
        self.aliases = {item.source_key: item for item in MaterialGradeMatch.objects.filter(
            is_active=True,
        ).select_related('target_mark__material_type')}

    def rule_for(self, metal):
        rule = self.aliases.get(grade_key(metal.mark))
        if rule and (rule.source_type_id is None or rule.source_type_id == self.types.get(metal.material_type)):
            return rule
        return None

    def describe(self, text):
        metal = describe_metal(text, self.kinds, self.types)
        if metal is None:
            return None
        source_type = metal.material_type
        marks = self.marks.get(grade_key(metal.mark), ())
        mark_types = {normalized(mark.material_type.name) for mark in marks}
        inferred = next(iter(mark_types)) if len(mark_types) == 1 else _infer_type(metal.mark)
        if not source_type or source_type == 'сталь' and inferred == 'нержавейка':
            source_type = inferred
        metal = replace(metal, material_type=source_type)
        rule = self.rule_for(metal)
        if rule:
            source_type = source_type or normalized(rule.target_mark.material_type.name)
            return replace(metal, warehouse_mark=rule.target_mark.name, material_type=source_type)
        exact = [mark for mark in marks if not source_type or mark.material_type_id == self.types.get(source_type)]
        if len(exact) == 1:
            return replace(metal, warehouse_mark=exact[0].name)
        if not (metal.kind or source_type or marks) and metal.material_standard and ' ' in metal.mark:
            return replace(metal, label=metal.mark, mark='')
        if metal.kind or source_type or metal.material_standard or marks:
            return metal
        return None

    def unknown_mark(self, metal):
        return bool(metal and metal.mark and not metal.warehouse_mark
                    and grade_key(metal.mark) not in self.marks)


class _Catalog(MaterialClassifier):
    def __init__(self):
        super().__init__()
        self.metal = defaultdict(list)
        self.goods = defaultdict(list)
        self.metal_ids = set()
        self.goods_units = {}
        for metal in MetalNomenclature.objects.select_related('kind', 'mark').iterator():
            self.metal_ids.add(metal.pk)
            geometry = tuple(getattr(metal, field, None) for field in metal.kind.geometry_fields)
            if geometry and all(value is not None for value in geometry) and metal.type_id == metal.mark.material_type_id:
                self.metal[normalized(metal.kind.name), geometry].append(metal)
        for goods in GoodsNomenclature.objects.select_related('kind', 'spec__kind', 'spec__mark').iterator():
            self.goods_units[goods.pk] = goods.unit
            for label in {normalized(goods.name_display), normalized(goods.name)} - {''}:
                self.goods[label].append((goods.pk, goods.unit))

    def material_matches(self, description, metal):
        # Записи проката сопоставляются по атрибутам. Точные товарные названия
        # применяются для материалов без структуры проката.
        if metal is None or not metal.kind:
            matches = [('goods', pk, unit) for pk, unit in self.goods.get(normalized(description), ())]
            return sorted(matches), None
        grade = grade_key(metal.mark)
        if not grade or not all(metal.dimensions):
            return [], None
        source_type = self.types.get(metal.material_type)
        candidates = self.metal.get((metal.kind, metal.dimensions), ())
        matches = [item for item in candidates if grade_key(item.mark.name) == grade
                   and (source_type is None or source_type == item.type_id)]
        rule = self.rule_for(metal)
        if not matches and rule:
            matches = [item for item in candidates if item.mark_id == rule.target_mark_id]
            if matches:
                return sorted(('metal', item.pk, '') for item in matches), rule.pk
        return sorted(('metal', item.pk, '') for item in matches), None

    def material(self, description, metal):
        return self.material_matches(description, metal)[0]

    def purchased(self, name, drawing):
        matches = set()
        for value in (name, drawing):
            matches.update(self.goods.get(normalized(value), ()))
        return sorted(matches)
