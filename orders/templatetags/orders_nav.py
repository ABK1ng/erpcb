from django import template

from orders.services import OrderAccess


register = template.Library()


@register.simple_tag(takes_context=True)
def orders_catalog_visible(context):
    request = context.get('request')
    if request is None or not request.user.is_authenticated:
        return False
    access = getattr(request, 'order_access', None) or OrderAccess.for_user(request.user)
    return access.can_view_catalog()


@register.simple_tag(takes_context=True)
def orders_calendar_visible(context):
    request = context.get('request')
    if request is None or not request.user.is_authenticated:
        return False
    access = getattr(request, 'order_access', None) or OrderAccess.for_user(request.user)
    return access.can_view_calendar()


@register.simple_tag(takes_context=True)
def orders_workspace_visible(context):
    request = context.get('request')
    if request is None or not request.user.is_authenticated:
        return False
    access = getattr(request, 'order_access', None) or OrderAccess.for_user(request.user)
    return access.can_view_workspace()


@register.simple_tag(takes_context=True)
def orders_management_visible(context, permission):
    request = context.get('request')
    if request is None or not request.user.is_authenticated:
        return False
    access = getattr(request, 'order_access', None) or OrderAccess.for_user(request.user)
    return access.allows(permission)


@register.simple_tag(takes_context=True)
def finished_equipment_menu_visible(context):
    from warehouse.services.finished_equipment import finished_equipment_visible

    request = context.get('request')
    if request is None or not request.user.is_authenticated:
        return False
    if not hasattr(request, '_finished_equipment_menu_visible'):
        request._finished_equipment_menu_visible = finished_equipment_visible(
            actor=request.user, access=getattr(request, 'order_access', None),
        )
    return request._finished_equipment_menu_visible
