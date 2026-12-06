from collections import OrderedDict
from decimal import Decimal

from django import forms
from django.core.paginator import Paginator
from django.db.models import Case, Count, F, Max, Q, Sum, Value, When
from django.views.generic import TemplateView
from django.shortcuts import render
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.views.decorators.http import require_GET

from .models import (
    GoodsKind, GoodsMovement, GoodsNomenclature, GoodsPiece, MaterialMark, MaterialType,
    MetalKind, MetalMovement, MetalNomenclature, MetalPiece, Order, Warehouse,
)

class StubView(TemplateView):
    """Заглушка для разделов, которые ещё не сделаны."""
    template_name = 'warehouse/stub.html'
    page_title = 'Раздел'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['page_title'] = self.page_title
        return ctx

class WarehouseIndexView(TemplateView):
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
        ctx = super().get_context_data(**kwargs)
        ctx['page_title'] = self.page_title
        ctx['metal_movement_groups'] = get_grouped_metal_movements(
            self.METAL_TYPES, self.MOVEMENTS_LIMIT
        )
        ctx['goods_movements'] = get_goods_movements()
        return ctx


def get_goods_movements():
    return (
        GoodsMovement.objects
        .filter(type__in=WarehouseIndexView.GOODS_TYPES, is_reverted=False)
        .select_related('nomenclature__kind', 'nomenclature__spec__kind', 'nomenclature__spec__mark', 'warehouse', 'order')
        .order_by('-created_at', '-pk')[:WarehouseIndexView.MOVEMENTS_LIMIT]
    )


def goods_movements_card_partial(request):
    if request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    html = render_to_string(
        'warehouse/includes/_goods_movements_card.html', {'goods_movements': get_goods_movements()}, request=request,
    )
    return JsonResponse({'html': html})


def _group_metal_movements(queryset):
    """Сворачивает движения одной приёмки в одну строку с итоговым количеством.

    Ключ группировки — (тип, номенклатура, склад, заказ, партия или ID движения). Движения,
    созданные одной отправкой формы приёмки, имеют одинаковый batch_id и
    попадают в одну строку. Повторное открытие формы с такими же данными
    создаёт новую партию — новую строку.
    """
    groups = OrderedDict()
    for m in queryset:
        key = (m.type, m.nomenclature_id, m.warehouse_id, m.order_id, m.batch_id or m.pk)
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


def get_grouped_metal_movements(types, limit):
    qs = (
        MetalMovement.objects
        .filter(type__in=types, is_reverted=False)
        .select_related(
            'nomenclature__kind',
            'nomenclature__mark',
            'warehouse',
            'order',
        )
        .order_by('-created_at')
    )
    return _group_metal_movements(qs)[:limit]


def metal_movements_card_partial(request):
    """Возвращает HTML карточки движений металла для динамического обновления."""
    if request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    metal_movements = get_grouped_metal_movements(
        WarehouseIndexView.METAL_TYPES, WarehouseIndexView.MOVEMENTS_LIMIT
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
    employee = forms.ChoiceField(label='Сотрудник', required=False)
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['order'].label_from_instance = lambda order: f'{order.number} · {order.name}'
        movement_models = {'metal': [MetalMovement], 'goods': [GoodsMovement]}
        employees = {
            name for model in movement_models.get(self.category_scope, [MetalMovement, GoodsMovement])
            for name in model.objects.order_by().exclude(user_ref='').values_list('user_ref', flat=True).distinct()
        }
        self.fields['employee'].choices = [('', 'Все сотрудники'), *((name, name) for name in sorted(employees, key=str.casefold))]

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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        recipients = GoodsMovement.objects.order_by('issued_to').exclude(issued_to='').values_list('issued_to', flat=True).distinct()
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


def metal_movement_summaries(filters):
    nomenclatures = MetalNomenclature.objects.select_related('kind', 'mark')
    metal = filter_movements(MetalMovement.objects.order_by(), filters, nomenclatures, (
        ('kind', 'nomenclature__kind'), ('material_type', 'nomenclature__type'), ('mark', 'nomenclature__mark'),
    ), search_text=lambda item: f'{item.name_display} {item.size_display}')

    # Old metal receipts without a batch ID stay separate. A reversal can affect only part of a batch.
    metal = (
        metal.annotate(single_id=Case(When(batch_id__isnull=True, then=F('pk'))))
        .values('batch_id', 'single_id', 'type', 'nomenclature_id', 'warehouse_id', 'order_id', 'is_reverted')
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


def goods_movement_summaries(filters):
    nomenclatures = GoodsNomenclature.objects.select_related('kind', 'spec__kind', 'spec__mark')
    goods = filter_movements(GoodsMovement.objects.order_by(), filters, nomenclatures, (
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


def get_movement_page(filters, page_number):
    category = filters['category']
    if category == 'metal':
        queryset = metal_movement_summaries(filters)
    elif category == 'goods':
        queryset = goods_movement_summaries(filters)
    else:
        queryset = metal_movement_summaries(filters).union(goods_movement_summaries(filters), all=True)
    page = Paginator(queryset.order_by('-journal_date', 'category', '-movement_id'), 50).get_page(page_number)

    summaries = list(page)
    metal_records = MetalMovement.objects.select_related(
        'nomenclature__kind', 'nomenclature__type', 'nomenclature__mark', 'warehouse', 'order',
    ).in_bulk([row['movement_id'] for row in summaries if row['category'] == 'metal'])
    goods_records = GoodsMovement.objects.select_related(
        'nomenclature__kind', 'nomenclature__spec__kind', 'nomenclature__spec__mark', 'warehouse', 'order',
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
def movements(request, partial=False, category=''):
    form_class = {'metal': MetalMovementFilters, 'goods': GoodsMovementFilters}.get(category, MovementFilters)
    filters = form_class(request.GET)
    page = None
    if filters.is_valid():
        cleaned = filters.cleaned_data
        page = get_movement_page({**cleaned, 'category': category or cleaned.get('category')}, request.GET.get('page'))

    title, _, route, table_route = MOVEMENT_PAGES[category]
    tabs = [(label, f'warehouse:{tab_route}', scope == category) for scope, (_, label, tab_route, _) in MOVEMENT_PAGES.items()]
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


def get_metal_stock(filters):
    pieces = MetalPiece.objects.filter(Q(length_mm__gt=0) | Q(length_mm__isnull=True, width_mm__gt=0, height_mm__gt=0))
    for field, lookup in (
        ('kind', 'nomenclature__kind'), ('material_type', 'nomenclature__type'),
        ('mark', 'nomenclature__mark'), ('warehouse', 'warehouse'),
    ):
        if selected := filters[field]:
            pieces = pieces.filter(**{lookup: selected})

    totals = {}
    per_warehouse = (
        pieces.values('nomenclature_id', 'length_mm', 'warehouse_id', 'warehouse__name')
        .annotate(count=Count('pk'))
        .order_by('warehouse__name', 'warehouse_id')
    )
    for stock in per_warehouse:
        by_length = totals.setdefault(stock['nomenclature_id'], {})
        row = by_length.setdefault(stock['length_mm'], {'count': 0, 'warehouses': []})
        row['count'] += stock['count']
        row['warehouses'].append(stock['warehouse__name'])

    terms = filters['query'].casefold().split()
    nomenclatures = (
        MetalNomenclature.objects.filter(pk__in=pieces.order_by().values('nomenclature_id'))
        .select_related('kind', 'type', 'mark').order_by('kind__name', 'type__name', 'mark__name', 'pk')
    )
    rows = []
    for nomenclature in nomenclatures:
        name = nomenclature.name_display
        if nomenclature.pk not in totals or not all(term in name.casefold() for term in terms):
            continue
        by_length = totals[nomenclature.pk]
        lengths = sorted(by_length, key=lambda length: (length != FULL_METAL_LENGTH_MM, -(length or 0)))
        for length in lengths:
            row = by_length[length]
            rows.append({
                **row, 'nomenclature': nomenclature, 'name': name, 'length_mm': length,
                'is_full_length': length == FULL_METAL_LENGTH_MM,
                'is_offcut': length is not None and length < FULL_METAL_LENGTH_MM,
                'total_length_mm': length * row['count'] if length is not None else None,
            })
    return rows


def get_goods_stock(filters):
    pieces = GoodsPiece.objects.filter(issued_to__isnull=True, issued_at__isnull=True).filter(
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


def render_stock(request, filters_class, get_rows, category, page_title, partial):
    filters = filters_class(request.GET)
    table_template = f'warehouse/includes/_{category}_stock_table.html'
    context = {
        'page_title': page_title,
        'filters': filters,
        'rows': get_rows(filters.cleaned_data) if filters.is_valid() else [],
        'stock_route': f'warehouse:{category}_stock',
        'stock_table_route': f'warehouse:{category}_stock_table',
        'stock_refresh_event': f'warehouse:{category}-movements-changed',
        'stock_table_template': table_template,
    }
    template = table_template if partial else f'warehouse/{category}_stock.html'
    return render(request, template, context)


@require_GET
def metal_stock(request, partial=False):
    return render_stock(request, MetalStockFilters, get_metal_stock, 'metal', 'Остатки металла', partial)


@require_GET
def goods_stock(request, partial=False):
    return render_stock(request, GoodsStockFilters, get_goods_stock, 'goods', 'Остатки товара', partial)
