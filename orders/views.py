import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from equipment.views import equipment_photo_response
from orders.forms import CatalogFilters, ConvertOrderForm, CreateOrderForm, EditOrderForm, RevisionForm
from orders.models import ProductionOrder
from orders.presentation import SECTIONS, TONES, section_context
from orders.services import OrderAccess, convert_to_stock, create_order, edit_order, release_order
from orders.services.excel_report import build_order_report
from orders.services.exceptions import OrderConflict, OrderServiceError
from orders.services.readiness import operation_progress, order_readiness


S = ProductionOrder.Status
PAGE_SIZE = 18
COMMANDS = {
    'edit': ('Редактировать заказ', 'Сохранить', EditOrderForm, edit_order),
    'release': ('Разрешить производство', 'Разрешить производство', RevisionForm, release_order),
    'convert_to_stock': ('Перевести заказ на склад', 'Перевести на склад', ConvertOrderForm, convert_to_stock),
}


def _access(request):
    request.order_access = OrderAccess.for_user(request.user)
    return request.order_access


def _orders():
    return ProductionOrder.objects.select_related('warehouse_order', 'version__equipment')


@never_cache
@login_required
@require_safe
def export_excel(request, pk):
    try:
        output, filename = build_order_report(actor=request.user, order_id=pk)
    except OrderConflict as error:
        return JsonResponse({'error': error.messages[0]}, status=409)
    except OrderServiceError as error:
        return JsonResponse({'error': error.messages[0]}, status=422)
    return FileResponse(output, as_attachment=True, filename=filename,
                        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def _overdue():
    return Q(planned_shipping__lt=timezone.localdate(), shipped_at__isnull=True) & ~Q(status=S.SHIPPED)


def _catalog_context(request, access):
    orders = access.filter_orders(_orders())
    rights = access.catalog_capabilities()
    customer = 'customer' in rights
    equipment = orders.order_by('version__equipment__name', 'version__equipment_id').values_list(
        'version__equipment_id', 'version__equipment__name',
    ).distinct()
    filters = CatalogFilters(request.GET, equipment=equipment, shipping=customer)
    stats = orders.aggregate(
        total=Count('pk'), preparation=Count('pk', filter=Q(status=S.PREPARATION)),
        production=Count('pk', filter=Q(status=S.PRODUCTION)),
        inspection=Count('pk', filter=Q(status=S.INSPECTION)),
        shipping=Count('pk', filter=Q(status=S.STORED)),
        **({'overdue': Count('pk', filter=_overdue())} if customer else {}),
    )
    indicators = [(label, stats[key], icon) for key, label, icon in (
        ('total', 'Всего заказов', 'clipboard-list'), ('preparation', 'В подготовке', 'pencil'),
        ('production', 'В производстве', 'tools'), ('inspection', 'На приёмке ОТК', 'clipboard-check'),
        ('shipping', 'Готовы к отгрузке', 'truck'), ('overdue', 'Просрочено', 'clock-exclamation'),
    ) if key in stats]
    if filters.is_valid():
        data = filters.cleaned_data
        if data['q']:
            term = re.escape(data['q'])
            match = Q(warehouse_order__number__iregex=term) | Q(equipment_name__iregex=term)
            match |= Q(version_number__iregex=term)
            if customer:
                match |= Q(customer__iregex=term)
            orders = orders.filter(match)
        for field in ('status', 'equipment', 'purpose'):
            if data[field]:
                orders = orders.filter(**{('version__equipment_id' if field == 'equipment' else field): data[field]})
        sort = data['sort'] or 'recent'
    else:
        sort = 'recent'
        if filters.is_bound:
            orders = orders.none()
    page = Paginator(orders.order_by(*filters.SORTS[sort][1]), PAGE_SIZE).get_page(request.GET.get('page'))
    ids = [order.pk for order in page]
    progress = operation_progress(access=access, order_ids=ids) if ids else {}
    overdue = set(orders.filter(_overdue(), pk__in=ids).values_list('pk', flat=True)) if customer else set()
    rows = [{'order': order, 'progress': progress.get(order.pk), 'tone': TONES[order.status],
             'overdue': order.pk in overdue} for order in page]
    return {'filters': filters, 'indicators': indicators, 'rows': rows, 'page': page,
            'can_create': 'create' in rights, 'show_customer': customer}


@login_required
@never_cache
@require_safe
def catalog(request):
    access = _access(request)
    if not access.can_view_catalog():
        raise PermissionDenied
    fragment = request.headers.get('X-Orders-Fragment') == 'catalog'
    return render(request, 'orders/_catalog_content.html' if fragment else 'orders/catalog.html',
                  _catalog_context(request, access))


@login_required
@never_cache
@require_safe
def detail(request, pk):
    access = _access(request)
    order = get_object_or_404(access.filter_orders(_orders()), pk=pk)
    rights = access.capabilities(pk)
    access_section = request.GET.get('section', 'overview')
    if access_section not in SECTIONS:
        raise Http404
    tabs = [(key, label) for key, (label, categories) in SECTIONS.items() if rights & categories]
    if access_section not in dict(tabs):
        raise PermissionDenied
    fragment = request.headers.get('X-Orders-Fragment')
    readiness = None
    if 'readiness' in rights and (fragment != 'section' or access_section in ('overview', 'structure')):
        try:
            readiness = order_readiness(actor=request.user, order_id=pk)
        except OrderConflict as exc:
            return render(request, 'orders/error.html', {'message': exc.messages[0]}, status=409)
    context = {'order': order, 'rights': rights, 'tone': TONES[order.status], 'tabs': tabs,
               'section': access_section, 'readiness': readiness,
               'overdue': ('customer' in rights and order.planned_shipping and not order.shipped_at
                           and order.status != S.SHIPPED and order.planned_shipping < timezone.localdate())}
    try:
        context.update(section_context(request, access, order, rights, access_section, readiness))
    except OrderConflict as exc:
        return render(request, 'orders/error.html', {'message': exc.messages[0]}, status=409)
    template = {'section': '_sections', 'detail': '_detail'}.get(fragment, 'detail')
    return render(request, f'orders/{template}.html', context)


@login_required
@never_cache
@require_safe
def photo(request, pk, size):
    access = _access(request)
    order = get_object_or_404(access.filter_orders(_orders()), pk=pk)
    equipment = order.version.equipment
    return equipment_photo_response(equipment, 'full' if size == 'thumbnail' and not equipment.photo_thumbnail else size)


def _form_response(request, form, title, submit, *, order=None, action=None, status=200, return_url=None):
    context = {'form': form, 'form_title': title, 'submit_label': submit, 'order': order, 'action': action,
               'return_url': return_url}
    template = '_command' if request.headers.get('X-Orders-Fragment') == 'command' else 'command'
    return render(request, f'orders/{template}.html', context, status=status)


def _form_errors(form, exc):
    if hasattr(exc, 'error_dict'):
        for field, errors in exc.error_dict.items():
            form.add_error(field if field in form.fields else None, errors)
    else:
        form.add_error(None, exc)
    return 409 if isinstance(exc, OrderConflict) else 422


def _success(request, order, message):
    url = reverse('orders:detail', args=[order.pk])
    return command_success(request, url, message)


def command_success(request, url, message):
    if request.headers.get('X-Orders-Fragment') == 'command':
        return JsonResponse({'url': url, 'message': message})
    messages.success(request, message)
    return redirect(url)


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def create(request):
    _access(request).require('create')
    form = CreateOrderForm(request.POST if request.method == 'POST' else None)
    status = 200
    if request.method == 'POST':
        status = 422
        if form.is_valid():
            data = form.cleaned_data.copy()
            data['equipment_id'] = data.pop('equipment')
            data['version_id'] = data.pop('version')
            try:
                order = create_order(actor=request.user, **data)
            except ValidationError as exc:
                status = _form_errors(form, exc)
            else:
                return _success(request, order, 'Заказ создан.')
    return _form_response(request, form, 'Создать заказ', 'Создать заказ', status=status)


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def change(request, pk, action):
    access = _access(request)
    access.require(action, pk)
    order = get_object_or_404(access.filter_orders(_orders()), pk=pk)
    title, submit, form_class, command = COMMANDS[action]
    initial = {'revision': order.revision}
    if action == 'edit':
        initial.update({field: getattr(order, field) for field in ('customer', 'planned_shipping', 'notes', 'purpose')})
    form = form_class(request.POST if request.method == 'POST' else None, initial=initial)
    status = 200
    if request.method == 'POST':
        status = 422
        if form.is_valid():
            data = form.cleaned_data.copy()
            revision = data.pop('revision')
            try:
                order = command(actor=request.user, order_id=pk, expected_revision=revision,
                                **({'changes': data} if action == 'edit' else data))
            except ValidationError as exc:
                status = _form_errors(form, exc)
            else:
                return _success(request, order, {
                    'edit': 'Реквизиты сохранены.', 'release': 'Производство разрешено.',
                    'convert_to_stock': 'Заказ переведён на склад.',
                }[action])
    return _form_response(request, form, title, submit, order=order, action=action, status=status)
