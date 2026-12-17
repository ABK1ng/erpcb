import re

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import F, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from orders.management_forms import ManagementForm, select
from orders.models import ProductionOrder
from orders.views import _access, _form_errors, _form_response, command_success
from warehouse.models import FinishedEquipment, StorageLocation
from warehouse.services.finished_equipment import (
    finished_destinations, finished_equipment_visible, list_finished_equipment, move_finished_equipment,
    pending_finished_equipment, receive_finished_equipment, ship_finished_equipment, visible_finished_warehouses,
    writable_finished_warehouses,
)


STATUS = ProductionOrder.Status
COMMANDS = {
    'receive': ('receive', 'Принять оборудование на склад', receive_finished_equipment),
    'move': ('move_finished', 'Изменить место хранения', move_finished_equipment),
    'ship': ('ship', 'Отгрузить оборудование', ship_finished_equipment),
}
HISTORY = {
    'finished_equipment_received': 'Приёмка', 'finished_equipment_moved': 'Смена места хранения',
    'finished_equipment_shipped': 'Отгрузка',
}


@login_required
@never_cache
@require_safe
def index(request):
    access = _access(request)
    if not finished_equipment_visible(actor=request.user, access=access):
        raise PermissionDenied
    filters = ManagementForm(request.GET, {
        'q': forms.CharField(label='Номер заказа, оборудование или заказчик', max_length=255, required=False),
        'status': select('Состояние', [(status, status.label) for status in (STATUS.ACCEPTED, STATUS.STORED, STATUS.SHIPPED)],
                         required=False, empty='Все', coerce=str),
    }, strict=False)
    pending = pending_finished_equipment(actor=request.user).select_related('warehouse_order').filter(
        inspections__status='accepted',
    ).annotate(accepted_at=F('inspections__decided_at')).order_by('-accepted_at', '-pk')
    stored = list_finished_equipment(actor=request.user)
    if filters.is_valid():
        token = re.escape(filters.cleaned_data['q'])
        if token:
            pending = pending.filter(Q(warehouse_order__number__iregex=token) | Q(equipment_name__iregex=token)
                                     | Q(customer__iregex=token))
            stored = stored.filter(Q(order__warehouse_order__number__iregex=token) | Q(order__equipment_name__iregex=token)
                                   | Q(order__customer__iregex=token))
        status = filters.cleaned_data['status']
        if status in (STATUS.STORED, STATUS.SHIPPED):
            pending = pending.none()
            stored = stored.filter(order__status=status)
        elif status == STATUS.ACCEPTED:
            stored = stored.none()
    else:
        pending, stored = pending.none(), stored.none()
    writable = set(writable_finished_warehouses(actor=request.user).values_list('pk', flat=True))
    page = Paginator(stored, 25).get_page(request.GET.get('page'))
    locations = StorageLocation.objects.select_related('warehouse', 'parent__parent').in_bulk(
        [row['location_id'] for row in page],
    )
    rows = [{**row, 'status_label': STATUS(row['status']).label, 'location': locations.get(row['location_id']),
             'can_move': access.allows('move_finished') and row['status'] == STATUS.STORED and row['warehouse_id'] in writable,
             'can_ship': access.allows('ship') and row['status'] == STATUS.STORED and row['warehouse_id'] in writable}
            for row in page]
    template = ('warehouse/_finished_content.html' if request.headers.get('X-Orders-Fragment') == 'catalog'
                else 'warehouse/finished.html')
    return render(request, template, {'pending': Paginator(pending, 25).get_page(request.GET.get('pending_page')),
                                      'page': page, 'rows': rows, 'filters': filters})


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def command(request, pk, action):
    if action not in COMMANDS:
        raise Http404
    permission, title, service = COMMANDS[action]
    access = _access(request)
    access.require(permission, pk)
    source = None
    if action == 'receive':
        order = get_object_or_404(pending_finished_equipment(actor=request.user), pk=pk)
    else:
        item = get_object_or_404(
            FinishedEquipment.objects.select_related('order', 'location').filter(
                order__in=access.filter_orders(category='shipping'),
                location__warehouse__in=writable_finished_warehouses(actor=request.user),
            ), order_id=pk,
        )
        order, source = item.order, item.location
    fields = {}
    if action != 'ship':
        locations = finished_destinations(actor=request.user, order=order, source=source)
        fields['location_id'] = select('Место хранения', [(row.pk, row.full_path) for row in locations])
    form = ManagementForm(request.POST if request.method == 'POST' else None, fields, revision=order.revision)
    back = reverse('warehouse:finished')
    status = 200
    if request.method == 'POST':
        status = 422
        if form.is_valid():
            data = form.cleaned_data
            try:
                service(actor=request.user, order_id=pk, expected_revision=data.pop('revision'), **data)
            except ValidationError as exc:
                status = _form_errors(form, exc)
            else:
                return command_success(request, back, 'Операция с оборудованием сохранена.')
    return _form_response(request, form, title, title, order=order, status=status, return_url=back)


@login_required
@never_cache
@require_safe
def history(request, pk):
    _access(request)
    row = get_object_or_404(list_finished_equipment(actor=request.user), order_id=pk)
    order = ProductionOrder.objects.get(pk=pk)
    readable = set(visible_finished_warehouses(actor=request.user).values_list('pk', flat=True))
    events = order.events.filter(action__in=HISTORY).select_related('author').order_by('-occurred_at', '-pk')
    location_ids = {
        data['location'] for event in events for data in (event.before, event.after)
        if data.get('warehouse') in readable and data.get('location')
    }
    locations = StorageLocation.objects.filter(warehouse_id__in=readable).select_related('warehouse', 'parent__parent').in_bulk(
        location_ids,
    )
    rows = [(event, HISTORY[event.action], locations.get(event.before.get('location')),
             locations.get(event.after.get('location'))) for event in events if event.after.get('warehouse') in readable]
    return render(request, 'warehouse/finished_history.html', {'item': row, 'events': rows})

