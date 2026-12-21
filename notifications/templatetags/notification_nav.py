from django import template

from notifications.services import visible_notifications


register = template.Library()


@register.simple_tag
def notification_unread(user):
    return visible_notifications(user).filter(read_at=None).count()
