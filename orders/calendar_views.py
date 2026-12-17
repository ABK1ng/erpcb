from calendar import monthrange
from datetime import date, timedelta

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from equipment.models import ProductionArea
from orders.management_forms import ManagementForm, calendar_day, clock, select
from orders.management_queries import employee_name, object_id
from orders.models import CalendarException, ProductionOrder, TaskAssignment
from orders.production_calendar import calendar_data
from orders.services.access import OrderAccess, active_employments
from orders.services.exceptions import OrderConflict, OrderServiceError
from orders.services.planning import change_orders_plan, change_plan, target_options
from orders.services.schedule import END, local, set_calendar_day


MODES = {'day': 'День', 'week': 'Неделя', 'month': 'Месяц', 'gantt': 'Диаграмма Ганта'}
DAY_KINDS = {'holiday': 'Праздник', 'day_off': 'Дополнительный выходной',
             'working': 'Перенесённый рабочий день', 'short': 'Сокращённая смена'}
EDITABLE = (
    ProductionOrder.Status.PREPARATION, ProductionOrder.Status.RELEASED, ProductionOrder.Status.PRODUCTION,
)


def _month_step(day, step):
    month = day.month + step
    if month == 0:
        return date(day.year - 1, 12, 1)
    if month == 13:
        return date(day.year + 1, 1, 1)
    return day.replace(month=month, day=1)


def _bounds(mode, day):
    if mode == 'day':
        return day, day, day - timedelta(days=1), day + timedelta(days=1)
    if mode == 'week':
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=6), day - timedelta(days=7), day + timedelta(days=7)
    start = day.replace(day=1)
    return start, start.replace(day=monthrange(day.year, day.month)[1]), _month_step(day, -1), _month_step(day, 1)


def _filters(request, access, mode, today):
    orders = access.filter_orders()
    pairs = orders.order_by('version__equipment__name', 'version__equipment_id').values_list(
        'version__equipment_id', 'version__equipment__name',
    ).distinct()
    order_choices = orders.order_by('warehouse_order__number').values_list('pk', 'warehouse_order__number')
    areas = ProductionArea.objects.order_by('name').values_list('pk', 'name')
    fields = {
        'mode': forms.CharField(widget=forms.HiddenInput),
        'date': calendar_day('Дата', required=False),
        'order': select('Заказ', order_choices, required=False, empty='Все'),
        'equipment': select('Оборудование', pairs, required=False, empty='Всё'),
        'area': select('Участок', areas, required=False, empty='Все'),
        'status': select('Статус заказа', ProductionOrder.Status.choices, coerce=str, required=False, empty='Все'),
    }
    if access.allows('analytics'):
        users = active_employments().values('user_id')
        assigned = TaskAssignment.objects.filter(task__order__in=orders).order_by().values('member__user_id')
        staff = get_user_model().objects.filter(Q(pk__in=users) | Q(pk__in=assigned)).order_by(
            'last_name', 'first_name', 'username',
        )
        fields['employee'] = select('Сотрудник', [(user.pk, employee_name(user)) for user in staff],
                                    required=False, empty='Все')
    if mode == 'gantt':
        fields.update(first=calendar_day('С', required=False), last=calendar_day('По', required=False))
    else:
        for name in ('first', 'last'):
            fields[name] = forms.CharField(required=False, widget=forms.HiddenInput)
    data = request.GET.copy()
    data['mode'] = mode
    data.setdefault('date', today.isoformat())
    return ManagementForm(data, fields, strict=False)


def _nav(request, **params):
    query = request.GET.copy()
    for key, value in params.items():
        if value is None:
            query.pop(key, None)
        else:
            query[key] = value.isoformat() if isinstance(value, date) else value
    return f'{request.path}?{query.urlencode()}'


@login_required
@never_cache
@require_safe
def production_calendar(request):
    access = request.order_access = OrderAccess.for_user(request.user)
    if not access.can_view_calendar():
        raise PermissionDenied
    management = access.allows('analytics')
    modes = MODES if management else {key: label for key, label in MODES.items() if key != 'gantt'}
    mode = request.GET.get('mode', 'week')
    if mode == 'gantt' and not management:
        raise PermissionDenied
    if mode not in modes:
        mode = 'week'
    today = local(timezone.now()).date()
    filters = _filters(request, access, mode, today)
    valid = filters.is_valid()
    values = filters.cleaned_data
    day = values.get('date') or today
    first, last, previous, following = _bounds(mode, day)
    if mode == 'gantt' and (values.get('first') or values.get('last')):
        left, right = values.get('first'), values.get('last')
        if not left or not right or not 0 <= (right - left).days < 366:
            filters.add_error(None, 'Укажите обе границы периода длительностью до 366 дней.')
            valid = False
        else:
            first, last = left, right
            offset = last - first + timedelta(days=1)
            previous, following = day - offset, day + offset
    nav = dict(
        previous=_nav(request, mode=mode, date=previous),
        following=_nav(request, mode=mode, date=following),
        today=_nav(request, mode=mode, date=today, **({'first': None, 'last': None} if mode == 'gantt' else {})),
    )
    if valid and mode == 'gantt' and values.get('first'):
        for key, delta in (('previous', -offset), ('following', offset)):
            nav[key] = None
            if date(2, 1, 1) <= first + delta <= last + delta <= date(9998, 12, 31):
                nav[key] = _nav(request, mode=mode, date=first + delta, first=first + delta, last=last + delta)
    tabs = [{'key': key, 'label': label, 'url': _nav(request, mode=key, date=day)} for key, label in modes.items()]
    data = calendar_data(access, values, first=first, last=last, today=today, gantt=mode == 'gantt') if valid else {}
    context = {
        **data, 'valid': valid, 'filters': filters, 'mode': mode, 'tabs': tabs, 'today': today,
        'first': first, 'last': last, 'nav': nav, 'month_offset': range(first.weekday()) if mode == 'month' else (),
        'management': management, 'calendar_settings': access.allows('manage_calendar'),
        'selected_order': values.get('order'), 'day_selected': day,
    }
    template = '_calendar' if request.headers.get('X-Orders-Fragment') == 'calendar' else 'production_calendar'
    return render(request, f'orders/{template}.html', context)


def _command(request, form, title, *, return_url, save, order=None):
    fragment = request.headers.get('X-Orders-Fragment') == 'command'
    status = 200
    if request.method == 'POST':
        status = 422
        if form.is_valid():
            try:
                save(**form.cleaned_data)
            except OrderServiceError as exc:
                form.add_error(None, exc)
                if isinstance(exc, OrderConflict):
                    status = 409
            else:
                if fragment:
                    return JsonResponse({'url': return_url, 'message': 'Планирование сохранено.'})
                return redirect(return_url)
    return render(request, 'orders/_command.html' if fragment else 'orders/command.html', {
        'form': form, 'form_title': title, 'submit_label': 'Сохранить', 'return_url': return_url, 'order': order,
    }, status=status)


def _plan_fields():
    return {'planned_start': calendar_day('Плановое начало', required=False),
            'planned_end': calendar_day('Плановое окончание', required=False)}


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def edit_plan(request, pk):
    access = request.order_access = OrderAccess.for_user(request.user)
    access.require('plan', pk)
    order = ProductionOrder.objects.get(pk=pk)
    options = target_options(pk)
    targets = request.GET.getlist('targets') or ['order']
    initial = {'targets': targets}
    if len(targets) == 1 and targets[0] in dict(options):
        kind, _, value = targets[0].partition(':')
        stage = order if kind == 'order' else order.stages.filter(**{f'{kind}_id': int(value)}).first()
        if stage is not None:
            initial.update(planned_start=stage.planned_start, planned_end=stage.planned_end)
    fields = {'targets': forms.MultipleChoiceField(label='Заказ и этапы', choices=options,
                                                   widget=forms.SelectMultiple(attrs={'size': 9})), **_plan_fields()}
    form = ManagementForm(request.POST if request.method == 'POST' else None,
                          fields, revision=order.revision, initial=initial)
    form.fields['targets'].help_text = 'Выбранные строки получат одинаковые даты. Пустое поле снимает соответствующую дату.'

    def save(revision, **values):
        change_plan(actor=request.user, order_id=pk, expected_revision=revision, **values)

    url = reverse('orders:detail', args=[pk]) + '?section=planning'
    return _command(request, form, 'Плановые сроки', return_url=url, save=save, order=order)


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def edit_orders_plan(request):
    access = request.order_access = OrderAccess.for_user(request.user)
    access.require('analytics')
    eligible = access.filter_orders(category='planning').filter(status__in=EDITABLE).select_related('warehouse_order')
    submitted = {}
    for key in request.POST.getlist('orders'):
        pk, _, revision = key.partition(':')
        try:
            submitted[object_id(pk)] = object_id(revision)
        except Http404:
            continue
    choices = [(f'{order.pk}:{submitted.get(order.pk, order.revision)}',
                f'№ {order.warehouse_order.number} · {order.equipment_name}')
               for order in eligible.order_by('warehouse_order__number', 'pk')]
    fields = {'orders': forms.MultipleChoiceField(label='Заказы', choices=choices,
                                                  widget=forms.SelectMultiple(attrs={'size': 9})), **_plan_fields()}
    form = ManagementForm(request.POST if request.method == 'POST' else None, fields)

    def save(orders, **values):
        revisions = {int(pk): int(revision) for pk, revision in (key.split(':') for key in orders)}
        change_orders_plan(actor=request.user, revisions=revisions, **values)

    return _command(request, form, 'Плановые сроки заказов', return_url=reverse('orders:calendar'), save=save)


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def edit_calendar_day(request):
    access = request.order_access = OrderAccess.for_user(request.user)
    access.require('manage_calendar')
    day_field = calendar_day()
    try:
        initial_day = day_field.clean(request.GET.get('date'))
    except forms.ValidationError:
        initial_day = local(timezone.now()).date()
    existing = CalendarException.objects.filter(date=initial_day).first()
    ending = clock('Окончание сокращённой смены')
    ending.required = False
    fields = {'day': day_field, 'kind': forms.ChoiceField(label='Вид дня', choices=DAY_KINDS.items()),
              'shift_end': ending, 'reason': forms.CharField(label='Основание', required=False, max_length=255)}
    kind, reason = 'day_off', ''
    if existing:
        reason = existing.reason
        if existing.working:
            kind = 'short' if existing.shift_end else 'working'
        elif reason.startswith(DAY_KINDS['holiday']):
            kind = 'holiday'
        prefix = DAY_KINDS[kind]
        if reason == prefix:
            reason = ''
        elif reason.startswith(f'{prefix} · '):
            reason = reason[len(prefix) + 3:]
    initial = dict(day=initial_day, kind=kind, shift_end=existing.shift_end if existing else None,
                   reason=reason)
    form = ManagementForm(request.POST if request.method == 'POST' else None, fields, initial=initial)

    def save(day, kind, shift_end, reason):
        if (kind == 'short') != (shift_end is not None):
            raise OrderServiceError('Время окончания указывается для сокращённой смены.')
        if kind == 'short' and shift_end >= END:
            raise OrderServiceError('Сокращённая смена должна закончиться до 16:00.')
        label = DAY_KINDS[kind]
        reason = f'{label} · {reason}' if reason else label
        if len(reason) > 255:
            raise OrderServiceError('Сократите основание до 255 символов с учётом вида дня.')
        set_calendar_day(actor=request.user, day=day, working=kind in ('working', 'short'),
                         shift_end=shift_end, reason=reason)

    return _command(request, form, 'Настроить рабочий день', return_url=reverse('orders:calendar'), save=save)
