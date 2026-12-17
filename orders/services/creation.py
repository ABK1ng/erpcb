from copy import deepcopy

from django.db import IntegrityError, transaction

from equipment.models import Equipment, EquipmentVersion
from equipment.services.validation import _locked_reference
from orders.models import ProductionOrder
from warehouse.models import Order

from .access import OrderAccess
from .chats import ensure_order_chat
from .common import concurrency_errors, event, values
from .exceptions import OrderConflict, OrderServiceError
from .generation import _generate
from .snapshot import build_snapshot


@concurrency_errors
@transaction.atomic
def create_order(*, actor, number, equipment_id, purpose,
                 version_id=None, customer='', planned_shipping=None, notes=''):
    OrderAccess.for_user(actor).require('create')
    if not isinstance(number, str) or not number.strip():
        raise OrderServiceError({'number': 'Введите номер заказа.'})
    number = number.strip()
    # Общая с equipment блокировка исключает архивирование версии во время снимка.
    equipment = _locked_reference(Equipment.objects.filter(pk=equipment_id), 'name')
    if equipment is None:
        raise OrderServiceError('Оборудование не найдено.')
    versions = equipment.versions.select_for_update().filter(status=EquipmentVersion.Status.APPROVED)
    version = (versions.filter(pk=version_id) if version_id is not None else versions).first()
    if version is None:
        raise OrderServiceError('Выберите утверждённую версию указанного оборудования.')
    name = version.equipment_name_snapshot or equipment.name
    warehouse_order = Order(number=number, name=name)
    warehouse_order.full_clean(validate_unique=False)
    try:
        with transaction.atomic():
            warehouse_order.save(force_insert=True)
    except IntegrityError as exc:
        if Order.objects.filter(number=number).exists():
            raise OrderConflict({'number': 'Заказ с таким номером уже существует.'}) from exc
        raise
    order = ProductionOrder(
        warehouse_order=warehouse_order, version=version, equipment_name=name, version_number=version.number,
        purpose=purpose, customer=customer, planned_shipping=planned_shipping, notes=notes, created_by=actor,
        technical_data=deepcopy({
            'description': version.description, 'notes': version.notes,
            'category_name': version.category_name_snapshot, 'revision': version.revision,
            'approved_at': version.approved_at.isoformat() if version.approved_at else None,
            'approved_by_id': version.approved_by_id,
        }),
    )
    order.full_clean()
    order.save(force_insert=True)
    build_snapshot(order, version)
    _generate(order)
    order.chat = ensure_order_chat(order.pk)
    event(order, actor, 'created', {}, {
        **values(order, ('purpose', 'customer', 'planned_shipping', 'notes', 'status', 'revision',
                         'version_id', 'version_number', 'equipment_name', 'created_at')),
        'number': number, 'warehouse_order_id': warehouse_order.pk,
    })
    return order
