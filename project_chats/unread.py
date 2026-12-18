from django.db.models import Count, OuterRef, PositiveBigIntegerField, Subquery
from django.db.models.functions import Coalesce

from .access import visible_chats
from .models import Message, ReadCursor


def unread_counts(request):
    if not hasattr(request, "_chat_unread_counts"):
        user = request.user
        cursor = ReadCursor.objects.filter(chat_id=OuterRef("chat_id"), user=user)
        counts = (
            Message.objects.filter(chat__in=visible_chats(user))
            .exclude(author=user)
            .filter(pk__gt=Coalesce(Subquery(cursor.values("message_id")), 0, output_field=PositiveBigIntegerField()))
            .values("chat_id")
            .annotate(total=Count("pk"))
            .values_list("chat_id", "total")
        )
        request._chat_unread_counts = dict(counts)
    return request._chat_unread_counts


def mark_read(chat, user, message_id):
    cursor, created = ReadCursor.objects.get_or_create(
        chat=chat, user=user, defaults={"message_id": message_id},
    )
    if not created:
        ReadCursor.objects.filter(pk=cursor.pk, message_id__lt=message_id).update(message_id=message_id)
