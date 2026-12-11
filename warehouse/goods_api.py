import json
from collections import defaultdict
from decimal import Decimal

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST

from .models import GoodsNomenclature, GoodsPiece, Order, StorageLocation, Warehouse, WarehouseOperation as Operation
from .permissions import warehouse_permissions
from .services.goods import receive_goods, write_off_goods


def receiving_warehouses(warehouses):
    return warehouses.filter(is_active=True, kind__in=(Warehouse.Kind.GOODS, Warehouse.Kind.MIXED))


class GoodsMovementForm(forms.Form):
    quantity = forms.DecimalField(required=False, min_value=Decimal('0.001'), max_digits=12, decimal_places=3)
    length_mm = forms.IntegerField(required=False, min_value=1, max_value=2_147_483_647)
    order = forms.ModelChoiceField(queryset=Order.objects.all(), required=False)
    comment = forms.CharField(required=False)


class GoodsReceiptForm(GoodsMovementForm):
    nomenclature = forms.ModelChoiceField(queryset=GoodsNomenclature.objects.select_related('kind'))
    warehouse = forms.ModelChoiceField(queryset=receiving_warehouses(Warehouse.objects.all()))
    storage_location = forms.ModelChoiceField(
        queryset=StorageLocation.objects.filter(is_active=True, location_type=StorageLocation.Type.SHELF),
        required=False,
    )


class GoodsWriteOffForm(GoodsMovementForm):
    piece_id = forms.IntegerField(min_value=1, max_value=2**63 - 1)


@require_GET
def catalog(request):
    access = warehouse_permissions(request)
    access.require_any(Operation.RECEIVE_GOODS, Operation.WRITE_OFF_GOODS)
    kinds = {}
    items = defaultdict(list)
    nomenclatures = GoodsNomenclature.objects.select_related('kind', 'spec__kind', 'spec__mark')
    for n in nomenclatures:
        kinds[n.kind_id] = n.kind
        items[n.kind_id].append({'id': n.pk, 'name': n.name_display})
    return JsonResponse({
        'kinds': [
            {
                'id': kind.pk, 'name': kind.name, 'unit': kind.unit,
                'unit_label': kind.get_unit_display(),
                'items': sorted(items[kind.pk], key=lambda item: item['name'].casefold()),
            }
            for kind in kinds.values()
        ],
        'warehouses': list(
            receiving_warehouses(access.warehouses(Operation.RECEIVE_GOODS)).values('id', 'name', 'has_locations')
        ),
    })


@require_GET
def stock(request):
    access = warehouse_permissions(request)
    access.require(Operation.WRITE_OFF_GOODS)
    field = forms.IntegerField(min_value=1, max_value=2**63 - 1)
    try:
        nomenclature = field.clean(request.GET.get('nomenclature'))
    except ValidationError:
        return JsonResponse({'error': 'Выберите номенклатуру.'}, status=400)
    pieces = (
        GoodsPiece.objects.filter(
            nomenclature_id=nomenclature, issued_to__isnull=True, issued_at__isnull=True, warehouse__is_active=True,
            warehouse__in=access.warehouses(Operation.WRITE_OFF_GOODS),
        )
        .select_related('warehouse', 'storage_location__warehouse', 'storage_location__parent__parent')
        .order_by('warehouse__name', 'pk')
    )
    return JsonResponse({'items': [
        {
            'id': piece.pk, 'quantity': piece.quantity, 'length_mm': piece.length_mm,
            'warehouse': piece.warehouse.name,
            'location': piece.storage_location.full_code if piece.storage_location else None,
        }
        for piece in pieces
        if (piece.quantity if piece.quantity is not None else piece.length_mm) > 0
    ]})


def submit_movement(request, form_class, operation):
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Некорректные данные формы.'}, status=400)

    form = form_class(data)
    if not form.is_valid():
        return JsonResponse({'error': ' '.join(message for messages in form.errors.values() for message in messages)}, status=400)
    try:
        movement = operation(user_ref=request.user, **form.cleaned_data)
    except ValidationError as error:
        return JsonResponse({'error': ' '.join(error.messages)}, status=400)
    except OperationalError as error:
        if connection.vendor != 'sqlite' or 'database is locked' not in str(error).lower():
            raise
        return JsonResponse({'error': 'Остатки обновляются. Повторите операцию.'}, status=409)

    return JsonResponse({'ok': True, 'movement_id': movement.pk}, status=201)


@login_required
@require_POST
def receipt(request):
    warehouse_permissions(request).require(Operation.RECEIVE_GOODS)
    return submit_movement(request, GoodsReceiptForm, receive_goods)


@login_required
@require_POST
def write_off(request):
    warehouse_permissions(request).require(Operation.WRITE_OFF_GOODS)
    return submit_movement(request, GoodsWriteOffForm, write_off_goods)
