from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from itertools import groupby
from operator import attrgetter

from equipment.models import AssemblyUnit, Part, ProductionOperation, PurchasedComponent
from warehouse.models import GoodsKind

from .exceptions import InvalidStructure
from .structure import _AssemblyTree
from .validation import _get_position, _operations_for_version, _view_version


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


def material_requirements(*, version_id, actor):
    """Объединить потребность по каталогу, номенклатуре и единице расхода."""
    version = _view_version(version_id, actor)
    tree = _AssemblyTree(version.pk)
    quantities = defaultdict(Decimal)
    names = {}
    without_material, without_consumption, missing_data, complete = [], [], [], []

    for part in version.parts.select_related(
        'metal_nomenclature__kind', 'metal_nomenclature__mark',
        'goods_nomenclature__spec__kind', 'goods_nomenclature__spec__mark',
    ):
        if part.metal_nomenclature_id is None and part.goods_nomenclature_id is None:
            without_material.append(part)
        if part.material_consumption is None:
            without_consumption.append(part)

        material_ids = part.metal_nomenclature_id, part.goods_nomenclature_id
        if (
            sum(material_id is not None for material_id in material_ids) != 1
            or part.material_consumption is None or part.material_consumption <= 0
            or part.consumption_unit not in GoodsKind.Unit.values
            or (part.metal_nomenclature_id is not None and part.consumption_unit == GoodsKind.Unit.PCS)
            or part.assembly_unit_id not in tree.quantities
        ):
            missing_data.append(part)
            continue

        if part.metal_nomenclature_id is not None:
            key = ('metal', part.metal_nomenclature_id, part.consumption_unit)
            nomenclature = part.metal_nomenclature
        else:
            key = ('goods', part.goods_nomenclature_id, part.consumption_unit)
            nomenclature = part.goods_nomenclature
        names[key] = part.material_snapshot.get('name') or nomenclature.name_display
        complete.append((key, tree.effective_quantity(part), part.material_consumption))

    with localcontext() as context:
        # Разрядность суммы целых множителей и запас на 12 цифр нормы.
        context.prec = sum(count for _, count, _ in complete).bit_length() + 12
        for key, count, consumption in complete:
            quantities[key] += count * consumption
    return MaterialReport(
        tuple(MaterialRequirement(*key, quantity, names[key]) for key, quantity in sorted(quantities.items())),
        tuple(without_material), tuple(without_consumption), tuple(missing_data),
    )


def component_report(*, version_id, actor):
    """Объединить потребность по номенклатуре и сохранённой единице количества."""
    version = _view_version(version_id, actor)
    tree = _AssemblyTree(version.pk)
    components, unlinked = [], []
    for item in version.purchased_components.select_related(
        'goods_nomenclature__spec__kind', 'goods_nomenclature__spec__mark',
    ):
        (unlinked if item.goods_nomenclature_id is None else components).append(item)
    quantities = defaultdict(Decimal)
    names = {}
    with localcontext() as context:
        context.prec = sum(tree.quantities.get(item.assembly_unit_id, 1) for item in components).bit_length() + 12
        for item in components:
            key = item.goods_nomenclature_id, item.unit
            quantities[key] += tree.effective_quantity(item)
            names[key] = str(item)
    return ComponentReport(
        tuple(ComponentRequirement(*key, quantity, names[key]) for key, quantity in sorted(quantities.items())),
        tuple(unlinked),
    )


def component_requirements(*, version_id, actor):
    """Вернуть сводные количества для существующих потребителей сервиса."""
    return component_report(version_id=version_id, actor=actor).requirements


def production_area_summary(*, version_id, actor):
    """Сгруппировать позиции и операции. Одна позиция учитывается один раз на участке."""
    version = _view_version(version_id, actor)
    tree = _AssemblyTree(version.pk)
    operations = _operations_for_version(version.pk).select_related('area', 'part', 'assembly_unit').order_by(
        'area__display_order', 'area__name', 'area_id', *ProductionOperation._meta.ordering,
    )
    summaries = []
    for area_id, area_operations in groupby(operations, key=attrgetter('area_id')):
        parts, assemblies = {}, {}
        names = set()
        area_name = ''
        for operation in area_operations:
            position = operation.part if operation.part_id is not None else operation.assembly_unit
            if position is None or position.version_id != version.pk:
                raise InvalidStructure('Операция ссылается на позицию за пределами своей версии.')
            area_name = operation.area.name
            if operation.area_name_snapshot:
                names.add(operation.area_name_snapshot)
            is_part = operation.part_id is not None
            positions = parts if is_part else assemblies
            if position.pk not in positions:
                parent_id = position.assembly_unit_id if is_part else position.parent_id
                positions[position.pk] = ProductionPosition(
                    position.pk, position.name, position.drawing_number, tree.effective_quantity(position),
                    tree.path(parent_id),
                )
            positions[position.pk].operations.append(
                OperationSummary(operation.pk, operation.work_description, operation.display_order),
            )
        if len(names) == 1:
            area_name = names.pop()
        summaries.append(ProductionAreaSummary(area_id, area_name, tuple(parts.values()), tuple(assemblies.values())))
    return tuple(summaries)
