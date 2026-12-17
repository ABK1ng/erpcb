"""Связь с мессенджером и актуальный состав производственной переписки."""
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.db.models import F, Q

from equipment.permissions import DESIGNER, ROLE_MARKERS
from orders.models import ProductionOrder
from project_chats.models import Chat

from .access import OrderAccess, _CHAT_LEADERS, active_employments
from .common import concurrency_errors


def participants(order):
    equipment_roles = ROLE_MARKERS.keys() & (_CHAT_LEADERS | {DESIGNER})
    permissions = Q(
        positions__group__permissions__content_type__app_label='equipment',
        positions__group__permissions__content_type__model='equipment',
        positions__group__permissions__codename__in=[ROLE_MARKERS[role] for role in equipment_roles],
    ) | Q(
        positions__group__permissions__content_type__app_label='orders',
        positions__group__permissions__content_type__model='productionorder',
        positions__group__permissions__codename__in=('order_role_storekeeper', 'order_role_inspector'),
    )
    candidates = active_employments().filter(
        permissions | Q(user_id__in=order.members.filter(left_at=None).values('user_id')),
    ).values_list('user_id', flat=True).distinct()
    ids = [pk for pk in candidates if OrderAccess(pk).can_view(order.pk, 'chat')]
    return get_user_model().objects.filter(pk__in=ids)


def sync_order_chat_members(order):
    # Список в Chat служит снимком. Выдача доступа и отображение состава используют OrderAccess.
    if order.chat_id:
        order.chat.members.set(participants(order))


def lock_chat_order(orders):
    # Запись без смены редакции сериализует отправку, отгрузку и восстановление также в SQLite.
    models.QuerySet.update(orders, chat_id=F('chat_id'))
    return orders.select_for_update().get()


@concurrency_errors
@transaction.atomic
def ensure_order_chat(order_id):
    orders = ProductionOrder.objects.filter(pk=order_id)
    order = lock_chat_order(orders)
    if order.chat_id is None:
        chat = Chat.objects.create(
            title=f'Заказ №{order.warehouse_order.number} — {order.equipment_name}',
        )
        models.QuerySet.update(orders, chat_id=chat.pk)
        order.chat = chat
    sync_order_chat_members(order)
    return order.chat
