from django import template

register = template.Library()


@register.simple_tag(takes_context=True)
def nav_active(context, *names):
    """Возвращает 'active', если текущий url_name совпадает с любым из names.

    Использование в шаблоне:
        {% nav_active 'metal_stock' %}
        {% nav_active 'metal_stock' 'metal_stock_detail' %}
    """
    request = context.get('request')
    if not request:
        return ''
    match = getattr(request, 'resolver_match', None)
    if not match:
        return ''
    if match.url_name in names:
        return 'active'
    return ''