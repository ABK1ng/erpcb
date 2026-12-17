from importlib import import_module
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase
from django.urls import reverse

from equipment.permissions import CHIEF_DESIGNER, DESIGNER, MANAGING_DIRECTOR, PRODUCTION_HEAD, TECHNICAL_DIRECTOR
from equipment.tests.test_import_views import create_importer
from warehouse.models import MaterialGradeMatch, MaterialGradeMatchChange, MaterialMark, MaterialType


class GradeMatchDirectoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        seed = MaterialGradeMatch.objects.filter(source_key='08X18H10')
        MaterialGradeMatchChange.objects.filter(match__in=seed).delete()
        seed.delete()
        cls.chief, _ = create_importer(CHIEF_DESIGNER, 'grade-ui-chief')
        cls.source_type = MaterialType.objects.get(name='Нержавейка')
        cls.target = MaterialMark.objects.get(name='AISI 304')
        cls.alternative = MaterialMark.objects.get(name='AISI 316')

    def create(self, **fields):
        return self.client.post(reverse('warehouse:grade_match_create'), {
            'action': 'save', 'source_grade': '08Х18Н10', 'target_mark': self.target.pk,
            'source_type': self.source_type.pk, 'comment': 'Согласовано на производстве', **fields,
        })

    def test_create_search_edit_archive_restore_and_full_history(self):
        self.client.force_login(self.chief)
        self.assertEqual(self.create().status_code, 302)
        match = MaterialGradeMatch.objects.get()
        self.assertEqual(match.created_by, self.chief)
        self.assertIsNotNone(match.updated_at)
        list_url = reverse('warehouse:grade_matches')
        editor = reverse('warehouse:grade_match_edit', args=[match.pk])
        self.assertContains(self.client.get(list_url, {'q': '08X18H10', 'fragment': 1}), self.target.name)
        self.assertNotContains(self.client.get(list_url, {'activity': 'archived', 'fragment': 1}), self.target.name)
        self.assertEqual(self.client.post(editor, {
            'action': 'save', 'source_grade': match.source_grade, 'target_mark': self.alternative.pk,
        }).status_code, 302)
        self.assertEqual(self.client.post(editor, {'action': 'archive'}).status_code, 302)
        self.assertContains(self.client.get(list_url, {'activity': 'archived', 'fragment': 1}), self.alternative.name)
        self.assertEqual(self.client.post(editor, {'action': 'restore'}).status_code, 302)
        changes = list(MaterialGradeMatchChange.objects.values_list('action', flat=True))
        self.assertEqual(changes, ['restore', 'archive', 'edit', 'create'])
        edit = MaterialGradeMatchChange.objects.get(action='edit')
        self.assertEqual((edit.before['target_mark'], edit.after['target_mark']),
                         (self.target.name, self.alternative.name))

    def test_conflicting_active_normalized_marks_and_restore_are_rejected(self):
        self.client.force_login(self.chief)
        self.assertEqual(self.create().status_code, 302)
        first = MaterialGradeMatch.objects.get()
        response = self.create(source_grade='08X 18H10', target_mark=self.alternative.pk)
        self.assertContains(response, 'уже есть действующее соответствие', status_code=400)
        editor = reverse('warehouse:grade_match_edit', args=[first.pk])
        self.client.post(editor, {'action': 'archive'})
        self.assertEqual(self.create(source_grade='08X 18H10', target_mark=self.alternative.pk).status_code, 302)
        self.assertContains(self.client.post(editor, {'action': 'restore'}),
                            'уже есть действующее соответствие', status_code=400)
        self.assertEqual(MaterialGradeMatch.objects.filter(is_active=True).count(), 1)

    def test_superuser_and_direct_authorized_positions_can_manage(self):
        list_url = reverse('warehouse:grade_matches')
        for role in (MANAGING_DIRECTOR, TECHNICAL_DIRECTOR, CHIEF_DESIGNER, PRODUCTION_HEAD):
            user, _ = create_importer(role, role)
            self.client.force_login(user)
            self.assertEqual(self.client.get(list_url).status_code, 200)
        user, position = create_importer(DESIGNER, 'grade-ui-designer')
        user.groups.add(self.chief.employments.first().positions.first().group)
        self.client.force_login(user)
        self.assertEqual(self.create().status_code, 403)
        position.group.permissions.clear()
        self.assertEqual(self.client.get(list_url).status_code, 403)
        admin = get_user_model().objects.create_superuser(username='grade-ui-admin')
        self.client.force_login(admin)
        self.assertEqual(self.client.get(list_url).status_code, 200)


class InitialGradeMatchTests(TestCase):
    def run_seed(self):
        module = import_module('warehouse.migrations.0017_seed_aisi_304_grade_match')
        state = MigrationLoader(connection).project_state([('warehouse', '0016_material_grade_matches')])
        module.seed_aisi_304_grade_match(state.apps, SimpleNamespace(connection=connection))

    def test_initial_rule_is_audited_and_idempotent(self):
        rule = MaterialGradeMatch.objects.get()
        self.assertEqual((rule.source_grade, rule.source_key, rule.target_mark.name, rule.source_type.name),
                         ('08Х18Н10', '08X18H10', 'AISI 304', 'Нержавейка'))
        self.assertTrue(rule.is_active)
        change = rule.changes.get()
        self.assertEqual((change.action, change.after['target_mark']), ('create', 'AISI 304'))
        self.assertIsNone(change.actor_id)
        self.assertTrue(MaterialMark.objects.filter(name='AISI 316', material_type__name='Нержавейка').exists())
        self.run_seed()
        self.run_seed()
        self.assertEqual(MaterialGradeMatch.objects.count(), 1)
        self.assertEqual(MaterialGradeMatchChange.objects.count(), 1)

    def test_existing_active_and_archived_rules_keep_user_settings(self):
        MaterialGradeMatchChange.objects.all().delete()
        MaterialGradeMatch.objects.all().delete()
        target = MaterialMark.objects.get(name='AISI 316')
        user, _ = create_importer(CHIEF_DESIGNER, 'existing-grade-chief')
        archived = MaterialGradeMatch.objects.create(
            source_grade='08Х18Н10', target_mark=target, is_active=False, created_by=user,
        )
        current = MaterialGradeMatch.objects.create(
            source_grade='08X 18H10', target_mark=target, comment='Правило пользователя', created_by=user,
        )
        before = list(MaterialGradeMatch.objects.order_by('pk').values())
        self.run_seed()
        self.assertEqual(list(MaterialGradeMatch.objects.order_by('pk').values()), before)
        current.is_active = False
        current.save()
        self.run_seed()
        self.assertEqual(set(MaterialGradeMatch.objects.values_list('pk', 'is_active')),
                         {(archived.pk, False), (current.pk, False)})
        self.assertFalse(MaterialGradeMatchChange.objects.exists())
