from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
import re

from warehouse.models import GoodsNomenclature, MetalNomenclature

from .parser import normalized


_SIZE = r'\d+(?:[.,]\d+)?(?:\s*[xх×]\s*\d+(?:[.,]\d+)?)*'
_KINDS = r'лист|труба|профиль|круг|квадрат|шестигранник|уголок'
_ENCODED = re.compile(
    rf'(?P<kind>{_KINDS})\s*\$d\s*[ø⌀]?(?P<size>{_SIZE})'
    r'(?:\s+гост[^;]*)?;\s*(?P<mark>[^;$]+)\$?', re.IGNORECASE,
)
_PLAIN = re.compile(
    rf'(?P<kind>{_KINDS})\s+[ø⌀]?(?P<size>{_SIZE})\s*(?:мм\s+|[-–]\s*|\s+)'
    r'(?P<mark>.+)', re.IGNORECASE,
)


@dataclass(frozen=True)
class MetalDescription:
    kind: str
    dimensions: tuple[Decimal, ...]
    mark: str


def _metal_key(kind, dimensions, mark):
    values = tuple(Decimal(value.replace(',', '.')) for value in re.split('[xх×]', normalized(dimensions)))
    kind = normalized(kind)
    if kind == 'труба' and len(values) == 3:
        kind = 'профиль'
    if kind == 'квадрат' and len(values) == 1:
        values *= 2
    return MetalDescription(kind, values, normalized(mark))


def describe_metal(description):
    value = normalized(description)
    match = _ENCODED.fullmatch(value) or _PLAIN.fullmatch(value)
    if match:
        mark = re.split(r'\s+гост\b', match['mark'], maxsplit=1)[0]
        return _metal_key(match['kind'], match['size'], mark)
    return None


class _Catalog:
    def __init__(self):
        self.metal = defaultdict(list)
        self.goods = defaultdict(list)
        self.metal_ids = set()
        self.goods_units = {}
        for metal in MetalNomenclature.objects.select_related('kind', 'mark').iterator():
            self.metal_ids.add(metal.pk)
            if metal.size_display:
                self.metal[_metal_key(metal.kind.name, metal.size_display, metal.mark.name)].append(metal.pk)
        for goods in GoodsNomenclature.objects.select_related('kind', 'spec__kind', 'spec__mark').iterator():
            self.goods_units[goods.pk] = goods.unit
            for label in {normalized(goods.name_display), normalized(goods.name)} - {''}:
                self.goods[label].append((goods.pk, goods.unit))

    def material(self, description, metal):
        matches = [('metal', pk, '') for pk in self.metal.get(metal, ())]
        matches.extend(('goods', pk, unit) for pk, unit in self.goods.get(normalized(description), ()))
        return sorted(matches)

    def purchased(self, name, drawing):
        matches = set()
        for value in (name, drawing):
            matches.update(self.goods.get(normalized(value), ()))
        return sorted(matches)
