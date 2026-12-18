from datetime import date

from django.contrib.auth import get_user_model

from custom_user.models import Employment, Position


class WarehouseAccountMixin:
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.employee = get_user_model().objects.create_user('warehouse-operator', first_name='Кладовщик')
        employment = Employment.objects.create(user=cls.employee, hire_date=date(2026, 1, 1))
        employment.positions.add(Position.objects.get(name='Кладовщик'))
        cls.employee.refresh_from_db()

    def setUp(self):
        super().setUp()
        self.client.force_login(self.employee)
