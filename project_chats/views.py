from io import BytesIO

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Prefetch
from django.db.models.functions import Greatest, Now
from django.http import FileResponse, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from custom_user.models import UserAvatar
from custom_user.views import avatar_response
from orders.models import ProductionOrder
from orders.services.access import OrderAccess
from orders.services.chats import lock_chat_order, participants

from .access import visible_chats
from .forms import ChatForm, MembersForm, MessageForm
from .models import Attachment, Chat, ReadCursor
from .unread import mark_read, unread_counts

PAGE_SIZE = 50
MEMBER_PREVIEW_SIZE = 5


def _chat(request, chat_id):
    chats = visible_chats(request.user).select_related("production_order").only(
        "title", "creator_id", "production_order__status", "production_order__shipped_at",
    )
    return get_object_or_404(chats, pk=chat_id)


def _read_only(order):
    return order is not None and (order.status == ProductionOrder.Status.SHIPPED or order.shipped_at is not None)


def chat_page(request, **context):
    counts = unread_counts(request)
    members = get_user_model().objects.order_by("last_name", "first_name", "patronymic", "pk")
    chats = (
        visible_chats(request.user)
        .annotate(
            member_count=Count("members"),
            is_production=Exists(ProductionOrder.objects.filter(chat_id=OuterRef("pk"))),
        )
        .prefetch_related(Prefetch("members", queryset=members[:MEMBER_PREVIEW_SIZE], to_attr="preview_members"))
    )
    return render(request, "project_chats/index.html", {
        "chats": [
            (chat, counts.get(chat.pk, 0), chat.member_count - len(chat.preview_members))
            for chat in chats
        ],
        **context,
    })


def message_page(chat, before=None):
    messages = chat.messages.select_related("author").prefetch_related(
        Prefetch("attachments", queryset=Attachment.objects.defer("content")),
    ).order_by("-pk")
    if before is not None:
        messages = messages.filter(pk__lt=before)
    recent = list(messages[:PAGE_SIZE + 1])
    return {
        "chat": chat,
        "conversation": True,
        "read_only": _read_only(getattr(chat, "production_order", None)),
        "chat_messages": reversed(recent[:PAGE_SIZE]),
        "latest_id": recent[0].pk if recent else 0,
        "older_before": recent[PAGE_SIZE - 1].pk if len(recent) > PAGE_SIZE else None,
        "before": before,
    }


@login_required
@require_safe
@never_cache
def index(request):
    return chat_page(request)


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def create(request):
    form = ChatForm(request.POST if request.method == "POST" else None, user=request.user)
    if form.is_valid():
        with transaction.atomic():
            chat = Chat.objects.create(title=form.cleaned_data["title"], creator=request.user)
            chat.members.add(request.user, *form.cleaned_data["members"])
        return redirect("project_chats:detail", chat_id=chat.pk)
    return chat_page(request, chat_form=form)


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def detail(request, chat_id):
    chat = _chat(request, chat_id)
    order = getattr(chat, "production_order", None)
    form = MessageForm()
    before = None
    if request.method == "POST":
        if _read_only(order):
            raise PermissionDenied
        wants_json = request.get_preferred_type(["text/html", "application/json"]) == "application/json"
        form = MessageForm(request.POST, request.FILES)
        if form.is_valid():
            with transaction.atomic():
                if order is not None:
                    order = lock_chat_order(ProductionOrder.objects.filter(pk=order.pk))
                    if _read_only(order) or not OrderAccess.for_user(request.user).can_view(order.pk, "chat"):
                        raise PermissionDenied
                Chat.objects.filter(pk=chat.pk).update(updated_at=Greatest("updated_at", Now()))
                message = chat.messages.create(author=request.user, body=form.cleaned_data["body"])
                Attachment.objects.bulk_create([
                    Attachment(message=message, filename=upload.name, size=upload.size, content=upload.read())
                    for upload in form.cleaned_data["files"]
                ])
            if wants_json:
                feed_html = render_to_string("project_chats/_feed.html", message_page(chat), request=request)
                return JsonResponse({"feed": feed_html}, status=201)
            return redirect("project_chats:detail", chat_id=chat.pk)
        if wants_json:
            return JsonResponse({"errors": [error for errors in form.errors.values() for error in errors]}, status=400)
    else:
        raw_before = request.GET.get("before", "")
        if raw_before.isascii() and raw_before.isdecimal() and len(raw_before) <= 19:
            before = min(int(raw_before), 2**63 - 1)
    return chat_page(request, message_form=form, **message_page(chat, before))


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
@never_cache
def members(request, chat_id):
    chat = _chat(request, chat_id)
    order = getattr(chat, "production_order", None)
    can_add = order is None and request.user.pk == chat.creator_id
    form = None
    if can_add:
        form = MembersForm(request.POST if request.method == "POST" else None, user=request.user, chat=chat)
        if form.is_valid():
            new_members = form.cleaned_data["members"]
            with transaction.atomic():
                last_message = chat.messages.order_by("-pk").values_list("pk", flat=True).first() or 0
                chat.members.add(*new_members)
                ReadCursor.objects.bulk_create(
                    [ReadCursor(chat=chat, user=user, message_id=last_message) for user in new_members],
                    ignore_conflicts=True,
                )
            return redirect("project_chats:members", chat_id=chat.pk)
    elif request.method == "POST":
        raise PermissionDenied
    allowed_members = participants(order) if order is not None else chat.members.all()
    member_list = allowed_members.annotate(has_chat_avatar=Exists(UserAvatar.objects.filter(user_id=OuterRef("pk"))))
    return chat_page(request, chat=chat, member_list=member_list, members_form=form, show_members=True)


@login_required
@require_safe
@never_cache
def member_avatar(request, chat_id, user_id):
    chat = _chat(request, chat_id)
    order = getattr(chat, "production_order", None)
    allowed_members = participants(order) if order is not None else chat.members.all()
    member = get_object_or_404(allowed_members.only("pk"), pk=user_id)
    return avatar_response(member.pk)


@login_required
@require_safe
@never_cache
def feed(request, chat_id):
    chat = _chat(request, chat_id)
    return render(request, "project_chats/_feed.html", message_page(chat))


@login_required
@require_safe
@never_cache
def unread(request):
    counts = unread_counts(request)
    return JsonResponse({"total": sum(counts.values()), "chats": counts})


@login_required
@require_POST
@never_cache
def read(request, chat_id):
    chat = _chat(request, chat_id)
    raw_id = request.POST.get("message_id", "")
    if not (raw_id.isascii() and raw_id.isdecimal() and len(raw_id) <= 19):
        return HttpResponseBadRequest()
    message_id = int(raw_id)
    if not 0 < message_id < 2**63 or not chat.messages.filter(pk=message_id).exists():
        return HttpResponseBadRequest()
    mark_read(chat, request.user, message_id)
    return HttpResponse(status=204)


@login_required
@require_safe
@never_cache
def download(request, attachment_id):
    attachment = get_object_or_404(
        Attachment,
        pk=attachment_id,
        message__chat__in=visible_chats(request.user),
    )
    return FileResponse(
        BytesIO(attachment.content),
        as_attachment=True,
        filename=attachment.filename,
        content_type="application/octet-stream",
    )
