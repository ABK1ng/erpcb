from datetime import date

from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.models import Group, Permission
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from .models import Employment, Position


class EmploymentAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("employee")
        cls.parent = Position.objects.create(name="Бухгалтер")
        cls.position = Position.objects.create(name="Главный бухгалтер", parent=cls.parent)
        cls.period = Employment.objects.create(user=cls.user, hire_date=date(2026, 1, 1))
        cls.period.positions.add(cls.position)

    def test_dismissal_and_rehire_preserve_history_and_manual_group(self):
        permission = Permission.objects.get(content_type__app_label="custom_user", codename="view_position")
        self.parent.group.permissions.add(permission)
        manual_group = Group.objects.create(name="Вручную")
        self.user.groups.add(manual_group)
        self.user.set_password("test-password")
        self.user.save(update_fields=["password"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.has_perm("custom_user.view_position"))
        self.assertIsNotNone(authenticate(username=self.user.username, password="test-password"))

        self.period.termination_date = date(2026, 4, 1)
        self.period.save(update_fields=["termination_date"])
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertEqual(list(self.user.groups.all()), [manual_group])
        self.assertIsNone(authenticate(username=self.user.username, password="test-password"))

        new_period = Employment.objects.create(user=self.user, hire_date=date(2026, 8, 1))
        new_period.positions.add(self.position, self.parent)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(self.user.employments.count(), 2)
        self.assertCountEqual(self.user.current_positions, [self.parent, self.position])
        self.assertCountEqual(self.user.groups.all(), [self.parent.group, self.position.group, manual_group])

    def test_reparent_updates_inherited_groups_and_reverse_clear_removes_them(self):
        new_parent = Position.objects.create(name="Руководитель")
        group_id = self.position.group_id
        self.position.parent = new_parent
        self.position.name = "Руководитель отдела"
        self.position.save()
        self.assertEqual(self.position.group_id, group_id)
        self.assertEqual(self.position.group.name, self.position.name)
        self.assertCountEqual(self.user.groups.all(), [new_parent.group, self.position.group])
        self.position.employments.clear()
        self.assertFalse(self.user.groups.exists())

    def test_database_rejects_second_open_period_and_inverted_dates(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Employment.objects.create(user=self.user, hire_date=date(2026, 2, 1))
        with self.assertRaises(IntegrityError), transaction.atomic():
            Employment.objects.create(
                user=self.user, hire_date=date(2026, 2, 1), termination_date=date(2026, 1, 31),
            )


class EmploymentAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("admin")
        cls.employee = users.create_user("employee", is_staff=True)
        cls.period = Employment.objects.create(user=cls.employee, hire_date=date(2026, 1, 1))

    def test_effective_permissions_link_and_view_access(self):
        position = Position.objects.create(name="Сотрудник")
        permission = Permission.objects.get(content_type__app_label="custom_user", codename="view_position")
        position.group.permissions.add(permission)
        self.period.positions.add(position)
        url = reverse("admin:custom_user_user_effective_permissions", args=[self.employee.pk])
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.admin)
        change_url = reverse("admin:custom_user_user_change", args=[self.employee.pk])
        self.assertContains(self.client.get(change_url), url)
        self.assertContains(self.client.get(url), "custom_user.view_position")

    def test_admin_inline_closes_and_creates_period_in_one_request(self):
        self.client.force_login(self.admin)
        url = reverse("admin:custom_user_user_change", args=[self.employee.pk])
        position = Position.objects.create(name="Сотрудник")
        response = self.client.post(url, {
            "username": self.employee.username,
            "is_staff": "on",
            "is_active": "on",
            "date_joined_0": "2026-01-01",
            "date_joined_1": "12:00:00",
            "employments-TOTAL_FORMS": "2",
            "employments-INITIAL_FORMS": "1",
            "employments-0-id": str(self.period.pk),
            "employments-0-user": str(self.employee.pk),
            "employments-0-hire_date": "2026-01-01",
            "employments-0-termination_date": "2026-04-01",
            "employments-1-user": str(self.employee.pk),
            "employments-1-hire_date": "2026-08-01",
            "employments-1-positions": str(position.pk),
            "_save": "1",
        })
        if response.status_code == 200:
            self.fail(str(response.context["adminform"].form.errors) + str(
                response.context["inline_admin_formsets"][0].formset.errors
            ))
        self.assertEqual(response.status_code, 302)
        self.period.refresh_from_db()
        self.assertEqual(self.period.termination_date, date(2026, 4, 1))
        self.assertEqual(self.employee.current_employment.hire_date, date(2026, 8, 1))
        self.assertEqual(list(self.employee.groups.all()), [position.group])
