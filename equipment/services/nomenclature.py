from itertools import islice

from equipment.access import EquipmentAccess
from equipment.models import EquipmentVersion
from equipment.permissions import CREATE_TEMPLATES, EDIT_ASSIGNED, VIEW_TEMPLATES
from warehouse.models import GoodsNomenclature, MetalNomenclature

from .excel_import.matching import describe_metal, format_material, material_label
from .validation import _get_position


MATERIAL_RELATED = (
    'metal_nomenclature__kind', 'metal_nomenclature__mark', 'metal_nomenclature__type',
)
GOODS_RELATED = ('kind', 'spec__kind', 'spec__mark', 'spec__type')


def nomenclature_snapshot(item):
    if isinstance(item, MetalNomenclature):
        return {
            'name': item.name_display, 'kind': item.kind.name, 'mark': item.mark.name,
            'unit': item.arrival_unit, 'type': item.type.name, 'size': item.size_display,
            'geometry': {
                field: str(value) for field in ('thickness_mm', 'width_mm', 'height_mm', 'diameter_mm')
                if (value := getattr(item, field)) is not None
            },
        }
    spec = item.spec
    return {
        'name': item.name_display, 'unit': item.unit, 'kind': item.kind.name,
        'size': spec.name if spec is not None else '',
        'type': spec.type.name if spec is not None and spec.type_id else '',
        'mark': spec.mark.name if spec is not None and spec.mark_id else '',
        'reference': item.name if item.name != item.name_display else '',
    }


def nomenclature_label(item):
    if isinstance(item, MetalNomenclature):
        return f'{metal_nomenclature_name(item)} · {item.type.name} · металл №{item.pk}'
    spec = item.spec
    details = [item.name_display]
    if item.name and item.name != item.name_display:
        details.append(item.name)
    if not spec:
        details.append(item.kind.name)
    if spec and spec.type:
        details.append(spec.type.name)
    details.extend((item.kind.get_unit_display(), f'товар №{item.pk}'))
    return ' · '.join(details)


def metal_nomenclature_name(item, snapshot=None, *, classifier=None):
    describe = classifier.describe if classifier else describe_metal
    if snapshot and (name := snapshot.get('name')):
        return material_label(name, describe(name))
    dimensions = (getattr(item, field) for field in item.kind.geometry_fields or ())
    name = format_material(item.kind.name, (size for size in dimensions if size is not None), item.mark.name)
    return material_label(name, describe(name)) if classifier else name


def part_material(version, part, classifier):
    source = part.excel_source if isinstance(part.excel_source, dict) else {}
    raw = str(source.get('material') or '')
    item = part.metal_nomenclature or part.goods_nomenclature
    historical = version.status in (EquipmentVersion.Status.APPROVED, EquipmentVersion.Status.ARCHIVED)
    snapshot = part.material_snapshot if historical and isinstance(part.material_snapshot, dict) else {}
    link_name = (metal_nomenclature_name(item, snapshot) if part.metal_nomenclature_id
                 else snapshot.get('name') or (item.name_display if item else ''))
    metal = classifier.describe(raw)
    data = metal.as_data() if metal else {}
    data.update(
        name=material_label(raw, metal) if raw else link_name,
        raw=raw, link_name=link_name, consumption=part.material_consumption, unit=part.consumption_unit,
    )
    return data, metal


def search_nomenclature(*, actor, query, version_id=None, goods_only=False, detailed=False):
    """Найти складские позиции для нового шаблона или доступного черновика."""
    access = EquipmentAccess.for_user(actor)
    if version_id is None:
        access.require(CREATE_TEMPLATES)
    else:
        access.require(VIEW_TEMPLATES)
        version = _get_position(EquipmentVersion.objects.select_related('equipment'), version_id)
        access.require_version(EDIT_ASSIGNED, version)

    return _search_nomenclature(query, goods_only=goods_only, detailed=detailed)


def _search_nomenclature(query, *, goods_only=False, detailed=False):
    terms = query.casefold().split()
    if not terms:
        return ()
    matches = []
    for kind, items in (
        ('metal', MetalNomenclature.objects.select_related('kind', 'type', 'mark')),
        ('goods', GoodsNomenclature.objects.select_related('kind', 'spec__kind', 'spec__mark', 'spec__type')),
    ):
        if goods_only and kind != 'goods':
            continue
        named = ((item, nomenclature_label(item)) for item in items.order_by('pk').iterator())
        matches.extend(
            (kind, item.pk, label if detailed else item.name_display) for item, label in islice(
                ((item, label) for item, label in named if all(
                    term in f'{label} {item.name_display}'.casefold() for term in terms
                )), 20,
            )
        )
    return tuple(matches)
