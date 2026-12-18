"""JSON-API для формы приёмки металла и связанных справочников.

Все ответы отдаются в формате, который потребляет receipt.js:
списки dict c 'id' / 'name', деревья локаций.
"""
import json
import uuid
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST

from .models import (
    Warehouse, StorageLocation, MetalKind, MaterialType, MaterialMark,
    MetalMovement, MetalNomenclature, Order, WarehouseOperation as Operation,
)
from .permissions import warehouse_permissions
from .services.order_access import require_order_operation, warehouse_orders
from .services.receipt import receive_pieces_batch


def _locations_tree(warehouse_id):
    """Стеллажи → секции → полки склада (только активные)."""
    racks = (
        StorageLocation.objects
        .filter(
            warehouse_id=warehouse_id,
            location_type=StorageLocation.Type.RACK,
            is_active=True,
        )
        .prefetch_related('children__children')
        .order_by('code')
    )
    tree = []
    for rack in racks:
        rack_node = {'id': rack.id, 'code': rack.code, 'name': rack.name or f'Стеллаж {rack.code}', 'sections': []}
        for section in rack.children.filter(location_type=StorageLocation.Type.SECTION, is_active=True).order_by('code'):
            section_node = {
                'id': section.id, 'code': section.code,
                'name': section.name or f'Секция {section.code}', 'shelves': [],
            }
            for shelf in section.children.filter(location_type=StorageLocation.Type.SHELF, is_active=True).order_by('code'):
                section_node['shelves'].append({
                    'id': shelf.id, 'code': shelf.code,
                    'name': shelf.name or f'Полка {shelf.code}',
                })
            rack_node['sections'].append(section_node)
        tree.append(rack_node)
    return tree


@require_GET
def api_material_types(request):
    warehouse_permissions(request).require_any(Operation.RECEIVE_METAL, Operation.WRITE_OFF_METAL)
    qs = MaterialType.objects.order_by('name')
    return JsonResponse({'items': [{'id': t.id, 'name': t.name} for t in qs]})


@require_GET
def api_marks(request):
    """Марки, для которых существует номенклатура металла.

    Опциональные фильтры: type (ID типа), kind (название вида).
    """
    warehouse_permissions(request).require_any(Operation.RECEIVE_METAL, Operation.WRITE_OFF_METAL)
    nom_qs = MetalNomenclature.objects.all()
    type_id = request.GET.get('type')
    if type_id:
        nom_qs = nom_qs.filter(type_id=type_id)
    if kind_name := request.GET.get('kind'):
        nom_qs = nom_qs.filter(kind__name=kind_name)

    marks = (
        MaterialMark.objects
        .filter(metal_nomenclatures__in=nom_qs)
        .distinct()
        .order_by('name')
    )
    return JsonResponse({
        'items': [
            {'id': m.id, 'name': m.name, 'material_type': m.material_type_id}
            for m in marks
        ]
    })


@require_GET
def api_nomenclatures(request):
    """Номенклатуры металла с фильтрами по виду, марке и типу материала."""
    warehouse_permissions(request).require_any(Operation.RECEIVE_METAL, Operation.WRITE_OFF_METAL)
    kind_name = request.GET.get('kind', '')
    mark_id = request.GET.get('mark')

    qs = (
        MetalNomenclature.objects
        .filter(kind__name=kind_name)
        .select_related('kind', 'mark', 'type')
    )
    if mark_id:
        qs = qs.filter(mark_id=mark_id)
    if type_id := request.GET.get('type'):
        qs = qs.filter(type_id=type_id)

    items = []
    for n in qs.order_by('diameter_mm', 'width_mm', 'thickness_mm', 'id'):
        items.append({
            'id': n.id,
            'name': n.name_display,
            'kind': n.kind.name,
            'arrival_unit': n.arrival_unit,
            'weight_per_m_kg': str(n.weight_per_m_kg) if n.weight_per_m_kg else None,
            'geometry': {
                'thickness_mm': float(n.thickness_mm) if n.thickness_mm is not None else None,
                'width_mm': float(n.width_mm) if n.width_mm is not None else None,
                'height_mm': float(n.height_mm) if n.height_mm is not None else None,
                'diameter_mm': float(n.diameter_mm) if n.diameter_mm is not None else None,
            },
        })
    return JsonResponse({'items': items})


@require_GET
def api_warehouses(request):
    access = warehouse_permissions(request)
    access.require(Operation.RECEIVE_METAL)
    qs = (
        access.warehouses(Operation.RECEIVE_METAL)
        .filter(is_active=True)
        .exclude(kind=Warehouse.Kind.GOODS)  # металлические + смешанные
        .order_by('name')
    )
    return JsonResponse({
        'items': [
            {
                'id': w.id,
                'name': w.name,
                'code': w.code,
                'has_locations': w.has_locations,
            }
            for w in qs
        ]
    })


@require_GET
def api_locations(request):
    """Дерево локаций склада: ?warehouse=<id>."""
    access = warehouse_permissions(request)
    operations = (Operation.RECEIVE_METAL, Operation.RECEIVE_GOODS)
    access.require_any(*operations)
    try:
        warehouse_id = forms.IntegerField(min_value=1, max_value=2**63 - 1, required=False).clean(
            request.GET.get('warehouse')
        )
    except ValidationError:
        return JsonResponse({'error': 'Некорректный склад.'}, status=400)
    if not warehouse_id:
        return JsonResponse({'tree': []})
    if not any(access.allows(operation, warehouse_id) for operation in operations):
        raise PermissionDenied
    return JsonResponse({'tree': _locations_tree(warehouse_id)})


@require_GET
def api_orders(request):
    operations = (
        Operation.RECEIVE_METAL, Operation.WRITE_OFF_METAL, Operation.RECEIVE_GOODS, Operation.WRITE_OFF_GOODS,
    )
    selected = request.GET.get('operation')
    if selected:
        if selected not in operations:
            return JsonResponse({'error': 'Неизвестная операция.'}, status=400)
        operations = (selected,)
    access = warehouse_permissions(request)
    access.require_any(*operations)
    qs = warehouse_orders(access, *operations).order_by('-is_system', 'name', 'number')
    return JsonResponse({'items': [
        {'id': order.pk, 'name': f'{order.number} · {order.name}'} for order in qs
    ]})


@require_GET
def api_kinds(request):
    """Виды металла с геометрией (для поля «параметры куска»)."""
    warehouse_permissions(request).require(Operation.RECEIVE_METAL)
    qs = MetalKind.objects.order_by('name')
    return JsonResponse({
        'items': [
            {
                'id': k.id,
                'name': k.name,
                'geometry_fields': k.geometry_fields or [],
                'min_keep_length_mm': k.min_keep_length_mm,
                'min_keep_side_mm': k.min_keep_side_mm,
            }
            for k in qs
        ]
    })


# ============================================================
# POST: приём металла (реальная запись в БД)
# ============================================================
def _parse_decimal(value, field, required=False):
    if value in (None, ''):
        if required:
            raise ValidationError(f'Не заполнено поле «{field}»')
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        raise ValidationError(f'Поле «{field}» должно быть числом')


@login_required
@csrf_protect
@require_POST
def receipt_create(request):
    """Создать приёмку металла.

    Ожидает JSON:
      nomenclature_id  — id MetalNomenclature (обязательно)
      warehouse_id     — id Warehouse (обязательно)
      location_id      — id StorageLocation (полка), опционально для адресного склада
      quantity         — кол-во кусков (по умолчанию 1)
      length_mm / width_mm / height_mm — габариты куска
      weight_kg        — вес 1 шт (для кг-номенклатуры)
      order_id         — опционально
      comment          — опционально

    Все куски создаются в одной транзакции сервисом receive_pieces_batch.
    """
    access = warehouse_permissions(request)
    access.require(Operation.RECEIVE_METAL)
    try:
        body = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Некорректный JSON'}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({'ok': False, 'error': 'Некорректный JSON'}, status=400)

    try:
        nomenclature = MetalNomenclature.objects.select_related('kind', 'mark').get(pk=body.get('nomenclature_id'))
    except (MetalNomenclature.DoesNotExist, TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': 'Номенклатура не найдена'}, status=400)

    try:
        warehouse = Warehouse.objects.get(pk=body.get('warehouse_id'), is_active=True)
    except (Warehouse.DoesNotExist, TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': 'Склад не выбран или недоступен'}, status=400)
    access.require(Operation.RECEIVE_METAL, warehouse.pk)

    storage_location = None
    loc_id = body.get('location_id')
    if loc_id not in (None, ''):
        if not warehouse.has_locations:
            return JsonResponse(
                {'ok': False, 'error': f'На складе «{warehouse.name}» адресное хранение не применяется'},
                status=400,
            )
        try:
            storage_location = StorageLocation.objects.get(
                pk=loc_id, warehouse=warehouse,
                location_type=StorageLocation.Type.SHELF, is_active=True,
            )
        except (StorageLocation.DoesNotExist, TypeError, ValueError):
            return JsonResponse({'ok': False, 'error': 'Локация не найдена на этом складе'}, status=400)

    order = None
    if body.get('order_id'):
        try:
            order = Order.objects.get(pk=body['order_id'])
        except (Order.DoesNotExist, TypeError, ValueError):
            return JsonResponse({'ok': False, 'error': 'Заказ не найден'}, status=400)
        require_order_operation(request.user, order, Operation.RECEIVE_METAL, warehouse.pk)

    try:
        quantity = int(body.get('quantity') or 1)
    except (TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': 'Количество должно быть целым числом'}, status=400)
    if quantity < 1 or quantity > 1000:
        return JsonResponse({'ok': False, 'error': 'Количество должно быть от 1 до 1000'}, status=400)

    # --- размеры одного куска ---
    is_sheet = nomenclature.kind.name == 'Лист'
    is_kg = nomenclature.arrival_unit == MetalNomenclature.ArrivalUnit.KG

    try:
        if is_kg:
            weight_kg = _parse_decimal(body.get('weight_kg'), 'weight_kg', required=True)
            if weight_kg <= 0:
                raise ValidationError('Вес должен быть > 0')
            dims = {'weight_kg': weight_kg}
        elif is_sheet:
            width_mm = _parse_decimal(body.get('width_mm'), 'width_mm', required=True)
            height_mm = _parse_decimal(body.get('height_mm'), 'height_mm', required=True)
            dims = {'width_mm': int(width_mm), 'height_mm': int(height_mm)}
        else:
            length_mm = _parse_decimal(body.get('length_mm'), 'length_mm', required=True)
            dims = {'length_mm': int(length_mm)}
            # кг можно принять и поверх м-номенклатуры, если вес указан явно
            raw_w = body.get('weight_kg')
            if raw_w not in (None, ''):
                w = _parse_decimal(raw_w, 'weight_kg')
                if w and w > 0:
                    dims['weight_kg'] = w
    except ValidationError as e:
        return JsonResponse({'ok': False, 'error': '; '.join(e.messages)}, status=400)

    comment = str(body.get('comment') or '').strip()

    try:
        with transaction.atomic():
            batch_id = uuid.uuid4()
            pieces = receive_pieces_batch(
                nomenclature=nomenclature,
                warehouse=warehouse,
                user=request.user,
                items=[dict(dims) for _ in range(quantity)],
                storage_location=storage_location,
                comment=comment,
                batch_id=batch_id,
            )

            if order is not None:
                MetalMovement.objects.filter(batch_id=batch_id).update(order=order)
    except ValidationError as e:
        return JsonResponse({'ok': False, 'error': '; '.join(e.messages)}, status=400)

    first = pieces[0]
    return JsonResponse({
        'ok': True,
        'received': len(pieces),
        'piece': {
            'id': first.pk,
            'nomenclature': nomenclature.name_display,
            'warehouse': warehouse.name,
            'location': storage_location.short_path if storage_location else None,
            'length_mm': first.length_mm,
            'width_mm': first.width_mm,
            'height_mm': first.height_mm,
            'weight_kg': str(first.weight_kg) if first.weight_kg else None,
        },
    })
