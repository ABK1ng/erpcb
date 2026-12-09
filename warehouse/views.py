import re
from collections import OrderedDict
from decimal import Decimal

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db.models import Case, Count, Exists, F, Max, OuterRef, Q, Sum, Value, When
from django.views.generic import TemplateView
from django.shortcuts import render
from django.urls import reverse
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.views.decorators.http import require_GET

from .models import (
    GoodsKind, GoodsMovement, GoodsNomenclature, GoodsPiece, MaterialMark, MaterialType,
    MetalKind, MetalMovement, MetalNomenclature, MetalPiece, Order, Warehouse, WarehouseOperation as Operation,
)
from .permissions import warehouse_permissions

class StubView(TemplateView):
    """Заглушка для разделов, которые ещё не сделаны."""
    template_name = 'warehouse/stub.html'
    page_title = 'Раздел'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['page_title'] = self.page_title
        return ctx

class WarehouseIndexView(LoginRequiredMixin, TemplateView):
    """Главная склада: быстрые действия + последние приёмки/списания."""
    template_name = 'warehouse/index.html'
    page_title = 'Главная склада'

    # движения, которые считаем «приёмка / списание» на главной
    METAL_TYPES = (
        MetalMovement.Type.RECEIPT,
        MetalMovement.Type.WRITE_OFF,
        MetalMovement.Type.WASTE,
    )
    GOODS_TYPES = (
        GoodsMovement.Type.RECEIPT,
        GoodsMovement.Type.WRITE_OFF,
        GoodsMovement.Type.WASTE,
    )
    MOVEMENTS_LIMIT = 10

    def get_context_data(self, **kwargs):
        access = warehouse_permissions(self.request)
        access.require_any(*Operation)
        ctx = super().get_context_data(**kwargs)
        ctx['page_title'] = self.page_title
        ctx['metal_movement_groups'] = get_grouped_metal_movements(
            self.METAL_TYPES, self.MOVEMENTS_LIMIT, access.warehouses(Operation.JOURNAL_METAL),
        )
        ctx['goods_movements'] = get_goods_movements(access.warehouses(Operation.JOURNAL_GOODS))
        return ctx


def get_goods_movements(warehouses):
    return (
        GoodsMovement.objects
        .filter(type__in=WarehouseIndexView.GOODS_TYPES, is_reverted=False, warehouse__in=warehouses)
        .select_related('nomenclature__kind', 'nomenclature__spec__kind', 'nomenclature__spec__mark', 'warehouse', 'order', 'user_ref')
        .order_by('-created_at', '-pk')[:WarehouseIndexView.MOVEMENTS_LIMIT]
    )


@login_required
def goods_movements_card_partial(request):
    access = warehouse_permissions(request)
    access.require(Operation.JOURNAL_GOODS)
    if request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    html = render_to_string(
        'warehouse/includes/_goods_movements_card.html',
        {'goods_movements': get_goods_movements(access.warehouses(Operation.JOURNAL_GOODS))}, request=request,
    )
    return JsonResponse({'html': html})


def _group_metal_movements(queryset):
    """Сворачивает движения одной приёмки в одну строку с итоговым количеством.

    Ключ группировки включает тип, номенклатуру, склад, заказ, автора и партию или ID движения. Движения,
    созданные одной отправкой формы приёмки, имеют одинаковый batch_id и
    попадают в одну строку. Повторное открытие формы с такими же данными
    создаёт новую партию — новую строку.
    """
    groups = OrderedDict()
    for m in queryset:
        key = (m.type, m.nomenclature_id, m.warehouse_id, m.order_id, m.user_ref_id, m.batch_id or m.pk)
        g = groups.get(key)
        if g is None:
            g = {
                'type': m.type,
                'nomenclature': m.nomenclature,
                'warehouse': m.warehouse,
                'order': m.order,
                'user_ref': m.user_ref,
                'created_at': m.created_at,
                'total_weight_kg': Decimal('0'),
                'total_length_mm': 0,
                'count': 0,
            }
            groups[key] = g
        g['count'] += 1
        if m.weight_kg:
            g['total_weight_kg'] += m.weight_kg
        if m.length_mm:
            g['total_length_mm'] += m.length_mm
        if m.created_at > g['created_at']:
            g['created_at'] = m.created_at
    return list(groups.values())


def get_grouped_metal_movements(types, limit, warehouses):
    qs = (
        MetalMovement.objects
        .filter(type__in=types, is_reverted=False, warehouse__in=warehouses)
        .select_related(
            'nomenclature__kind',
            'nomenclature__mark',
            'warehouse',
            'order',
            'user_ref',
        )
        .order_by('-created_at')
    )
    return _group_metal_movements(qs)[:limit]


@login_required
def metal_movements_card_partial(request):
    """Возвращает HTML карточки движений металла для динамического обновления."""
    access = warehouse_permissions(request)
    access.require(Operation.JOURNAL_METAL)
    if request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    metal_movements = get_grouped_metal_movements(
        WarehouseIndexView.METAL_TYPES, WarehouseIndexView.MOVEMENTS_LIMIT, access.warehouses(Operation.JOURNAL_METAL),
    )

    html = render_to_string(
        'warehouse/includes/_metal_movements_card.html',
        {'metal_movement_groups': metal_movements},
        request=request
    )
    return JsonResponse({'html': html})


class StockFilters(forms.Form):
    query = forms.CharField(label='Номенклатура', required=False, max_length=150, widget=forms.TextInput(attrs={
        'type': 'search', 'placeholder': 'Поиск по названию',
    }))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-select' if isinstance(field.widget, forms.Select) else 'form-control'


MOVEMENT_CATEGORIES = [('metal', 'Металл'), ('goods', 'Товар')]
JOURNAL_OPERATIONS = {'metal': Operation.JOURNAL_METAL, 'goods': Operation.JOURNAL_GOODS}
MOVEMENT_IN_TYPES = {'receipt', 'return', 'inventory_surplus'}
MOVEMENT_FIELDS = ('category', 'movement_id', 'journal_date', 'total_length_mm', 'total_amount', 'piece_count', 'type')
MOVEMENT_PAGES = {
    '': ('Движения', 'Все движения', 'movements', 'movements_table'),
    'metal': ('Движения металла', 'Металл', 'metal_movements', 'metal_movements_table'),
    'goods': ('Движения товаров', 'Товары', 'goods_movements', 'goods_movements_table'),
}


class MovementFilters(StockFilters):
    field_order = ('category', 'type', 'warehouse', 'order', 'date_from', 'date_to', 'employee', 'status', 'source', 'query')
    category_scope = ''
    category_fields = ()
    inventory = forms.IntegerField(min_value=1, max_value=2**63 - 1, required=False, widget=forms.HiddenInput)
    category = forms.ChoiceField(
        label='Категория', choices=[('', 'Все категории'), *MOVEMENT_CATEGORIES], required=False,
    )
    type = forms.ChoiceField(
        label='Операция', choices=[('', 'Все операции'), *GoodsMovement.Type.choices], required=False,
    )
    warehouse = forms.ModelChoiceField(
        label='Склад', queryset=Warehouse.objects.all(), empty_label='Все склады', required=False,
    )
    order = forms.ModelChoiceField(
        label='Заказ / Проект', queryset=Order.objects.all(), empty_label='Все заказы', required=False,
    )
    employee = forms.ModelChoiceField(
        queryset=get_user_model().objects.none(), label='Сотрудник', required=False, empty_label='Все сотрудники',
    )
    status = forms.ChoiceField(label='Статус', choices=[('', 'Все статусы'), ('active', 'Действующие'), ('reverted', 'Отменённые')], required=False)
    source = forms.ChoiceField(
        label='Источник', choices=[('', 'Все источники'), ('regular', 'Складская операция'), ('inventory', 'Инвентаризация')], required=False,
    )
    date_from = forms.DateField(
        label='Дата с', required=False, input_formats=['%Y-%m-%d'],
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
    )
    date_to = forms.DateField(
        label='Дата по', required=False, input_formats=['%Y-%m-%d'],
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
    )

    def __init__(self, *args, access, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['order'].label_from_instance = lambda order: f'{order.number} · {order.name}'
        models = {'metal': MetalMovement, 'goods': GoodsMovement}
        visible = {
            category: operation for category, operation in JOURNAL_OPERATIONS.items()
            if access.allows(operation) and (not self.category_scope or self.category_scope == category)
        }
        self.fields['warehouse'].queryset = access.warehouses(*visible.values())
        if not self.category_scope:
            self.fields['category'].choices = [
                ('', 'Все категории'), *((key, label) for key, label in MOVEMENT_CATEGORIES if key in visible),
            ]
        authors = Q()
        employee = self.fields['employee']
        for category, operation in visible.items():
            authors |= Q(Exists(models[category].objects.filter(
                user_ref_id=OuterRef('pk'), warehouse__in=access.warehouses(operation),
            )))
        if visible:
            employee.queryset = get_user_model().objects.filter(authors)
        employee.label_from_instance = lambda user: (
            f'{user} ({user.username})' if user.get_full_name() else user.username
        )

    def clean(self):
        data = super().clean()
        if data.get('date_from') and data.get('date_to') and data['date_from'] > data['date_to']:
            self.add_error('date_to', 'Укажите дату окончания не раньше даты начала.')
        return data


class MetalMovementFilters(MovementFilters):
    category = None
    category_scope = 'metal'
    category_fields = ('kind', 'material_type', 'mark', 'length_from', 'length_to', 'width_mm', 'height_mm')
    kind = forms.ModelChoiceField(label='Вид металла', queryset=MetalKind.objects.all(), empty_label='Все виды', required=False)
    material_type = forms.ModelChoiceField(label='Тип материала', queryset=MaterialType.objects.all(), empty_label='Все типы', required=False)
    mark = forms.ModelChoiceField(label='Марка', queryset=MaterialMark.objects.all(), empty_label='Все марки', required=False)
    length_from = forms.IntegerField(label='Длина куска от, мм', min_value=1, max_value=2**31 - 1, required=False)
    length_to = forms.IntegerField(label='Длина куска до, мм', min_value=1, max_value=2**31 - 1, required=False)
    width_mm = forms.IntegerField(label='Ширина листа, мм', min_value=1, max_value=2**31 - 1, required=False)
    height_mm = forms.IntegerField(label='Высота листа, мм', min_value=1, max_value=2**31 - 1, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['type'].choices = [('', 'Все операции'), *MetalMovement.Type.choices]

    def clean(self):
        data = super().clean()
        if data.get('length_from') and data.get('length_to') and data['length_from'] > data['length_to']:
            self.add_error('length_to', 'Максимальная длина должна быть не меньше минимальной.')
        return data


class GoodsMovementFilters(MovementFilters):
    category = None
    category_scope = 'goods'
    category_fields = ('kind', 'unit', 'amount_from', 'amount_to', 'issued_to')
    kind = forms.ModelChoiceField(label='Вид товара', queryset=GoodsKind.objects.all(), empty_label='Все виды', required=False)
    unit = forms.ChoiceField(
        label='Единица учёта', choices=[('', 'Все единицы'), ('pcs', 'шт.'), ('m', 'мм'), ('kg', 'кг')], required=False,
    )
    amount_from = forms.DecimalField(label='Количество от', min_value=0, max_digits=13, decimal_places=3, required=False)
    amount_to = forms.DecimalField(label='Количество до', min_value=0, max_digits=13, decimal_places=3, required=False)
    issued_to = forms.ChoiceField(label='Получатель', required=False)

    def __init__(self, *args, access, **kwargs):
        super().__init__(*args, access=access, **kwargs)
        recipients = GoodsMovement.objects.filter(
            warehouse__in=access.warehouses(Operation.JOURNAL_GOODS),
        ).order_by('issued_to').exclude(issued_to='').values_list('issued_to', flat=True).distinct()
        self.fields['issued_to'].choices = [('', 'Все получатели'), *((name, name) for name in recipients)]

    def clean(self):
        data = super().clean()
        lower, upper = data.get('amount_from'), data.get('amount_to')
        unit = data.get('unit')
        if lower is not None or upper is not None:
            if not unit:
                self.add_error('unit', 'Выберите единицу учёта для фильтра по количеству.')
            elif unit != GoodsKind.Unit.KG:
                for field, value in (('amount_from', lower), ('amount_to', upper)):
                    if value is not None and value != value.to_integral_value():
                        self.add_error(field, 'Укажите целое число.')
        if lower is not None and upper is not None and lower > upper and 'amount_to' not in self.errors:
            self.add_error('amount_to', 'Максимальное количество должно быть не меньше минимального.')
        return data


def filter_movements(queryset, filters, nomenclatures, extra_lookups, search_text=None):
    for field, lookup in (
        ('type', 'type'), ('warehouse', 'warehouse'), ('order', 'order'), ('inventory', 'inventory_session_id'),
        ('date_from', 'created_at__date__gte'), ('date_to', 'created_at__date__lte'),
        ('employee', 'user_ref'), *extra_lookups,
    ):
        if selected := filters.get(field):
            queryset = queryset.filter(**{lookup: selected})

    if status := filters.get('status'):
        queryset = queryset.filter(is_reverted=status == 'reverted')
    if source := filters.get('source'):
        queryset = queryset.filter(inventory_session__isnull=source == 'regular')

    if terms := filters['query'].casefold().split():
        related = nomenclatures.filter(pk__in=queryset.values('nomenclature_id'))
        search_text = search_text or (lambda item: item.name_display)
        matching_ids = []
        for item in related:
            name = search_text(item).casefold()
            if all(term in name for term in terms):
                matching_ids.append(item.pk)
        queryset = queryset.filter(nomenclature_id__in=matching_ids)
    return queryset


def metal_movement_summaries(filters, warehouses):
    nomenclatures = MetalNomenclature.objects.select_related('kind', 'mark')
    scoped = MetalMovement.objects.filter(warehouse__in=warehouses).order_by()
    metal = filter_movements(scoped, filters, nomenclatures, (
        ('kind', 'nomenclature__kind'), ('material_type', 'nomenclature__type'), ('mark', 'nomenclature__mark'),
    ), search_text=lambda item: f'{item.name_display} {item.size_display}')

    # Old metal receipts without a batch ID stay separate. A reversal can affect only part of a batch.
    metal = (
        metal.annotate(single_id=Case(When(batch_id__isnull=True, then=F('pk'))))
        .values('batch_id', 'single_id', 'type', 'nomenclature_id', 'warehouse_id', 'order_id', 'user_ref_id', 'is_reverted')
        .annotate(
            category=Value('metal'), movement_id=Max('pk'), journal_date=Max('created_at'),
            total_length_mm=Sum('length_mm'), total_amount=Sum('weight_kg'), piece_count=Count('pk'),
        )
    )
    dimensions = {lookup: filters[field] for field, lookup in (
        ('length_from', 'length_mm__gte'), ('length_to', 'length_mm__lte'),
        ('width_mm', 'width_mm'), ('height_mm', 'height_mm'),
    ) if filters.get(field) is not None}
    if filters.get('length_from') is not None or filters.get('length_to') is not None:
        dimensions['width_mm__isnull'] = True
    if dimensions:
        # Match pieces inside a batch while keeping the original totals in the journal.
        metal = metal.annotate(matches=Count('pk', filter=Q(**dimensions))).filter(matches__gt=0)
    return metal.values(*MOVEMENT_FIELDS)


def goods_movement_summaries(filters, warehouses):
    nomenclatures = GoodsNomenclature.objects.select_related('kind', 'spec__kind', 'spec__mark')
    scoped = GoodsMovement.objects.filter(warehouse__in=warehouses).order_by()
    goods = filter_movements(scoped, filters, nomenclatures, (
        ('kind', 'nomenclature__kind'), ('unit', 'nomenclature__kind__unit'), ('issued_to', 'issued_to'),
    ))
    amount_field = 'length_mm' if filters.get('unit') == GoodsKind.Unit.M else 'quantity'
    for field, operator in (('amount_from', 'gte'), ('amount_to', 'lte')):
        if filters.get(field) is not None:
            goods = goods.filter(**{f'{amount_field}__{operator}': filters[field]})
    return goods.annotate(
        category=Value('goods'), movement_id=F('pk'), journal_date=F('created_at'),
        total_length_mm=F('length_mm'), total_amount=F('quantity'), piece_count=Value(1),
    ).values(*MOVEMENT_FIELDS)


def get_movement_page(filters, page_number, access):
    category = filters['category']
    if category == 'metal':
        queryset = metal_movement_summaries(filters, access.warehouses(Operation.JOURNAL_METAL))
    elif category == 'goods':
        queryset = goods_movement_summaries(filters, access.warehouses(Operation.JOURNAL_GOODS))
    else:
        metal = metal_movement_summaries(filters, access.warehouses(Operation.JOURNAL_METAL))
        goods = goods_movement_summaries(filters, access.warehouses(Operation.JOURNAL_GOODS))
        queryset = metal.union(goods, all=True)
    page = Paginator(queryset.order_by('-journal_date', 'category', '-movement_id'), 50).get_page(page_number)

    summaries = list(page)
    metal_records = MetalMovement.objects.select_related(
        'nomenclature__kind', 'nomenclature__type', 'nomenclature__mark', 'warehouse', 'order', 'user_ref',
    ).in_bulk([row['movement_id'] for row in summaries if row['category'] == 'metal'])
    goods_records = GoodsMovement.objects.select_related(
        'nomenclature__kind', 'nomenclature__spec__kind', 'nomenclature__spec__mark', 'warehouse', 'order', 'user_ref',
    ).in_bulk([row['movement_id'] for row in summaries if row['category'] == 'goods'])

    for row in summaries:
        is_metal = row['category'] == 'metal'
        records = metal_records if is_metal else goods_records
        movement = records[row['movement_id']]
        if is_metal:
            if row['total_amount'] is not None:
                amount, unit = row['total_amount'], 'кг'
            elif movement.nomenclature.kind.name == 'Лист':
                amount, unit = row['piece_count'], 'шт'
            else:
                amount, unit = row['total_length_mm'], 'мм'
        elif row['total_length_mm'] is not None:
            amount, unit = row['total_length_mm'], 'мм'
        else:
            amount, unit = row['total_amount'], movement.nomenclature.kind.get_unit_display()
        row.update(
            movement=movement, category_label='Металл' if is_metal else 'Товар',
            amount=amount, unit=unit, is_incoming=row['type'] in MOVEMENT_IN_TYPES,
            show_piece_count=is_metal and (unit == 'мм' or (unit == 'кг' and movement.inventory_session_id)),
        )
    page.object_list = summaries
    return page


@require_GET
@login_required
def movements(request, partial=False, category=''):
    access = warehouse_permissions(request)
    requested = category or request.GET.get('category')
    operations = (JOURNAL_OPERATIONS[requested],) if requested in JOURNAL_OPERATIONS else tuple(JOURNAL_OPERATIONS.values())
    access.require_any(*operations)
    access.require_selected_warehouse(request.GET.get('warehouse'), *operations)
    form_class = {'metal': MetalMovementFilters, 'goods': GoodsMovementFilters}.get(category, MovementFilters)
    filters = form_class(request.GET, access=access)
    page = None
    if filters.is_valid():
        cleaned = filters.cleaned_data
        page = get_movement_page({**cleaned, 'category': category or cleaned.get('category')}, request.GET.get('page'), access)

    title, _, route, table_route = MOVEMENT_PAGES[category]
    tabs = [
        (label, f'warehouse:{tab_route}', scope == category) for scope, (_, label, tab_route, _) in MOVEMENT_PAGES.items()
        if not scope or access.allows(JOURNAL_OPERATIONS[scope])
    ]
    template = 'warehouse/includes/_movement_results.html' if partial else 'warehouse/movements.html'
    return render(request, template, {
        'page_title': title,
        'movement_category': category,
        'movement_route': f'warehouse:{route}',
        'movement_table_route': f'warehouse:{table_route}',
        'movement_tabs': tabs,
        'filters': filters,
        'page': page,
    })


class MetalStockFilters(StockFilters):
    field_order = ('kind', 'material_type', 'mark', 'warehouse', 'query')
    kind = forms.ModelChoiceField(label='Вид металла', queryset=MetalKind.objects.all(), required=False, empty_label='Все виды')
    material_type = forms.ModelChoiceField(label='Тип материала', queryset=MaterialType.objects.all(), required=False, empty_label='Все типы')
    mark = forms.ModelChoiceField(label='Марка', queryset=MaterialMark.objects.all(), required=False, empty_label='Все марки')
    warehouse = forms.ModelChoiceField(
        label='Склад', queryset=Warehouse.objects.filter(
            Q(is_active=True, kind__in=(Warehouse.Kind.METAL, Warehouse.Kind.MIXED)) | Q(metal_pieces__isnull=False),
        ).distinct(),
        required=False, empty_label='Все склады',
    )


class GoodsStockFilters(StockFilters):
    field_order = ('kind', 'unit', 'warehouse', 'query')
    kind = forms.ModelChoiceField(label='Вид товара', queryset=GoodsKind.objects.all(), required=False, empty_label='Все виды')
    unit = forms.ChoiceField(label='Единица учёта', choices=[('', 'Все единицы'), *GoodsKind.Unit.choices], required=False)
    warehouse = forms.ModelChoiceField(
        label='Склад', queryset=Warehouse.objects.filter(
            Q(is_active=True, kind__in=(Warehouse.Kind.GOODS, Warehouse.Kind.MIXED)) | Q(goods_pieces__isnull=False),
        ).distinct(),
        required=False, empty_label='Все склады',
    )


FULL_METAL_LENGTH_MM = 6000


def normalize_metal_search(value):
    value = value.casefold().replace('×', 'x').replace('х', 'x')
    return re.sub(r'(?<=\d)\s*x\s*(?=\d)', 'x', value)


def get_metal_stock(filters, warehouses):
    pieces = MetalPiece.objects.filter(
        Q(length_mm__gt=0) | Q(length_mm__isnull=True, width_mm__gt=0, height_mm__gt=0), warehouse__in=warehouses,
    )
    for field, lookup in (
        ('kind', 'nomenclature__kind'), ('material_type', 'nomenclature__type'),
        ('mark', 'nomenclature__mark'), ('warehouse', 'warehouse'),
    ):
        if selected := filters[field]:
            pieces = pieces.filter(**{lookup: selected})

    terms = normalize_metal_search(filters['query']).split()
    nomenclatures = MetalNomenclature.objects.filter(
        pk__in=pieces.order_by().values('nomenclature_id'),
    ).select_related('kind', 'type', 'mark').order_by('kind__name', 'type__name', 'mark__name', 'pk')
    # Единица приёмки не меняет геометрию и марку физического остатка.
    groups = {}
    references = {}
    for nomenclature in nomenclatures:
        name = nomenclature.name_display
        if not all(term in normalize_metal_search(name) for term in terms):
            continue
        key = (
            nomenclature.kind_id, nomenclature.type_id, nomenclature.mark_id,
            nomenclature.width_mm, nomenclature.height_mm, nomenclature.thickness_mm, nomenclature.diameter_mm,
        )
        _, by_length = groups.setdefault(key, (nomenclature, {}))
        references[nomenclature.pk] = by_length

    per_warehouse = (
        pieces.filter(nomenclature_id__in=references)
        .values('nomenclature_id', 'length_mm', 'warehouse_id', 'warehouse__name')
        .annotate(count=Count('pk'))
        .order_by('warehouse__name', 'warehouse_id')
    )
    for stock in per_warehouse:
        by_length = references[stock['nomenclature_id']]
        row = by_length.setdefault(stock['length_mm'], {'count': 0, 'warehouses': {}})
        row['count'] += stock['count']
        row['warehouses'][stock['warehouse_id']] = stock['warehouse__name']

    rows = []
    for nomenclature, by_length in groups.values():
        lengths = sorted(by_length, key=lambda length: (length != FULL_METAL_LENGTH_MM, -(length or 0)))
        for length in lengths:
            row = by_length[length]
            rows.append({
                'count': row['count'], 'warehouses': list(row['warehouses'].values()),
                'nomenclature': nomenclature, 'name': nomenclature.name_display, 'length_mm': length,
                'is_full_length': length == FULL_METAL_LENGTH_MM,
                'is_offcut': length is not None and length < FULL_METAL_LENGTH_MM,
                'total_length_mm': length * row['count'] if length is not None else None,
            })
    return rows


def get_goods_stock(filters, warehouses):
    pieces = GoodsPiece.objects.filter(issued_to__isnull=True, issued_at__isnull=True, warehouse__in=warehouses).filter(
        Q(length_mm__gt=0, nomenclature__kind__unit=GoodsKind.Unit.M)
        | Q(quantity__gt=0, nomenclature__kind__unit__in=(GoodsKind.Unit.PCS, GoodsKind.Unit.KG)),
    )
    for field, lookup in (('kind', 'nomenclature__kind'), ('unit', 'nomenclature__kind__unit'), ('warehouse', 'warehouse')):
        if selected := filters[field]:
            pieces = pieces.filter(**{lookup: selected})

    totals = {}
    per_warehouse = (
        pieces.values('nomenclature_id', 'warehouse_id', 'warehouse__name')
        .annotate(quantity_sum=Sum('quantity'), length_sum=Sum('length_mm'))
        .order_by('warehouse__name', 'warehouse_id')
    )
    for stock in per_warehouse:
        row = totals.setdefault(stock['nomenclature_id'], {'quantity': Decimal(0), 'warehouses': []})
        row['quantity'] += Decimal(stock['length_sum']) / 1000 if stock['length_sum'] is not None else stock['quantity_sum']
        row['warehouses'].append(stock['warehouse__name'])

    terms = filters['query'].casefold().split()
    nomenclatures = (
        GoodsNomenclature.objects.filter(pk__in=pieces.order_by().values('nomenclature_id'))
        .select_related('kind', 'spec__kind', 'spec__mark').order_by('kind__name', 'name', 'spec__name', 'pk')
    )
    rows = []
    for nomenclature in nomenclatures:
        name = nomenclature.name_display
        if nomenclature.pk in totals and all(term in name.casefold() for term in terms):
            rows.append({**totals[nomenclature.pk], 'nomenclature': nomenclature, 'name': name})
    return rows


STOCK_COLUMNS = {
    'metal': (
        ('kind', 'Вид металла'),
        ('type', 'Тип материала'),
        ('mark', 'Марка'),
        ('size', 'Номенклатура'),
        ('length', 'Длина куска, мм'),
        ('total', 'Общая длина, мм'),
        ('count', 'Количество, шт.'),
        ('warehouse', 'Склад'),
    ),
    'goods': (
        ('kind', 'Вид товара'),
        ('name', 'Номенклатура'),
        ('unit', 'Единица учёта'),
        ('quantity', 'Количество'),
        ('warehouse', 'Склад'),
    ),
}


def stock_sort_value(row, key):
    item = row['nomenclature']
    if key == 'size':
        return tuple(Decimal(value.replace(',', '.')) for value in item.size_display.split('x') if value)
    if key == 'length':
        return row['length_mm']
    if key == 'total':
        return row['total_length_mm']
    if key in ('count', 'quantity'):
        return row[key]
    if key == 'warehouse':
        return tuple(name.casefold() for name in row['warehouses'])
    if key == 'name':
        return row['name'].casefold()
    if key == 'unit':
        return item.kind.get_unit_display().casefold()
    return getattr(item, key).name.casefold()


def render_stock(request, filters_class, get_rows, category, page_title, partial, operation):
    access = warehouse_permissions(request)
    access.require(operation)
    access.require_selected_warehouse(request.GET.get('warehouse'), operation)
    warehouses = access.warehouses(operation)
    filters = filters_class(request.GET)
    warehouse_field = filters.fields['warehouse']
    warehouse_field.queryset = warehouse_field.queryset.filter(pk__in=warehouses)
    table_template = f'warehouse/includes/_{category}_stock_table.html'
    rows = get_rows(filters.cleaned_data, warehouses) if filters.is_valid() else []
    columns = STOCK_COLUMNS[category]
    sort = request.GET.get('sort')
    direction = 'asc' if request.GET.get('direction') == 'asc' else 'desc'
    if sort in dict(columns):
        keyed = [(stock_sort_value(row, sort), row) for row in rows]
        present = sorted((pair for pair in keyed if pair[0] is not None), key=lambda pair: pair[0], reverse=direction == 'desc')
        rows = [row for _, row in present] + [row for value, row in keyed if value is None]
    else:
        sort = ''

    stock_route = f'warehouse:{category}_stock'
    stock_url = reverse(stock_route)
    headers = []
    for key, label in columns:
        params = request.GET.copy()
        params['sort'] = key
        links = {}
        for order in ('asc', 'desc'):
            params['direction'] = order
            links[order] = f'{stock_url}?{params.urlencode()}'
        headers.append({
            'label': label, 'links': links,
            'numeric': key in ('length', 'total', 'count', 'quantity'),
            'order': {'asc': 'ascending', 'desc': 'descending'}[direction] if sort == key else 'none',
        })
    context = {
        'page_title': page_title,
        'filters': filters,
        'rows': rows,
        'stock_headers': headers,
        'stock_sort': sort,
        'stock_direction': direction if sort else '',
        'stock_route': stock_route,
        'stock_table_route': f'warehouse:{category}_stock_table',
        'stock_refresh_event': f'warehouse:{category}-movements-changed',
        'stock_table_template': table_template,
    }
    template = table_template if partial else f'warehouse/{category}_stock.html'
    return render(request, template, context)


@require_GET
@login_required
def metal_stock(request, partial=False):
    return render_stock(request, MetalStockFilters, get_metal_stock, 'metal', 'Остатки металла', partial, Operation.VIEW_METAL)


@require_GET
@login_required
def goods_stock(request, partial=False):
    return render_stock(request, GoodsStockFilters, get_goods_stock, 'goods', 'Остатки товара', partial, Operation.VIEW_GOODS)
