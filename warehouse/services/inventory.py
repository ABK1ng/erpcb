import uuid
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from warehouse.models import (
    GoodsKind, GoodsMovement, GoodsPiece, InventoryGoodsCount, InventoryMetalCount,
    InventorySession, MetalInventoryLine, MetalMovement, MetalNomenclature, MetalPiece, Warehouse,
    WarehouseOperation as Operation,
)
from warehouse.permissions import WarehousePermissions

from .goods import validate_amount
from .metal_calc import mm_to_kg
from .stock_lock import lock_warehouse


@transaction.atomic
def start_inventory(warehouse_id, responsible, *, opened_by):
    WarehousePermissions(opened_by).require(Operation.INVENTORY, warehouse_id)
    if not WarehousePermissions(responsible).allows(Operation.INVENTORY, warehouse_id):
        raise ValidationError('У выбранного сотрудника нет права проводить инвентаризацию на этом складе.')
    warehouse = lock_warehouse(warehouse_id)
    if warehouse is None or not warehouse.is_active:
        raise ValidationError('Выберите действующий склад.')
    if InventorySession.objects.filter(warehouse=warehouse, status=InventorySession.Status.OPEN).exists():
        raise ValidationError('На этом складе уже идёт инвентаризация.')
    return InventorySession.objects.create(warehouse=warehouse, responsible=responsible, opened_by=opened_by)


def open_session(session, revision=None):
    lock_warehouse(session.warehouse_id)
    session.refresh_from_db()
    if session.status != InventorySession.Status.OPEN:
        raise ValidationError('Эта инвентаризация уже завершена.')
    if revision is not None and session.revision != revision:
        raise ValidationError('Пересчёт изменился. Проверьте обновлённые данные и повторите действие.')
    return session


def advance_revision(session):
    session.revision += 1
    session.save(update_fields=['revision'])


def counts_metal(warehouse):
    return warehouse.kind != Warehouse.Kind.GOODS or warehouse.metal_pieces.exists()


def counts_goods(warehouse):
    return warehouse.kind != Warehouse.Kind.METAL or warehouse.goods_pieces.filter(
        issued_to__isnull=True, issued_at__isnull=True,
    ).exists()


@transaction.atomic
def add_metal_count(session, *, revision, nomenclature, storage_location, count, length_mm, width_mm, height_mm):
    session = open_session(session, revision)
    if not counts_metal(session.warehouse):
        raise ValidationError('На этом складе учитываются товары.')

    weight_kg = None
    if nomenclature.arrival_unit == MetalNomenclature.ArrivalUnit.KG and length_mm:
        weight_kg = mm_to_kg(length_mm, nomenclature)
    stock = dict(
        nomenclature=nomenclature, storage_location=storage_location, length_mm=length_mm,
        width_mm=width_mm, height_mm=height_mm, weight_kg=weight_kg,
    )
    MetalPiece(warehouse=session.warehouse, **stock).full_clean()
    InventoryMetalCount.objects.create(session=session, count=count, **stock)
    advance_revision(session)


@transaction.atomic
def add_goods_count(session, *, revision, nomenclature, storage_location, quantity, length_mm):
    session = open_session(session, revision)
    if not counts_goods(session.warehouse):
        raise ValidationError('На этом складе учитывается металл.')
    validate_amount(nomenclature.unit, quantity, length_mm)
    if nomenclature.is_returnable and nomenclature.unit == GoodsKind.Unit.PCS and quantity > 10000:
        raise ValidationError('В одной строке можно записать до 10 000 единиц возвратного товара.')
    stock = dict(
        nomenclature=nomenclature, storage_location=storage_location, quantity=quantity, length_mm=length_mm,
    )
    GoodsPiece(warehouse=session.warehouse, **stock).full_clean()
    InventoryGoodsCount.objects.create(session=session, **stock)
    advance_revision(session)


@transaction.atomic
def remove_count(session, category, line_id):
    session = open_session(session)
    lines = session.metal_counts if category == 'metal' else session.goods_counts
    if lines.filter(pk=line_id).delete()[0]:
        advance_revision(session)


def metal_key(piece):
    if piece.length_mm is not None:
        return piece.nomenclature_id, piece.length_mm, None, None
    if piece.width_mm is not None and piece.height_mm is not None:
        width, height = sorted((piece.width_mm, piece.height_mm))
        return piece.nomenclature_id, None, width, height
    return piece.nomenclature_id, None, piece.width_mm, piece.height_mm


@dataclass
class Difference:
    category: str
    item: MetalPiece | GoodsPiece | InventoryMetalCount | InventoryGoodsCount
    expected: int | Decimal
    actual: int | Decimal
    pieces: tuple = ()

    @property
    def delta(self):
        return self.actual - self.expected

    @property
    def unit(self):
        if self.category == 'metal':
            return 'шт.'
        return 'мм' if self.item.length_mm is not None else self.item.nomenclature.kind.get_unit_display()


class Reconciliation:
    def __init__(self, session):
        self.session = session
        self.metal_stock = MetalPiece.objects.filter(warehouse_id=session.warehouse_id)
        self.goods_stock = GoodsPiece.objects.filter(
            warehouse_id=session.warehouse_id, issued_to__isnull=True, issued_at__isnull=True,
        )
        self.metal_counts = list(session.metal_counts.select_related('nomenclature__kind', 'nomenclature__mark').order_by('pk'))
        self.goods_counts = list(session.goods_counts.select_related(
            'nomenclature__kind', 'nomenclature__spec__kind', 'nomenclature__spec__mark',
        ).order_by('pk'))
        self.differences = [*self.metal_differences(), *self.goods_differences()]

    def metal_differences(self):
        before = defaultdict(list)
        after = defaultdict(list)
        for piece in self.metal_stock.select_related('nomenclature__kind', 'nomenclature__mark').order_by('pk'):
            before[metal_key(piece)].append(piece)
        for line in self.metal_counts:
            after[metal_key(line)].extend([line] * line.count)
        for key in dict.fromkeys([*before, *after]):
            expected, actual = before[key], after[key]
            if len(expected) != len(actual):
                difference = actual[len(expected):] or expected[len(actual):]
                yield Difference('metal', difference[0], len(expected), len(actual), tuple(difference))

    def goods_differences(self):
        before = defaultdict(int)
        after = defaultdict(int)
        items = {}
        pieces = self.goods_stock.select_related(
            'nomenclature__kind', 'nomenclature__spec__kind', 'nomenclature__spec__mark',
        ).order_by('pk')
        for rows, totals in ((pieces, before), (self.goods_counts, after)):
            for item in rows:
                key = (item.nomenclature_id, item.length_mm is not None)
                totals[key] += item.length_mm if item.length_mm is not None else item.quantity
                items[key] = item
        for key, item in items.items():
            if before[key] != after[key]:
                yield Difference('goods', item, before[key], after[key])

    def replace_stock(self):
        legacy_lines = MetalInventoryLine.objects.filter(piece__in=self.metal_stock)
        legacy_lines = list(legacy_lines.select_related('piece__nomenclature__kind', 'piece__nomenclature__mark'))
        for line in legacy_lines:
            if not line.piece_description:
                line.piece_description = str(line.piece)
            line.piece = None
        MetalInventoryLine.objects.bulk_update(legacy_lines, ['piece_description', 'piece'])
        self.metal_stock.delete()
        self.goods_stock.delete()

        base = dict(warehouse_id=self.session.warehouse_id, created_by_id=self.session.opened_by_id)
        MetalPiece.objects.bulk_create([
            MetalPiece(
                **base, nomenclature_id=line.nomenclature_id, storage_location_id=line.storage_location_id,
                length_mm=line.length_mm, width_mm=line.width_mm, height_mm=line.height_mm, weight_kg=line.weight_kg,
            )
            for line in self.metal_counts for _ in range(line.count)
        ])
        goods = []
        for line in self.goods_counts:
            individual = line.nomenclature.is_returnable and line.nomenclature.unit == GoodsKind.Unit.PCS
            for _ in range(int(line.quantity) if individual else 1):
                goods.append(GoodsPiece(
                    **base, nomenclature_id=line.nomenclature_id, storage_location_id=line.storage_location_id,
                    quantity=1 if individual else line.quantity, length_mm=line.length_mm,
                ))
        GoodsPiece.objects.bulk_create(goods)

    def record_movements(self):
        metal, goods = [], []
        for row in self.differences:
            base = dict(
                nomenclature=row.item.nomenclature, warehouse_id=self.session.warehouse_id,
                inventory_session=self.session, user_ref_id=self.session.opened_by_id,
            )
            if row.category == 'metal':
                movement_type = MetalMovement.Type.INVENTORY_SURPLUS if row.delta > 0 else MetalMovement.Type.INVENTORY_SHORTAGE
                batch_id = uuid.uuid4()
                metal.extend(
                    MetalMovement(
                        **base, type=movement_type, batch_id=batch_id, length_mm=piece.length_mm or 1,
                        width_mm=piece.width_mm, height_mm=piece.height_mm, weight_kg=piece.weight_kg,
                    )
                    for piece in row.pieces
                )
            else:
                movement_type = GoodsMovement.Type.INVENTORY_SURPLUS if row.delta > 0 else GoodsMovement.Type.INVENTORY_SHORTAGE
                is_length = row.item.length_mm is not None
                goods.append(GoodsMovement(
                    **base, type=movement_type, length_mm=abs(row.delta) if is_length else None,
                    quantity=None if is_length else abs(row.delta),
                ))
        for movement in goods:
            movement.full_clean(validate_constraints=False)
        MetalMovement.objects.bulk_create(metal)
        GoodsMovement.objects.bulk_create(goods)


@transaction.atomic
def close_inventory(session, revision, confirm_empty=False, *, user):
    session = open_session(session, revision)
    WarehousePermissions(user).require(Operation.INVENTORY, session.warehouse_id)
    if session.opened_by_id != user.pk:
        raise PermissionDenied
    reconciliation = Reconciliation(session)
    if not (reconciliation.metal_counts or reconciliation.goods_counts or confirm_empty):
        raise ValidationError('Подтвердите, что выбранный склад пуст.')
    reconciliation.record_movements()
    reconciliation.replace_stock()
    session.status = InventorySession.Status.CLOSED
    session.closed_at = timezone.now()
    session.save(update_fields=['status', 'closed_at'])
