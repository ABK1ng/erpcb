from decimal import Decimal
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from .models import (
    GoodsKind, GoodsNomenclature, InventorySession, MetalNomenclature, StorageLocation, Warehouse,
)
from .services import inventory


def available_warehouses():
    open_ids = InventorySession.objects.filter(status=InventorySession.Status.OPEN).values('warehouse_id')
    return Warehouse.objects.filter(is_active=True).exclude(pk__in=open_ids)


class InventoryForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if not widget.is_hidden:
                widget.attrs['class'] = 'form-select' if isinstance(widget, forms.Select) else 'form-control'


class StartForm(InventoryForm):
    warehouse = forms.ModelChoiceField(queryset=Warehouse.objects.none(), label='Склад')
    responsible = forms.CharField(max_length=150, label='Ответственный за пересчёт')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['warehouse'].queryset = available_warehouses()


class CountForm(InventoryForm):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    storage_location = forms.ModelChoiceField(
        queryset=StorageLocation.objects.none(), required=False, label='Полка', empty_label='Без привязки к полке',
    )

    def __init__(self, *args, warehouse, **kwargs):
        super().__init__(*args, **kwargs)
        if warehouse.has_locations:
            location = self.fields['storage_location']
            location.queryset = warehouse.locations.filter(
                is_active=True, location_type=StorageLocation.Type.SHELF,
            ).select_related('parent__parent')
            location.label_from_instance = lambda shelf: shelf.full_code
        else:
            self.fields['storage_location'].widget = forms.HiddenInput()


class NomenclatureSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if value:
            item = value.instance
            option['attrs']['data-unit'] = (
                ('sheet' if item.kind.name == 'Лист' else 'm') if isinstance(item, MetalNomenclature) else item.unit
            )
        return option


class MetalCountForm(CountForm):
    field_order = ('nomenclature', 'length_mm', 'width_mm', 'height_mm', 'count', 'storage_location')
    nomenclature = forms.ModelChoiceField(
        queryset=MetalNomenclature.objects.select_related('kind', 'mark'),
        label='Номенклатура', widget=NomenclatureSelect,
    )
    length_mm = forms.IntegerField(label='Длина одного куска, мм', min_value=1, max_value=2147483647, required=False)
    width_mm = forms.IntegerField(label='Ширина листа, мм', min_value=1, max_value=2147483647, required=False)
    height_mm = forms.IntegerField(label='Высота листа, мм', min_value=1, max_value=2147483647, required=False)
    count = forms.IntegerField(label='Одинаковых кусков, шт.', min_value=1, max_value=10000, initial=1)

    def clean(self):
        data = super().clean()
        nomenclature = data.get('nomenclature')
        if nomenclature and nomenclature.kind.name == 'Лист':
            for field in ('width_mm', 'height_mm'):
                if data.get(field) is None and field not in self.errors:
                    self.add_error(field, 'Введите размер листа.')
        elif nomenclature and data.get('length_mm') is None and 'length_mm' not in self.errors:
            self.add_error('length_mm', 'Введите длину куска.')
        return data


class GoodsCountForm(CountForm):
    field_order = ('nomenclature', 'quantity', 'length_mm', 'storage_location')
    nomenclature = forms.ModelChoiceField(
        queryset=GoodsNomenclature.objects.select_related('kind', 'spec__kind', 'spec__mark'),
        label='Номенклатура', widget=NomenclatureSelect,
    )
    quantity = forms.DecimalField(
        label='Количество', min_value=Decimal('0.001'), max_digits=12, decimal_places=3,
        required=False, localize=True, widget=forms.TextInput(attrs={'inputmode': 'decimal'}),
    )
    length_mm = forms.IntegerField(label='Общая длина, мм', min_value=1, max_value=2147483647, required=False)

    def clean(self):
        data = super().clean()
        nomenclature = data.get('nomenclature')
        if nomenclature and nomenclature.unit == GoodsKind.Unit.M and data.get('length_mm') is None and 'length_mm' not in self.errors:
            self.add_error('length_mm', 'Введите общую длину товара.')
        elif nomenclature and nomenclature.unit != GoodsKind.Unit.M and data.get('quantity') is None and 'quantity' not in self.errors:
            self.add_error('quantity', 'Введите фактическое количество.')
        return data


class CloseForm(forms.Form):
    revision = forms.IntegerField(min_value=0)
    confirm_empty = forms.BooleanField(required=False)


class RemoveForm(forms.Form):
    category = forms.ChoiceField(choices=(('metal', 'Металл'), ('goods', 'Товары')))
    line_id = forms.IntegerField(min_value=1, max_value=2**63 - 1)


@require_http_methods(['GET', 'POST'])
def inventory_list(request):
    form = StartForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        try:
            session = inventory.start_inventory(form.cleaned_data['warehouse'].pk, form.cleaned_data['responsible'])
        except ValidationError as error:
            form.add_error(None, error)
        else:
            return redirect('warehouse:inventory_detail', pk=session.pk)

    sessions = InventorySession.objects.select_related('warehouse').order_by('-date', '-pk')
    return render(request, 'warehouse/inventory_list.html', {
        'page_title': 'Инвентаризация', 'form': form, 'has_available': available_warehouses().exists(),
        'open_sessions': sessions.filter(status=InventorySession.Status.OPEN),
        'history': Paginator(sessions.exclude(status=InventorySession.Status.OPEN), 25).get_page(request.GET.get('page')),
    })


@require_http_methods(['GET', 'POST'])
def inventory_detail(request, pk):
    session = get_object_or_404(InventorySession.objects.select_related('warehouse'), pk=pk)
    action = request.POST.get('action')
    detail_url = reverse('warehouse:inventory_detail', kwargs={'pk': pk})
    is_open = session.status == InventorySession.Status.OPEN
    count_forms = {}
    for category, available, form_class in (
        ('metal', inventory.counts_metal, MetalCountForm), ('goods', inventory.counts_goods, GoodsCountForm),
    ):
        if is_open and available(session.warehouse):
            count_forms[category] = form_class(
                request.POST if action == category else None, prefix=category, warehouse=session.warehouse,
                initial={
                    'nomenclature': request.GET.get(category), 'storage_location': request.GET.get('shelf'),
                    'revision': session.revision,
                },
            )

    if request.method == 'POST':
        try:
            if not is_open:
                raise ValidationError('Эта инвентаризация уже завершена.')
            if action in count_forms:
                form = count_forms[action]
                if form.is_valid():
                    add_count = inventory.add_metal_count if action == 'metal' else inventory.add_goods_count
                    try:
                        add_count(session, **form.cleaned_data)
                    except ValidationError as error:
                        form.data = form.data.copy()
                        form.data[form.add_prefix('revision')] = session.revision
                        form.add_error(None, ValidationError(error.messages))
                    else:
                        query = {action: form.cleaned_data['nomenclature'].pk}
                        if shelf := form.cleaned_data['storage_location']:
                            query['shelf'] = shelf.pk
                        return redirect(f'{detail_url}?{urlencode(query)}#{action}-count')
            elif action == 'remove':
                form = RemoveForm(request.POST)
                if not form.is_valid():
                    raise ValidationError('Выберите строку пересчёта.')
                inventory.remove_count(session, **form.cleaned_data)
                return redirect(f'{detail_url}#fact')
            elif action == 'close':
                form = CloseForm(request.POST)
                if not form.is_valid():
                    raise ValidationError('Проверьте расхождения перед закрытием.')
                inventory.close_inventory(session, **form.cleaned_data)
                messages.success(request, 'Остатки обновлены. Склад открыт для операций.')
                return redirect(detail_url)
            elif action == 'cancel':
                inventory.cancel_inventory(session)
                messages.success(request, 'Инвентаризация отменена. Склад открыт для операций.')
                return redirect(detail_url)
            else:
                raise ValidationError('Выберите действие для этой инвентаризации.')
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))

    is_open = session.status == InventorySession.Status.OPEN
    review = is_open and ('review' in request.GET or action == 'close')
    metal_lines = session.metal_counts.select_related('nomenclature__kind', 'nomenclature__mark', 'storage_location__parent__parent').order_by('pk')
    goods_lines = session.goods_counts.select_related(
        'nomenclature__kind', 'nomenclature__spec__kind', 'nomenclature__spec__mark', 'storage_location__parent__parent',
    ).order_by('pk')
    return render(request, 'warehouse/inventory_detail.html', {
        'page_title': f'Инвентаризация №{session.pk}', 'session': session,
        'is_open': is_open, 'review': review,
        'count_forms': count_forms, 'metal_lines': metal_lines, 'goods_lines': goods_lines,
        'differences': inventory.Reconciliation(session).differences if review else None,
    })
