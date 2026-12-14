from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from hashlib import sha256
from itertools import groupby
from operator import attrgetter

from equipment.models import AssemblyUnit, EquipmentVersion, Part, ProductionOperation, PurchasedComponent
from warehouse.models import GoodsKind

from .exceptions import InvalidStructure
from .excel_import.matching import MaterialClassifier
from .excel_import.parser import normalized
from .nomenclature import GOODS_RELATED, MATERIAL_RELATED, metal_nomenclature_name, nomenclature_snapshot, part_material
from .structure import _AssemblyTree
from .validation import _get_position, _operations_for_version, _part_composition_issues, _view_version


_GOODS_FIELDS = tuple(f'goods_nomenclature__{field}' for field in GOODS_RELATED)
_UNIT_LABELS = dict(GoodsKind.Unit.choices)


def report_parts(version):
    return version.parts.select_related(*MATERIAL_RELATED, *_GOODS_FIELDS)


def report_components(version):
    return version.purchased_components.select_related(*_GOODS_FIELDS)


def _historical(version):
    return version.status in (EquipmentVersion.Status.APPROVED, EquipmentVersion.Status.ARCHIVED)


@dataclass(frozen=True)
class RequirementPosition:
    position: Part | PurchasedComponent
    multiplier: int | None
    count: int | Decimal | None
    quantity: Decimal | None


@dataclass
class RequirementGroup:
    key: str
    unit: str
    metadata: dict
    rows: list[RequirementPosition] = field(default_factory=list)
    quantity: Decimal | None = None
    incomplete: bool = False
    linked: bool = True
    references: dict[str, None] = field(default_factory=dict)

    @property
    def unit_label(self):
        return _UNIT_LABELS.get(self.unit, '—')

    def add(self, row):
        self.rows.append(row)
        if row.quantity is None:
            self.incomplete = True
        else:
            self.quantity = (self.quantity or Decimal(0)) + row.quantity


@dataclass(frozen=True)
class MaterialRequirement:
    nomenclature_type: str
    nomenclature_id: int
    unit: str
    quantity: Decimal
    nomenclature_name: str = ''


@dataclass(frozen=True)
class MaterialReport:
    requirements: tuple[MaterialRequirement, ...]
    parts_without_material: tuple[Part, ...]
    parts_without_consumption: tuple[Part, ...]
    parts_with_missing_data: tuple[Part, ...]
    unlinked_requirements: tuple[tuple[str, str, Decimal], ...] = ()

    @property
    def is_complete(self):
        return not self.parts_with_missing_data


@dataclass(frozen=True)
class ComponentRequirement:
    nomenclature_id: int
    unit: str
    quantity: Decimal
    nomenclature_name: str = ''


@dataclass(frozen=True)
class ComponentReport:
    requirements: tuple[ComponentRequirement, ...]
    unlinked_components: tuple[PurchasedComponent, ...]

    @property
    def is_complete(self):
        return not self.unlinked_components


@dataclass(frozen=True)
class OperationSummary:
    operation_id: int
    description: str
    display_order: int | None


@dataclass
class ProductionPosition:
    position_id: int
    name: str
    drawing_number: str
    quantity: int
    parent_path: tuple[AssemblyUnit, ...]
    operations: list[OperationSummary] = field(default_factory=list)

    @property
    def parent(self):
        return self.parent_path[-1] if self.parent_path else None


@dataclass(frozen=True)
class ProductionAreaSummary:
    area_id: int
    area_name: str
    parts: tuple[ProductionPosition, ...]
    assemblies: tuple[ProductionPosition, ...]
    icon: str = 'tools'

    @property
    def total_parts(self):
        return sum(position.quantity for position in self.parts)

    @property
    def total_assemblies(self):
        return sum(position.quantity for position in self.assemblies)

    @property
    def unique_position_count(self):
        return len(self.parts) + len(self.assemblies)

    @property
    def total_items(self):
        return sum(position.quantity for position in (*self.parts, *self.assemblies))

    @property
    def operation_count(self):
        return sum(len(position.operations) for position in (*self.parts, *self.assemblies))

    @property
    def total_operation_executions(self):
        return sum(position.quantity * len(position.operations) for position in (*self.parts, *self.assemblies))


def effective_quantity(*, model, version_id, position_id, actor):
    """Фактическое количество узла, детали или комплектующего по идентификатору."""
    _view_version(version_id, actor)
    if model not in (AssemblyUnit, Part, PurchasedComponent):
        raise ValueError('Укажите модель сборочного узла, детали или комплектующего.')
    position = _get_position(model.objects.filter(version_id=version_id), position_id)
    tree = _AssemblyTree(version_id)
    if model is PurchasedComponent:
        with localcontext() as context:
            context.prec = tree.quantities.get(position.assembly_unit_id, 1).bit_length() + 12
            return tree.effective_quantity(position)
    return tree.effective_quantity(position)


def _position_metadata(version, item, snapshot, fallback):
    if _historical(version):
        return {'name': fallback, **snapshot} if isinstance(snapshot, dict) else {'name': fallback}
    return nomenclature_snapshot(item) if item is not None else {'name': fallback}


def _material_groups(version, tree, parts, *, classifier=None):
    groups, warnings = {}, defaultdict(list)
    unknown_units = set()
    if parts and classifier is None:
        classifier = MaterialClassifier()
    with localcontext() as context:
        # Запас на норму и сумму всех целочисленных множителей.
        context.prec = sum(tree.quantities.get(part.assembly_unit_id, 0) * part.quantity
                           for part in parts).bit_length() + 12
        for part in parts:
            display, metal = part_material(version, part, classifier)
            part.material_display = display
            codes = list(_part_composition_issues(part, has_operations=True))
            material = part.metal_nomenclature or part.goods_nomenclature
            kind = 'metal' if part.metal_nomenclature_id is not None else 'goods'
            unit = part.consumption_unit
            rate = part.material_consumption
            multiplier = tree.quantities.get(part.assembly_unit_id)
            invalid_rate = rate is not None and (
                rate <= 0 or unit not in GoodsKind.Unit.values or kind == 'metal' and unit == GoodsKind.Unit.PCS
            )
            if multiplier is None or invalid_rate or (part.metal_nomenclature_id and part.goods_nomenclature_id):
                codes.append('invalid_material_data')
            for code in codes:
                warnings[code].append(part)
            if material is None:
                _unlinked_material(groups, tree, part, display, metal, unit, multiplier, codes)
                continue

            identity = kind, material.pk
            key = (*identity, unit)
            if not unit:
                unknown_units.add(identity)
            if key not in groups:
                label = 'Металл' if kind == 'metal' else 'Товар'
                metadata = _position_metadata(version, material, part.material_snapshot, f'{label} №{material.pk}')
                if kind == 'metal':
                    metadata['name'] = metal_nomenclature_name(
                        material, part.material_snapshot if _historical(version) else None, classifier=classifier,
                    )
                groups[key] = RequirementGroup(
                    f'{kind}-{material.pk}-{unit or "unknown"}', unit, metadata,
                )
            count = tree.effective_quantity(part) if multiplier is not None else None
            quantity = count * rate if not codes else None
            groups[key].add(RequirementPosition(part, multiplier, count, quantity))

    for (kind, item_id, _), group in groups.items():
        group.incomplete |= (kind, item_id) in unknown_units or (kind, item_id, '') in groups
    return groups, warnings


def _unlinked_material(groups, tree, part, display, metal, unit, multiplier, codes):
    if not display['raw'].strip():
        return
    identity = sha256(repr(metal.identity if metal else normalized(display['name'])).encode()).hexdigest()
    key = ('source', identity, unit)
    if key not in groups:
        metadata = {
            'name': display['name'], 'kind': display.get('kind', '').capitalize(),
            'type': display.get('material_type', '').capitalize(),
            'mark': display.get('warehouse_mark') or display.get('mark', ''),
            'size': '×'.join(display.get('dimensions', ())).replace('.', ','),
        }
        groups[key] = RequirementGroup(f'unlinked-{identity}-{unit or "unknown"}', unit, metadata, linked=False)
    count = tree.effective_quantity(part) if multiplier is not None else None
    quantity = count * part.material_consumption if set(codes) == {'unlinked_material'} else None
    groups[key].add(RequirementPosition(part, multiplier, count, quantity))


def material_requirements(*, version_id, actor):
    """Вернуть известную потребность и неполные позиции для существующих потребителей."""
    version = _view_version(version_id, actor)
    tree = _AssemblyTree(version.pk)
    parts = list(report_parts(version))
    groups, warnings = _material_groups(version, tree, parts)
    without_material = set(warnings['missing_material']) | set(warnings['unlinked_material'])
    missing = without_material | set(warnings['missing_consumption']) | set(warnings['invalid_material_data'])
    return MaterialReport(
        tuple(MaterialRequirement(*key, group.quantity, group.metadata['name'])
              for key, group in sorted(groups.items()) if group.linked and group.quantity is not None),
        tuple(part for part in parts if part in without_material),
        tuple(warnings['missing_consumption']), tuple(part for part in parts if part in missing),
        tuple((group.metadata['name'], group.unit, group.quantity) for group in groups.values()
              if not group.linked and group.quantity is not None),
    )


def _component_groups(version, tree, components):
    groups = {}
    with localcontext() as context:
        context.prec = sum(tree.quantities.get(item.assembly_unit_id, 1) for item in components).bit_length() + 12
        for item in components:
            linked = item.goods_nomenclature_id is not None
            source = item.excel_source if isinstance(item.excel_source, dict) else {}
            key = (item.goods_nomenclature_id, item.unit) if linked else (None, item.pk)
            if key not in groups:
                name = (f'Товар №{item.goods_nomenclature_id}' if linked else
                        item.source_label or 'Неподвязанное комплектующее')
                identity = f'goods-{item.goods_nomenclature_id}-{item.unit}' if linked else f'source-{item.pk}'
                groups[key] = RequirementGroup(
                    identity, item.unit, _position_metadata(
                        version, item.goods_nomenclature, item.nomenclature_snapshot, name,
                    ), linked=linked,
                )
            group = groups[key]
            reference = source.get('drawing') or group.metadata.get('reference')
            if reference:
                group.references[str(reference)] = None
            multiplier = tree.quantities.get(item.assembly_unit_id)
            group.add(RequirementPosition(item, multiplier, item.quantity, tree.effective_quantity(item)))
    return groups


def component_report(*, version_id, actor):
    """Объединить потребность по номенклатуре и сохранённой единице количества."""
    version = _view_version(version_id, actor)
    tree = _AssemblyTree(version.pk)
    components = list(report_components(version))
    groups = _component_groups(version, tree, components)
    return ComponentReport(
        tuple(ComponentRequirement(*key, groups[key].quantity, groups[key].metadata['name'])
              for key in sorted(key for key in groups if key[0] is not None)),
        tuple(item for item in components if item.goods_nomenclature_id is None),
    )


def component_requirements(*, version_id, actor):
    """Вернуть сводные количества для существующих потребителей сервиса."""
    return component_report(version_id=version_id, actor=actor).requirements


def production_area_summary(*, version_id, actor):
    """Сгруппировать позиции и операции. Одна позиция учитывается один раз на участке."""
    version = _view_version(version_id, actor)
    tree = _AssemblyTree(version.pk)
    return _production_area_summary(version, tree, _report_operations(version))


def _report_operations(version):
    return _operations_for_version(version.pk).select_related('area', 'part', 'assembly_unit').order_by(
        'area__display_order', 'area__name', 'area_id', *ProductionOperation._meta.ordering,
    )


def _production_area_summary(version, tree, operations, *, include_paths=True):
    summaries = []
    for area_id, area_operations in groupby(operations, key=attrgetter('area_id')):
        parts, assemblies = {}, {}
        names = set()
        for operation in area_operations:
            position = operation.part if operation.part_id is not None else operation.assembly_unit
            if position is None or position.version_id != version.pk:
                raise InvalidStructure('Операция ссылается на позицию за пределами своей версии.')
            area = operation.area
            if operation.area_name_snapshot:
                names.add(operation.area_name_snapshot)
            is_part = operation.part_id is not None
            positions = parts if is_part else assemblies
            if position.pk not in positions:
                parent_id = position.assembly_unit_id if is_part else position.parent_id
                positions[position.pk] = ProductionPosition(
                    position.pk, position.name, position.drawing_number, tree.effective_quantity(position),
                    tree.path(parent_id) if include_paths else (),
                )
            positions[position.pk].operations.append(
                OperationSummary(operation.pk, operation.work_description, operation.display_order),
            )
        area_name = area.name
        if _historical(version):
            area_name = ' / '.join(sorted(names)) or f'Участок №{area_id}'
        summaries.append(ProductionAreaSummary(
            area_id, area_name, tuple(parts.values()), tuple(assemblies.values()), area.display_icon,
        ))
    return tuple(summaries)
