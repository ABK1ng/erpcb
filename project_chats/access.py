from django.db.models import Q

from orders.services.access import OrderAccess

from .models import Chat


def visible_chats(user):
    order_chats = OrderAccess.for_user(user).filter_orders(category="chat").exclude(chat=None)
    return Chat.objects.filter(
        Q(production_order=None, pk__in=user.project_chats.values("pk"))
        | Q(pk__in=order_chats.values("chat_id")),
    )
