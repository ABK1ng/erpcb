from datetime import date, timedelta

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from equipment.models import ProductionArea
from orders.dashboard import METRICS, dashboard_data
from orders.models import ProductionOrder
from orders.services.access import OrderAccess
from orders.services.schedule import local


PERIODS = [('today', 'Сегодня'), ('week', 'Неделя'), ('month', 'Месяц'), ('custom', 'Произвольный период')]


def _preset_start(period, today):
    return {'today': today, 'week': today - timedelta(days=today.weekday()),
            'month': today.replace(day=1)}.get(period)


class DashboardPeriod(forms.Form):
    period = forms.ChoiceField(label='Период', required=False, choices=PERIODS)
    first = forms.DateField(label='С', required=False, input_formats=['%Y-%m-%d'],
                            widget=forms.DateInput(attrs={'type': 'date'}))
    last = forms.DateField(label='По', required=False, input_formats=['%Y-%m-%d'],
                           widget=forms.DateInput(attrs={'type': 'date'}))

    def __init__(self, data, *, today):
        super().__init__(data)
        self.today = today
        for field in self.fields.values():
            style = 'form-select' if isinstance(field.widget, forms.Select) else 'form-control'
            field.widget.attrs['class'] = f'{style} {style}-sm'

    def clean(self):
        values = super().clean()
        period = values['period'] = values.get('period') or 'week'
        first = _preset_start(period, self.today)
        if first is not None:
            values.update(first=first, last=self.today)
        elif not self.errors:
            first, last = values.get('first'), values.get('last')
            if not first or not last or first == date.min or first > last or last == date.max:
                raise forms.ValidationError('Проверьте начало и конец периода.')
        return values


class DashboardFilters(DashboardPeriod):
    def __init__(self, data, *, access, today):
        super().__init__(data, today=today)
        orders = access.filter_orders(category='analytics')
        equipment = orders.order_by('version__equipment__name', 'version__equipment_id').values_list(
            'version__equipment_id', 'version__equipment__name',
        ).distinct()
        order_options = orders.order_by('warehouse_order__number').values_list('pk', 'warehouse_order__number')
        areas = ProductionArea.objects.order_by('name', 'pk').values_list('pk', 'name')
        for key, label, options, coerce in (
            ('equipment', 'Оборудование', equipment, int), ('order', 'Заказ', order_options, int),
            ('area', 'Участок', areas, int), ('status', 'Состояние заказа', ProductionOrder.Status.choices, str),
            ('metric', 'Показатель', METRICS.items(), str),
        ):
            self.fields[key] = forms.TypedChoiceField(
                label=label, choices=[('', 'Все'), *options], coerce=coerce, required=False,
                widget=forms.HiddenInput if key == 'metric' else forms.Select(attrs={'class': 'form-select form-select-sm'}),
            )


def _filter_values(request, today):
    values = request.GET.copy()
    values.setdefault('period', 'week')
    first = _preset_start(values['period'] or 'week', today)
    if first is not None:
        values['first'] = first.isoformat()
        values['last'] = today.isoformat()
    return values


def overview_period(request, now):
    today = local(now).date()
    return DashboardPeriod(_filter_values(request, today), today=today)


@login_required
@never_cache
@require_safe
def production(request, *, json=False):
    access = request.order_access = OrderAccess.for_user(request.user)
    try:
        access.require('analytics')
    except PermissionDenied:
        if json:
            return JsonResponse({'error': 'Аналитика производства недоступна.'}, status=403)
        raise
    now = timezone.now()
    today = local(now).date()
    filters = DashboardFilters(_filter_values(request, today), access=access, today=today)
    valid = filters.is_valid()
    data = dashboard_data(access, filters.cleaned_data, now=now) if valid else {}
    if json:
        if not valid:
            return JsonResponse({'errors': filters.errors.get_json_data()}, status=400)
        data['period'] = {key: filters.cleaned_data[key] for key in ('period', 'first', 'last')}
        return JsonResponse(data)
    pages = {}
    if valid:
        for key in ('orders', 'occupancy', 'completed', 'stages', 'problems'):
            pages[key] = Paginator(data[key], 15).get_page(request.GET.get(f'{key}_page'))
        pages['labor'] = Paginator(data['time']['detail'], 15).get_page(request.GET.get('labor_page'))
    template = '_dashboard' if request.headers.get('X-Orders-Fragment') == 'dashboard' else 'dashboard'
    return render(request, f'orders/{template}.html', {
        'filters': filters, 'report': data, 'pages': pages, 'metric': filters.cleaned_data.get('metric'),
        'title': METRICS.get(filters.cleaned_data.get('metric')), 'period': filters.cleaned_data,
    })
