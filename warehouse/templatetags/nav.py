from django import template

register = template.Library()


@register.simple_tag(takes_context=True)
def nav_active(context, *names):
    """Возвращает 'active' при совпадении полного или короткого имени маршрута.

    Использование в шаблоне:
        {% nav_active 'metal_stock' %}
        {% nav_active 'warehouse:inventory_list' 'warehouse:inventory_detail' %}
    """
    request = context.get('request')
    if not request:
        return ''
    match = getattr(request, 'resolver_match', None)
    if not match:
        return ''
    if match.view_name in names or match.url_name in names:
        return 'active'
    return ''
