from datetime import date

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from custom_user.models import Employment, UserAvatar

from .forms import MAX_FILES, MAX_FILE_SIZE
from .models import Attachment, Chat, Message
from .views import PAGE_SIZE


class ProjectChatTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.creator = users.create_user(username="creator")
        cls.member = users.create_user(username="member")
        cls.outsider = users.create_user(username="outsider")
        cls.inactive = users.create_user(username="inactive", is_active=False)
        for user in (cls.creator, cls.member, cls.outsider):
            Employment.objects.create(user=user, hire_date=date(2026, 1, 1))

    def setUp(self):
        self.client.force_login(self.creator)

    def url(self, name, *args):
        return reverse(f"project_chats:{name}", args=args)

    def create_chat(self):
        response = self.client.post(self.url("create"), {
            "title": "Поставка",
            "members": [self.member.pk],
        })
        chat = Chat.objects.get()
        self.assertRedirects(response, self.url("detail", chat.pk))
        return chat

    def test_chat_creation_and_adding_members(self):
        self.assertContains(self.client.get(self.url("index")), "Новый чат")
        response = self.client.post(self.url("create"), {"title": "Поставка", "members": [self.inactive.pk]})
        errors = response.context["chat_form"].errors.as_data()
        self.assertEqual(errors["members"][0].code, "invalid_choice")
        self.assertFalse(Chat.objects.exists())

        chat = self.create_chat()
        self.assertCountEqual(chat.members.all(), [self.creator, self.member])
        index = self.client.get(self.url("index"))
        self.assertContains(index, self.url("detail", chat.pk))
        self.assertContains(index, "Выберите чат")
        self.assertNotContains(index, 'id="chat-history"')
        self.assertContains(self.client.get(self.url("members", chat.pk)), "Добавить участников")

        self.client.force_login(self.member)
        self.assertEqual(self.client.post(self.url("members", chat.pk), {"members": [self.outsider.pk]}).status_code, 403)
        self.assertFalse(chat.members.filter(pk=self.outsider.pk).exists())

        self.client.force_login(self.creator)
        self.assertRedirects(
            self.client.post(self.url("members", chat.pk), {"members": [self.outsider.pk]}),
            self.url("members", chat.pk),
        )
        self.client.force_login(self.outsider)
        self.assertContains(self.client.get(self.url("detail", chat.pk)), "Поставка")

    def test_private_history_and_attachment_download(self):
        chat = self.create_chat()
        detail = self.url("detail", chat.pk)
        feed = self.url("feed", chat.pk)
        self.assertRedirects(self.client.post(detail, {
            "files": [
                SimpleUploadedFile("смета.txt", b"estimate"),
                SimpleUploadedFile("document.html", b"<p>test</p>", content_type="text/html"),
            ],
        }), detail)
        self.assertRedirects(self.client.post(detail, {"body": "Новая версия"}), detail)
        self.assertEqual(Message.objects.count(), 2)
        self.assertEqual(Attachment.objects.count(), 2)
        download = self.url("download", Attachment.objects.get(filename="document.html").pk)

        self.client.force_login(self.member)
        self.assertContains(self.client.get(feed), "Новая версия")
        self.assertContains(self.client.get(detail), "смета.txt")
        response = self.client.get(download)
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="document.html"')
        self.assertEqual(b"".join(response.streaming_content), b"<p>test</p>")

        self.client.force_login(self.outsider)
        for url in (detail, feed, download, self.url("members", chat.pk)):
            self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(detail, {"body": "Скрытый чат"}).status_code, 404)
        self.assertNotContains(self.client.get(self.url("index")), "Поставка")
        self.client.logout()
        self.assertRedirects(self.client.get(download), f"{reverse('login')}?next={download}")

    def test_invalid_upload_does_not_save_a_message(self):
        detail = self.url("detail", self.create_chat().pk)
        response = self.client.post(detail, {"body": " "})
        self.assertContains(response, "Напишите сообщение или прикрепите файл.")
        response = self.client.post(detail, {
            "body": "Проверка",
            "files": [SimpleUploadedFile(f"file{number}.txt", b"a") for number in range(MAX_FILES + 1)],
        })
        self.assertContains(response, f"К сообщению можно прикрепить до {MAX_FILES} файлов.")
        response = self.client.post(detail, {
            "body": "Проверка",
            "files": SimpleUploadedFile("large.txt", b"a" * (MAX_FILE_SIZE + 1)),
        })
        self.assertContains(response, "превышает 10 МБ.")
        self.assertFalse(Message.objects.exists())
        self.assertFalse(Attachment.objects.exists())

    def test_async_send_returns_updated_feed_and_inline_validation(self):
        chat = self.create_chat()
        detail = self.url("detail", chat.pk)
        unread_url = self.url("unread")
        headers = {"Accept": "application/json"}
        invalid = self.client.post(detail, {"body": " "}, headers=headers)
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json()["errors"], ["Напишите сообщение или прикрепите файл."])
        self.assertFalse(chat.messages.exists())

        sent = self.client.post(detail, {
            "body": "Новый текст <b>",
            "files": SimpleUploadedFile("смета.txt", b"estimate"),
        }, headers=headers)
        self.assertEqual(sent.status_code, 201)
        self.assertNotIn("Location", sent)
        feed = sent.json()["feed"]
        self.assertIn("Новый текст &lt;b&gt;", feed)
        self.assertIn("смета.txt", feed)
        self.assertIn("chat-message-own", feed)
        self.assertEqual(chat.messages.count(), 1)
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(unread_url).json()["total"], 1)
        self.assertContains(self.client.get(detail), "Новый текст &lt;b&gt;")

    def test_member_avatars_are_only_visible_to_the_chat(self):
        chat = self.create_chat()
        UserAvatar.objects.create(user=self.creator, image=b"avatar")
        UserAvatar.objects.create(user=self.outsider, image=b"other avatar")
        avatar_url = self.url("member_avatar", chat.pk, self.creator.pk)
        members_url = self.url("members", chat.pk)

        self.client.force_login(self.member)
        self.assertContains(self.client.get(members_url), avatar_url)
        self.assertNotContains(self.client.get(members_url), self.url("member_avatar", chat.pk, self.member.pk))
        avatar = self.client.get(avatar_url)
        self.assertEqual(avatar.status_code, 200)
        self.assertEqual(avatar["Content-Type"], "image/jpeg")
        self.assertEqual(avatar.content, b"avatar")
        self.assertEqual(self.client.get(self.url("member_avatar", chat.pk, self.outsider.pk)).status_code, 404)

        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(avatar_url).status_code, 404)

    def test_history_paginates_without_repeating_messages(self):
        chat = self.create_chat()
        Message.objects.bulk_create([
            Message(chat=chat, author=self.creator, body=f"Сообщение {number:03}")
            for number in range(PAGE_SIZE + 1)
        ])
        detail = self.url("detail", chat.pk)
        latest = self.client.get(detail)
        self.assertContains(latest, f"Сообщение {PAGE_SIZE:03}")
        self.assertNotContains(latest, "Сообщение 000")
        older = self.client.get(detail, {"before": latest.context["older_before"]})
        self.assertContains(older, "Сообщение 000")
        self.assertNotContains(older, "Сообщение 001")

    def test_profile_count_and_reading_only_the_displayed_messages(self):
        first_chat = self.create_chat()
        second_chat = Chat.objects.create(title="Второй чат", creator=self.creator)
        second_chat.members.add(self.creator, self.member)
        private_chat = Chat.objects.create(title="Закрытый чат", creator=self.outsider)
        private_chat.members.add(self.outsider)
        private_chat.messages.create(author=self.outsider, body="Личное сообщение")

        first = first_chat.messages.create(author=self.creator, body="Первое")
        first_chat.messages.create(author=self.member, body="Моё")
        second = first_chat.messages.create(author=self.creator, body="Второе")
        other_chat_message = second_chat.messages.create(author=self.creator, body="Запрос")
        read_url = self.url("read", first_chat.pk)
        unread_url = self.url("unread")

        self.client.force_login(self.member)
        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, "<span>Сообщения</span>", html=True)
        badge = ('<span class="profile-menu-unread-count" id="profile-menu-unread-count"'
                 f' aria-hidden="true" data-unread-url="{unread_url}"')
        self.assertContains(dashboard, f'{badge}>3</span>', html=True)
        self.assertContains(dashboard, 'id="profile-unread-indicator" aria-hidden="true"></span>')
        self.assertContains(dashboard, "Непрочитанных сообщений: 3")
        self.assertNotContains(dashboard, "Чаты проекта")
        self.assertEqual(self.client.get(unread_url).json(), {
            "total": 3, "chats": {str(first_chat.pk): 2, str(second_chat.pk): 1},
        })
        index = self.client.get(self.url("index"))
        for chat, count in ((first_chat, 2), (second_chat, 1)):
            self.assertContains(index, self.url("detail", chat.pk))
            self.assertContains(index, (
                f'<span class="chat-list-unread" data-chat-unread="{chat.pk}">'
                '<span class="visually-hidden">Непрочитанных сообщений: </span>'
                f'<span data-chat-count>{count}</span></span>'
            ), html=True)
        self.assertNotContains(index, 'id="chat-history"')
        self.assertNotContains(index, "Закрытый чат")
        self.assertEqual(self.client.get(unread_url).json()["total"], 3)
        self.assertEqual(self.client.get(read_url).status_code, 405)
        self.assertEqual(self.client.post(read_url, {"message_id": other_chat_message.pk}).status_code, 400)

        self.assertEqual(self.client.post(read_url, {"message_id": first.pk}).status_code, 204)
        self.assertEqual(self.client.get(unread_url).json()["total"], 2)
        self.assertEqual(self.client.post(read_url, {"message_id": second.pk}).status_code, 204)
        self.assertEqual(self.client.post(read_url, {"message_id": first.pk}).status_code, 204)
        self.assertEqual(self.client.get(unread_url).json(), {
            "total": 1, "chats": {str(second_chat.pk): 1},
        })
        self.assertContains(self.client.get(self.url("index")), "Выберите чат")

        self.client.force_login(self.outsider)
        self.assertEqual(self.client.post(read_url, {"message_id": first.pk}).status_code, 404)
        self.assertEqual(self.client.get(unread_url).json()["total"], 0)
        self.assertContains(self.client.get(reverse("dashboard")), f'{badge} hidden>0</span>', html=True)

    def test_chat_list_previews_up_to_five_members(self):
        chat = self.create_chat()
        users = get_user_model().objects
        teammates = [users.create_user(username=f"teammate-{index}") for index in range(1, 6)]
        chat.members.add(*teammates[:3])

        at_limit = self.client.get(self.url("index"))
        self.assertContains(at_limit, 'class="chat-list-member"', count=5)
        self.assertNotContains(at_limit, "chat-list-more")

        chat.members.add(*teammates[3:])
        over_limit = self.client.get(self.url("index"))
        self.assertContains(over_limit, 'class="chat-list-member"', count=5)
        self.assertContains(over_limit, "+2</span>")
        self.assertNotContains(over_limit, "teammate-5")
        self.assertContains(self.client.get(self.url("members", chat.pk)), "teammate-5")

    def test_members_added_to_existing_chat_only_receive_new_notifications(self):
        chat = self.create_chat()
        chat.messages.create(author=self.creator, body="История")
        self.client.post(self.url("members", chat.pk), {"members": [self.outsider.pk]})
        self.client.force_login(self.outsider)

        unread_url = self.url("unread")
        self.assertEqual(self.client.get(unread_url).json()["total"], 0)
        chat.messages.create(author=self.creator, body="Новое сообщение")
        self.assertEqual(self.client.get(unread_url).json()["total"], 1)
