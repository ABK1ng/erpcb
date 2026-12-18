from django import template

from project_chats.unread import unread_counts

register = template.Library()


@register.simple_tag(takes_context=True)
def unread_message_count(context):
    return sum(unread_counts(context["request"]).values())
