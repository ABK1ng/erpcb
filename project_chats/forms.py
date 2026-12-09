from django import forms
from django.contrib.auth import get_user_model

from .models import Chat, Message

MAX_FILES = 5
MAX_FILE_SIZE = 10 * 1024 * 1024


class MembersForm(forms.Form):
    members = forms.ModelMultipleChoiceField(
        label="Участники",
        queryset=get_user_model().objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    def __init__(self, *args, user, chat=None, **kwargs):
        super().__init__(*args, **kwargs)
        users = get_user_model().objects.filter(is_active=True).exclude(pk=user.pk)
        if chat is not None:
            users = users.exclude(project_chats=chat)
        self.fields["members"].queryset = users.order_by("last_name", "first_name", "username")


class ChatForm(MembersForm):
    title = forms.CharField(
        label="Название чата",
        max_length=Chat._meta.get_field("title").max_length,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Например, Согласование поставки"}),
    )
    field_order = ("title", "members")


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class AttachmentField(forms.FileField):
    def clean(self, data, initial=None):
        if not data:
            return []
        if len(data) > MAX_FILES:
            raise forms.ValidationError(f"К сообщению можно прикрепить до {MAX_FILES} файлов.")
        files = []
        for upload in data:
            if upload.size > MAX_FILE_SIZE:
                raise forms.ValidationError(f"Файл «{upload.name}» превышает 10 МБ.")
            files.append(super().clean(upload, initial))
        return files


class MessageForm(forms.Form):
    body = forms.CharField(
        label="Сообщение",
        required=False,
        max_length=Message._meta.get_field("body").max_length,
        widget=forms.Textarea(attrs={
            "class": "form-control",
            "rows": 2,
            "enterkeyhint": "send",
            "placeholder": "Напишите сообщение",
        }),
    )
    files = AttachmentField(
        label="Прикрепить файлы",
        required=False,
        max_length=255,
        widget=MultipleFileInput(attrs={"class": "form-control", "aria-describedby": "chat-file-hint"}),
    )

    def clean(self):
        data = super().clean()
        if not self.errors and not (data.get("body") or data.get("files")):
            raise forms.ValidationError("Напишите сообщение или прикрепите файл.")
        return data
