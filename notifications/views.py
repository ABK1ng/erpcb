from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .services import visible_notifications


CATEGORIES = {
    'orders': ('Заказы', 'clipboard-list'),
    'work': ('Производство', 'tools'),
    'equipment': ('Технические версии', 'versions'),
    'quality': ('ОТК', 'clipboard-check'),
    'warehouse': ('Склад', 'package'),
    'deadlines': ('Сроки', 'clock-exclamation'),
}
EVENT_ICONS = {
    'released': 'player-play', 'team-added': 'user-plus', 'tasks-assigned': 'list-check',
    'tasks-available': 'list-details', 'assembly-ready': 'circle-check',
    'inspection-returned': 'arrow-back-up', 'inspection-accepted': 'rosette-discount-check',
    'stock-received': 'package-import', 'shipped': 'truck-delivery',
}


@login_required
@never_cache
@require_GET
def inbox(request):
    owned = visible_notifications(request.user)
    categories = sorted(
        ((key, CATEGORIES.get(key, (key, 'bell'))[0])
         for key in owned.order_by().values_list('category', flat=True).distinct()),
        key=lambda pair: pair[1],
    )
    category = request.GET.get('category', '')
    mode = request.GET.get('mode', '')
    rows = owned.filter(read_at=None) if mode == 'unread' else owned
    if category:
        rows = rows.filter(category=category)
    page = Paginator(rows, 25).get_page(request.GET.get('page'))
    for row in page.object_list:
        row.category_label, default_icon = CATEGORIES.get(row.category, (row.category, 'bell'))
        row.icon = EVENT_ICONS.get(row.event_type, default_icon)
    template = '_results' if request.headers.get('X-Notification-Fragment') == '1' else 'inbox'
    return render(request, f'notifications/{template}.html', {
        'page': page, 'categories': categories, 'category': category, 'mode': mode,
    })


@login_required
@never_cache
@require_GET
def unread(request):
    return JsonResponse({'count': visible_notifications(request.user).filter(read_at=None).count()})


@login_required
@never_cache
@require_POST
def read(request, pk=None):
    owned = visible_notifications(request.user)
    if pk is not None:
        owned = owned.filter(pk=pk)
        if not owned.exists():
            raise Http404
    owned.filter(read_at=None).update(read_at=timezone.now())
    if request.headers.get('X-Notification-Fragment') == '1':
        return JsonResponse({
            'count': visible_notifications(request.user).filter(read_at=None).count(),
        })
    return redirect('notifications:inbox')


@login_required
@never_cache
@require_GET
def open_target(request, pk):
    row = get_object_or_404(visible_notifications(request.user), pk=pk)
    return redirect(row.url)
