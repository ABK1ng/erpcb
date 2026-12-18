from django import template

from equipment.access import equipment_access
from equipment.permissions import VIEW_TEMPLATES


register = template.Library()


@register.simple_tag(takes_context=True)
def equipment_catalog_visible(context):
    request = context.get('request')
    return request is not None and equipment_access(request).allows(VIEW_TEMPLATES)
