from django import template

from orders.dashboard import minutes


register = template.Library()
register.filter('labor_time', minutes)


@register.simple_tag(takes_context=True)
def dashboard_page(context, key, number):
    params = context['request'].GET.copy()
    params[key] = number
    return '?' + params.urlencode()
