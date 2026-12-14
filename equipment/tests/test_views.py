from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection, transaction
from django.db.models import ProtectedError
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from custom_user.models import Position
from equipment.models import Equipment, EquipmentCategory, EquipmentChangeLog, EquipmentVersion, ProductionArea
from equipment.permissions import CHIEF_DESIGNER, CREATE_TEMPLATES, DESIGNER, ROLE_NAMES, VIEW_TEMPLATES
from equipment.services.copying import copy_equipment
from equipment.services.equipment import create_equipment, update_equipment
from equipment.services.exceptions import EquipmentServiceError
from equipment.services.operations import add_operation
from equipment.services.parts import add_part

from .access_fixtures import create_position, hire


Status = EquipmentVersion.Status


class EquipmentViewsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = {}
        for role in ROLE_NAMES:
            user = get_user_model().objects.create_user(username=role, first_name=ROLE_NAMES[role])
            hire(user, create_position(role))
            cls.users[role] = user
        cls.designer = cls.users[DESIGNER]
        cls.chief = cls.users[CHIEF_DESIGNER]
        cls.other = get_user_model().objects.create_user(username='operator', is_staff=True)
        hire(cls.other, Position.objects.create(name='Оператор'))
        cls.other.user_permissions.add(*Permission.objects.filter(
            content_type__app_label='equipment', codename__in=(VIEW_TEMPLATES, CREATE_TEMPLATES),
        ))
        cls.category = EquipmentCategory.objects.create(name='Упаковка')
        cls.other_category = EquipmentCategory.objects.create(name='Конвейеры')
        cls.inactive_category = EquipmentCategory.objects.create(name='Старая категория', is_active=False)
        cls.packer = Equipment.objects.create(
            name='Упаковщик АФ-300 (Бета)', category=cls.category, created_by=cls.designer,
            responsible_designer=cls.designer,
        )
        cls.archive_only = Equipment.objects.create(
            name='Снятый конвейер', category=cls.other_category, created_by=cls.chief,
        )
        cls.conveyor = Equipment.objects.create(
            name='Конвейер Б-100', category=cls.other_category, created_by=cls.chief,
        )
        cls.history_only = Equipment.objects.create(
            name='Историческая запись', category=cls.category, created_by=cls.designer,
        )
        cls.approved = cls.version(cls.packer, '1.1', Status.APPROVED)
        cls.version(cls.packer, '1.2', Status.DRAFT)
        cls.pending = cls.version(cls.packer, '1.3', Status.PENDING)
        cls.latest_draft = cls.version(cls.packer, '1.4', Status.DRAFT)
        cls.archived = cls.version(cls.archive_only, '1.0', Status.ARCHIVED)
        cls.conveyor_draft = cls.version(cls.conveyor, '1.0', Status.DRAFT)

    @classmethod
    def version(cls, equipment, number, status):
        return EquipmentVersion.objects.create(
            equipment=equipment, number=number, status=status, created_by=cls.designer,
        )

    def setUp(self):
        self.client.force_login(self.designer)
        self.catalog_url = reverse('equipment:catalog')

    def detail_url(self, equipment=None):
        return reverse('equipment:detail', args=[(equipment or self.packer).pk])

    def creation_data(self, **changes):
        return {'name': 'Новая модель', 'category': self.category.pk, 'description': 'Описание',
                'notes': 'Примечание', **changes}

    def models_in(self, response):
        return {item.pk: item for item in response.context['page']}

    def test_all_equipment_roles_can_view_catalog_and_detail(self):
        for role, user in self.users.items():
            with self.subTest(role=role):
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.catalog_url).status_code, 200)
                self.assertEqual(self.client.get(self.detail_url()).status_code, 200)

    def test_other_employee_cannot_view_or_post_even_with_personal_django_permissions(self):
        self.client.force_login(self.other)
        version_url = reverse('equipment:version_detail', args=[self.packer.pk, self.approved.pk])
        for url in (self.catalog_url, self.detail_url(), version_url, reverse('equipment:references')):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(self.catalog_url, self.creation_data()).status_code, 403)
        self.assertFalse(Equipment.objects.filter(name='Новая модель').exists())

    def test_anonymous_users_are_redirected_to_login(self):
        self.client.logout()
        self.assertRedirects(self.client.get(self.catalog_url), f'/accounts/login/?next={self.catalog_url}')

    def test_view_permission_does_not_allow_creation(self):
        position = Position.objects.get(name=ROLE_NAMES[DESIGNER])
        permission = Permission.objects.get(content_type__app_label='equipment', codename=CREATE_TEMPLATES)
        position.group.permissions.remove(permission)
        self.assertNotContains(self.client.get(self.catalog_url), 'Создать шаблон')
        self.assertContains(
            self.client.post(self.catalog_url, self.creation_data()), 'Доступ ограничен', status_code=403,
        )
        self.assertFalse(Equipment.objects.filter(name='Новая модель').exists())

    def test_sidebar_is_permission_and_namespace_aware(self):
        dashboard = self.client.get(reverse('dashboard'))
        self.assertContains(dashboard, f'class="nav-link" href="{self.catalog_url}"')
        self.assertContains(dashboard, f'href="{reverse("project_chats:index")}"')
        active = f'class="nav-link active" href="{self.catalog_url}"'
        self.assertContains(self.client.get(self.catalog_url), active)
        self.assertContains(self.client.get(self.detail_url()), active)
        self.client.force_login(self.other)
        dashboard = self.client.get(reverse('dashboard'))
        self.assertNotContains(dashboard, f'href="{self.catalog_url}"')
        self.assertNotContains(dashboard, '>Заказы<')
        admin = get_user_model().objects.create_superuser(username='catalog-admin')
        self.client.force_login(admin)
        warehouse_url = reverse('warehouse:index')
        warehouse = self.client.get(warehouse_url)
        self.assertContains(warehouse, f'class="nav-link active" href="{warehouse_url}"')
        self.assertNotContains(warehouse, active)
        chats = self.client.get(reverse('project_chats:index'))
        self.assertNotContains(chats, f'class="nav-link active" href="{warehouse_url}"')
        self.assertNotContains(chats, active)

        dashboard = self.client.get(reverse('dashboard'))
        sidebar = dashboard.content.decode().split('<nav class="sidebar-nav">', 1)[1].split('</nav>', 1)[0]
        labels = ('Общее', 'Главная', 'Склад', 'Главная склада', 'Остатки металла',
                  'Остатки товара', 'Движения', 'Инвентаризация', 'Заказы', 'Шаблоны оборудования')
        positions = [sidebar.index(f'>{label}<') for label in labels]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(sidebar.count('href="/equipment/"'), 1)
        self.assertNotIn('Список заказов', sidebar)

    def test_search_matches_cyrillic_case_insensitively_and_uses_literal_terms(self):
        response = self.client.get(self.catalog_url, {'q': 'упаковщик (бета)'})
        self.assertEqual(set(self.models_in(response)), {self.packer.pk})
        self.assertContains(self.client.get(self.catalog_url, {'q': '.*'}), 'Модели не найдены')

    def test_filters_category_and_status_together(self):
        response = self.client.get(self.catalog_url, {'category': self.category.pk, 'status': Status.PENDING})
        models = self.models_in(response)
        self.assertEqual(set(models), {self.packer.pk})
        self.assertEqual(models[self.packer.pk].display_version, self.pending)
        self.assertEqual(models[self.packer.pk].other_approved_version, self.approved)
        self.assertEqual(models[self.packer.pk].other_pending, 0)
        self.assertEqual(models[self.packer.pk].other_drafts, 2)

    def test_filter_responsible_designer(self):
        response = self.client.get(self.catalog_url, {'designer': self.designer.pk})
        self.assertEqual(set(self.models_in(response)), {self.packer.pk})

    def test_catalog_shows_one_card_and_prefers_approved_over_newer_drafts(self):
        response = self.client.get(self.catalog_url)
        models = self.models_in(response)
        self.assertEqual(set(models), {self.packer.pk, self.conveyor.pk})
        self.assertEqual(models[self.packer.pk].display_version, self.approved)
        self.assertEqual(models[self.conveyor.pk].display_version, self.conveyor_draft)
        self.assertContains(response, f'data-equipment-id="{self.packer.pk}"', count=1)
        self.assertContains(response, 'Другие черновики: 2')
        self.assertContains(response, 'На согласовании: 1')
        self.assertContains(response, 'Не назначен')
        self.assertEqual(response.context['stats'], {'models': 3, 'approved': 1, 'drafts': 3, 'pending': 1})

    def test_draft_filter_selects_latest_draft_and_preserves_global_totals(self):
        response = self.client.get(self.catalog_url, {'status': Status.DRAFT})
        item = self.models_in(response)[self.packer.pk]
        self.assertEqual(item.display_version, self.latest_draft)
        self.assertEqual(item.other_drafts, 1)
        self.assertEqual(response.context['stats']['models'], 3)

    def test_archive_and_historical_records_have_distinct_visibility(self):
        response = self.client.get(self.catalog_url, {'status': Status.ARCHIVED})
        models = self.models_in(response)
        self.assertEqual(set(models), {self.archive_only.pk})
        self.assertEqual(models[self.archive_only.pk].display_version, self.archived)
        self.assertNotContains(self.client.get(self.catalog_url), self.history_only.name)
        self.assertEqual(self.client.get(self.detail_url(self.history_only)).status_code, 404)
        self.assertContains(self.client.get(self.detail_url(self.archive_only)), 'Архивный')

    def test_pagination_preserves_sort_and_filter_parameters(self):
        for number in range(25):
            item = Equipment.objects.create(name=f'Модель {number:02}', category=self.category, created_by=self.chief)
            self.version(item, '1.0', Status.DRAFT)
        response = self.client.get(self.catalog_url, {'q': 'модель', 'sort': 'name_desc'})
        self.assertEqual(len(response.context['page']), 24)
        self.assertEqual(response.context['page'][0].name, 'Модель 24')
        self.assertContains(response, 'sort=name_desc&amp;page=2')
        last_page = self.client.get(self.catalog_url, {'q': 'модель', 'sort': 'name_desc', 'page': 2})
        self.assertEqual([item.name for item in last_page.context['page']], ['Модель 00'])
        partial = self.client.get(reverse('equipment:catalog_results'), {'q': 'модель', 'sort': 'name_desc', 'page': 2})
        self.assertEqual([item.name for item in partial.context['page']], ['Модель 00'])
        self.assertContains(partial, 'sort=name_desc&amp;page=1')

    def test_catalog_queries_do_not_increase_with_number_of_cards(self):
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.catalog_url)
        for number in range(5):
            item = Equipment.objects.create(name=f'Дополнение {number}', category=self.category, created_by=self.chief)
            self.version(item, '1.0', Status.DRAFT)
        with self.assertNumQueries(len(few)):
            self.client.get(self.catalog_url)

    def test_creation_defaults_to_designer_and_uses_lifecycle_service(self):
        page = self.client.get(self.catalog_url)
        self.assertEqual(page.context['create_form']['responsible_designer'].value(), self.designer.pk)
        response = self.client.post(self.catalog_url, self.creation_data())
        item = Equipment.objects.get(name='Новая модель')
        version = item.versions.get()
        self.assertEqual(item.responsible_designer, self.designer)
        self.assertEqual((version.number, version.status, version.revision), ('1.0', Status.DRAFT, 1))
        self.assertTrue(EquipmentChangeLog.objects.filter(equipment=item, action='create_equipment').exists())
        self.assertRedirects(response, self.detail_url(item))
        detail = self.client.get(self.detail_url(item))
        self.assertContains(detail, 'Примечание')
        self.assertEqual(detail.context['version'].description, 'Описание')

    def test_designer_can_explicitly_leave_unassigned(self):
        self.client.post(self.catalog_url, self.creation_data(responsible_designer=''))
        self.assertIsNone(Equipment.objects.get(name='Новая модель').responsible_designer_id)

    def test_unauthorized_assignment_is_rejected_and_authorized_assignment_succeeds(self):
        response = self.client.post(self.catalog_url, self.creation_data(responsible_designer=self.chief.pk))
        self.assertFormError(response.context['create_form'], 'responsible_designer',
                             'Выберите доступного для назначения сотрудника.')
        self.assertFalse(Equipment.objects.filter(name='Новая модель').exists())
        self.client.force_login(self.chief)
        response = self.client.post(self.catalog_url, self.creation_data(responsible_designer=self.designer.pk))
        item = Equipment.objects.get(name='Новая модель')
        self.assertRedirects(response, self.detail_url(item))
        self.assertEqual(item.responsible_designer, self.designer)

    def test_duplicate_and_inactive_category_are_form_errors(self):
        duplicate = self.client.post(self.catalog_url, self.creation_data(name=f' {self.packer.name} '))
        self.assertFormError(duplicate.context['create_form'], 'name',
                             'Оборудование с таким наименованием уже существует.')
        self.assertContains(duplicate, 'data-reopen')
        self.assertEqual(Equipment.objects.filter(name=self.packer.name).count(), 1)
        invalid = self.client.post(self.catalog_url, self.creation_data(category=self.inactive_category.pk))
        self.assertTrue(invalid.context['create_form'].errors['category'])

    def test_specific_version_page_checks_parent_and_is_read_only(self):
        url = reverse('equipment:version_detail', args=[self.packer.pk, self.latest_draft.pk])
        self.assertContains(self.client.get(self.catalog_url, {'status': Status.DRAFT}), f'href="{url}"')
        response = self.client.get(url)
        self.assertEqual(response.context['version'], self.latest_draft)
        self.assertContains(response, 'Версия 1.4')
        wrong_url = reverse('equipment:version_detail', args=[self.conveyor.pk, self.latest_draft.pk])
        self.assertEqual(self.client.get(wrong_url).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 405)

    def test_get_does_not_create_and_post_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.designer)
        self.assertEqual(client.get(self.catalog_url, self.creation_data()).status_code, 200)
        self.assertEqual(client.post(self.catalog_url, self.creation_data()).status_code, 403)
        self.assertFalse(Equipment.objects.filter(name='Новая модель').exists())

    def test_reference_page_requires_permission_and_lists_existing_data(self):
        url = reverse('equipment:references')
        self.assertNotContains(self.client.get(self.catalog_url), f'href="{url}"')
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.chief)
        self.assertContains(self.client.get(self.catalog_url), f'href="{url}"')
        response = self.client.get(url)
        self.assertContains(response, self.category.name)
        self.assertContains(response, 'Производственные участки')
        self.assertEqual(self.client.post(url).status_code, 405)

    def test_inline_category_creation_requires_permission_and_csrf(self):
        url = reverse('equipment:create_category')
        self.assertNotContains(self.client.get(self.catalog_url), 'Добавить категорию')
        self.assertEqual(self.client.post(url, {'name': 'Роботы'}).status_code, 403)
        self.client.force_login(self.chief)
        self.assertContains(self.client.get(self.catalog_url), 'Добавить категорию')
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.chief)
        self.assertEqual(csrf_client.post(url, {'name': 'Роботы'}).status_code, 403)
        response = self.client.post(url, {'name': ' Роботы ', 'description': 'Описание'})
        self.assertEqual(response.status_code, 201)
        category = EquipmentCategory.objects.get(name='Роботы')
        self.assertEqual(response.json(), {'id': category.pk, 'name': category.name, 'icon': ''})
        self.assertTrue(category.is_active)
        self.assertEqual(category.description, 'Описание')
        duplicate = self.client.post(url, {'name': 'Роботы'})
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn('name', duplicate.json()['errors'])

    def test_reference_category_edit_archive_and_restore_keep_existing_template(self):
        self.client.force_login(self.chief)
        refs = reverse('equipment:references')
        edit = reverse('equipment:reference_change', args=['categories', self.category.pk, 'edit'])
        archive = reverse('equipment:reference_change', args=['categories', self.category.pk, 'archive'])
        restore = reverse('equipment:reference_change', args=['categories', self.category.pk, 'restore'])
        self.assertContains(self.client.get(edit), 'Редактировать запись')
        self.assertRedirects(self.client.post(edit, {'name': 'Новая упаковка'}), refs)
        self.assertEqual(self.client.get(archive).status_code, 200)
        self.category.refresh_from_db()
        self.assertTrue(self.category.is_active)
        self.client.post(archive)
        self.category.refresh_from_db()
        self.assertFalse(self.category.is_active)
        self.assertNotContains(self.client.get(refs, {'activity': 'active'}), 'Новая упаковка')
        self.assertContains(self.client.get(refs, {'activity': 'archived'}), 'Новая упаковка')
        self.assertContains(self.client.get(self.detail_url()), 'Новая упаковка')
        self.assertFormError(
            self.client.post(self.catalog_url, self.creation_data()).context['create_form'],
            'category', 'Выберите корректный вариант. Вашего варианта нет среди допустимых значений.',
        )
        self.assertEqual(self.client.delete(archive).status_code, 405)
        with self.assertRaises(ProtectedError), transaction.atomic():
            self.category.delete()
        self.client.post(restore)
        self.category.refresh_from_db()
        self.assertTrue(self.category.is_active)

    def test_reference_areas_can_be_managed_and_codes_stay_immutable(self):
        self.client.force_login(self.chief)
        create = reverse('equipment:reference_create', args=['areas', 'create'])
        response = self.client.post(create, {'name': 'Контроль качества', 'code': 'quality-check'})
        self.assertEqual(response.status_code, 302)
        area = ProductionArea.objects.get(code='quality-check')
        edit = reverse('equipment:reference_change', args=['areas', area.pk, 'edit'])
        self.assertEqual(self.client.post(edit, {'name': 'ОТК', 'code': 'new-code'}).status_code, 302)
        area.refresh_from_db()
        self.assertEqual((area.name, area.code), ('ОТК', 'quality-check'))
        draft = self.latest_draft
        part = add_part(version_id=draft.pk, actor=self.chief, expected_revision=1, name='Деталь')
        operation = add_operation(version_id=draft.pk, actor=self.chief, expected_revision=2,
                                  part_id=part.pk, area_id=area.pk)
        for action, expected in [('archive', False), ('restore', True)]:
            url = reverse('equipment:reference_change', args=['areas', area.pk, action])
            self.assertEqual(self.client.post(url).status_code, 302)
            area.refresh_from_db()
            self.assertEqual((area.is_active, area.code), (expected, 'quality-check'))
            self.assertEqual(operation.area_id, area.pk)
            if action == 'archive':
                with self.assertRaises(EquipmentServiceError):
                    add_operation(version_id=draft.pk, actor=self.chief, expected_revision=3,
                                  part_id=part.pk, area_id=area.pk)
                with self.assertRaises(ProtectedError), transaction.atomic():
                    area.delete()

    def test_designer_choices_exclude_noncurrent_and_inherited_positions(self):
        designer_position = Position.objects.get(name=ROLE_NAMES[DESIGNER])
        inherited = Position.objects.create(name='Подчинённая должность', parent=designer_position)
        user_model = get_user_model()
        inherited_user = user_model.objects.create_user(username='inherited')
        hire(inherited_user, inherited)
        inactive = user_model.objects.create_user(username='inactive')
        hire(inactive, designer_position)
        user_model.objects.filter(pk=inactive.pk).update(is_active=False)
        terminated = user_model.objects.create_superuser(username='terminated')
        employment = hire(terminated, designer_position)
        employment.termination_date = timezone.localdate()
        employment.save(update_fields=['termination_date'])
        combined = user_model.objects.create_user(username='combined')
        hire(combined, designer_position, Position.objects.get(name=ROLE_NAMES[CHIEF_DESIGNER]))

        self.client.force_login(self.chief)
        for response, form_name in [(self.client.get(self.catalog_url), 'create_form'),
                                    (self.client.get(self.detail_url()), 'designer_form')]:
            candidates = response.context[form_name].fields['responsible_designer'].queryset
            self.assertEqual(set(candidates.values_list('pk', flat=True)), {self.designer.pk, combined.pk})
        self.client.force_login(combined)
        self.assertEqual(self.client.get(self.catalog_url).context['create_form']['responsible_designer'].value(),
                         combined.pk)

    def test_chief_cannot_assign_himself_without_direct_designer_role(self):
        self.client.force_login(self.chief)
        url = reverse('equipment:assign_designer', args=[self.packer.pk])
        response = self.client.post(url, {'responsible_designer': self.chief.pk})
        self.assertTrue(response.context['designer_form'].errors['responsible_designer'])
        operations = [
            lambda: create_equipment(name='Запрещённое назначение', category_id=self.category.pk,
                                     actor=self.chief, responsible_designer_id=self.chief.pk),
            lambda: copy_equipment(source_version_id=self.approved.pk, name='Запрещённая копия',
                                   actor=self.chief, responsible_designer_id=self.chief.pk),
            lambda: update_equipment(equipment_id=self.packer.pk, actor=self.chief,
                                     responsible_designer_id=self.chief.pk),
        ]
        for operation in operations:
            with self.assertRaisesMessage(EquipmentServiceError, 'должностью конструктора'):
                operation()
        self.packer.refresh_from_db()
        self.assertEqual(self.packer.responsible_designer_id, self.designer.pk)
        self.assertRedirects(self.client.post(url, {
            'responsible_designer': '', 'version_id': self.approved.pk, 'revision': self.approved.revision,
            'equipment_updated_at': self.packer.updated_at.isoformat(),
        }), self.detail_url())
        self.assertTrue(EquipmentChangeLog.objects.filter(equipment=self.packer, action='assign_designer').exists())

    def test_catalog_fragment_is_protected_and_preserves_combined_filters(self):
        url = reverse('equipment:catalog_results')
        params = {'q': 'упаковщик', 'category': self.category.pk, 'status': Status.DRAFT, 'designer': self.designer.pk}
        response = self.client.get(url, params)
        self.assertTemplateUsed(response, 'equipment/_catalog_results.html')
        self.assertTemplateNotUsed(response, 'base.html')
        self.assertEqual(set(self.models_in(response)), {self.packer.pk})
        self.assertContains(response, 'Найдено моделей: 1')
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url, params).status_code, 403)

    def test_erp_templates_have_no_links_to_admin_for_staff(self):
        root = get_user_model().objects.create_superuser(username='staff-nav-review')
        self.client.force_login(root)
        for name in ('dashboard', 'profile', 'equipment:catalog', 'equipment:references', 'warehouse:index',
                     'project_chats:index'):
            with self.subTest(name=name):
                self.assertNotContains(self.client.get(reverse(name)), 'href="/admin/')
        dashboard = self.client.get(reverse('dashboard')).content.decode()
        self.assertLess(dashboard.index('>Склад<'), dashboard.index('>Заказы<'))

    def test_existing_category_without_models_yields_no_results(self):
        new_category = EquipmentCategory.objects.create(name='Новая категория')
        no_results = self.client.get(self.catalog_url, {'category': new_category.pk})
        self.assertContains(no_results, 'Модели не найдены')


class EmptyEquipmentCatalogTests(TestCase):
    def test_empty_database(self):
        user = get_user_model().objects.create_superuser(username='empty-catalog-admin')
        self.client.force_login(user)
        response = self.client.get(reverse('equipment:catalog'))
        self.assertContains(response, 'Каталог пока пуст')
        self.assertEqual(response.context['stats'], {'models': 0, 'approved': 0, 'drafts': 0, 'pending': 0})
