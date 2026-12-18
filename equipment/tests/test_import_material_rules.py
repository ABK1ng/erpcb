from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from equipment.import_review import unknown_grade_groups
from equipment.models import EquipmentCategory, EquipmentVersion, ExcelImportSession, ProductionArea
from equipment.permissions import CHIEF_DESIGNER
from equipment.services.calculations import component_report, material_requirements, production_area_summary
from equipment.services.excel_import import PositionCorrection, analyze_excel, reanalyze_excel
from equipment.services.excel_import.matching import MaterialClassifier, describe_metal, material_label
from equipment.services.excel_import.preview import preview_reports
from equipment.services.excel_import.session import decode_analysis, reference_objects
from warehouse.models import (
    GoodsKind, GoodsMovement, GoodsNomenclature, GoodsPiece, MaterialGradeMatch, MaterialGradeMatchChange,
    MaterialMark, MaterialType, MetalKind, MetalMovement, MetalNomenclature, MetalPiece,
)
from warehouse.models.material_match import grade_key

from .test_excel_import import workbook
from .test_import_views import action, create_importer, start
from .test_repeat_excel_import import confirm, positions, published, reviewed, upload


STEEL_30 = 'Круг$d30 ГОСТ 2590-2006;08Х18Н10 ГОСТ 5949-2018$'
PROFILE_50 = 'Труба$d50х30х1,5 ГОСТ 8645-68;08Х18Н10 ГОСТ 13663-86$'
MIXED_GRADE_ROWS = (
    ('1', 'М-01', 'Пластина', 'Лазер', 'Лист$d4,0 ГОСТ 19903-2015;08X18Н10 ГОСТ 7350-77$', 100, 1),
    ('2', 'М-02', 'Вал', 'Лазер', STEEL_30, 200, 1),
    ('3', 'М-03', 'Ось', 'Лазер', STEEL_30.replace('d30', 'd25').replace('Н10', 'h 10'), 300, 1),
)


class MaterialSyntaxTests(SimpleTestCase):
    def test_grade_key_normalizes_mixed_alphabets_without_changing_the_source_text(self):
        encodings = ('08Х18Н10', '08X18H10', '08x18н10', '０８Х １８H\u00a0１０')
        self.assertEqual({grade_key(mark) for mark in encodings}, {'08X18H10'})
        self.assertNotEqual(grade_key('08Х18Н10Т'), grade_key('08Х18Н10'))

    def test_decimals_symbols_and_standards_for_all_warehouse_shapes(self):
        examples = (
            (STEEL_30, 'круг', ('30',)),
            (' КРУГ Ø 30,5 ГОСТ 2590 – 2006; 08X18H10 ГОСТ 5949-2018 $ ', 'круг', ('30.5',)),
            ('Лист$d2,25;08Х18Н10$', 'лист', ('2.25',)),
            ('Труба⌀20×2.5 08Х18Н10', 'труба', ('20', '2.5')),
            ('Труба$d40х30x2;08Х18Н10$', 'профиль', ('40', '30', '2')),
            ('Профиль 40*30×2 08Х18Н10', 'профиль', ('40', '30', '2')),
            ('Квадрат 12 мм 08Х18Н10', 'квадрат', ('12', '12')),
            ('Шестигранник 17 08Х18Н10', 'шестигранник', ('17',)),
            ('Уголок 40х4 08Х18Н10', 'уголок', ('40', '40', '4')),
        )
        for text, kind, sizes in examples:
            with self.subTest(text=text):
                result = describe_metal(text)
                self.assertEqual((result.kind, result.dimensions), (kind, tuple(map(Decimal, sizes))))
        result = describe_metal(STEEL_30)
        self.assertEqual((result.mark, result.rolling_standard, result.material_standard),
                         ('08Х18Н10', '2590-2006', '5949-2018'))
        self.assertEqual(describe_metal('Сталь 10 ГОСТ 1050-2013').dimensions, ())
        self.assertEqual(describe_metal('Круг ГОСТ 2590-2006;08Х18Н10').dimensions, ())

    def test_normalizes_warehouse_shapes_and_round_rod(self):
        examples = {
            'Круг$d30': 'Круг 30',
            'Квадрат$d16': 'Квадрат 16×16',
            'Лист$d4,0': 'Лист 4',
            'Уголок$d25х25х3': 'Уголок 25×25×3',
            'Труба$d80х40х2': 'Труба профильная 80×40×2',
            'Труба 53х1,5': 'Труба круглая 53×1,5',
            'Пруток 35,0 БрАЖ9-4': 'Круг 35 БрАЖ9-4',
            'Пруток 60,0 БрАЖ9-4': 'Круг 60 БрАЖ9-4',
            'Пруток ПКРНХ 65,0 БрАЖ9-4': 'Круг 65 БрАЖ9-4',
        }
        for source, expected in examples.items():
            with self.subTest(source=source):
                self.assertEqual(describe_metal(source).name, expected)
        rod = describe_metal('Пруток ПКРНХ 65,0 БрАЖ9-4 ГОСТ 1628-2019')
        self.assertEqual((rod.technical_designation, rod.material_standard), ('ПКРНХ', '1628-2019'))
        self.assertEqual(
            describe_metal(STEEL_30.rstrip('$') + ' ТУ 14-1-1234-99').standards,
            ('ГОСТ 2590-2006', 'ГОСТ 5949-2018', 'ТУ 14-1-1234-99'),
        )
        self.assertEqual(describe_metal('Круг').mark, '')
        self.assertEqual(describe_metal('Круг').dimensions, ())


class MaterialRuleImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Эти сценарии проверяют ручную настройку марки с пустым справочником.
        seed = MaterialGradeMatch.objects.filter(source_key=grade_key('08Х18Н10'))
        MaterialGradeMatchChange.objects.filter(match__in=seed).delete()
        seed.delete()
        cls.chief, _ = create_importer(CHIEF_DESIGNER, 'grade-chief')
        cls.designer, _ = create_importer(username='grade-designer')
        cls.category = EquipmentCategory.objects.create(name='Материалы для импорта')
        cls.stainless = MaterialType.objects.get(name='Нержавейка')
        cls.target = MaterialMark.objects.get(name='AISI 304')
        cls.round = MetalKind.objects.get(name='Круг')
        cls.metal = MetalNomenclature.objects.create(
            kind=cls.round, mark=cls.target, type=cls.stainless, diameter_mm=30,
        )
        cls.wrong_size = MetalNomenclature.objects.create(
            kind=cls.round, mark=cls.target, type=cls.stainless, diameter_mm=40,
        )

    def analyze(self, rows, **kwargs):
        return analyze_excel(workbook(rows), filename='demo.xlsx', actor=self.chief, **kwargs)

    def start(self, rows, name='Рама для испытаний', *, designer=None):
        response = start(self.client, self.category, rows=rows, name=name, designer=designer)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def test_grouped_grade_can_be_confirmed_and_applied_without_any_warehouse_size(self):
        MetalNomenclature.objects.filter(pk__in=(self.metal.pk, self.wrong_size.pk)).delete()
        rows = (*MIXED_GRADE_ROWS, ('4', 'М-04', 'Шток', 'Лазер', 'Круг 50 AISI 316', 200, 1))
        self.client.force_login(self.chief)
        state = self.start(rows)
        self.assertEqual(state['unknownGrades'], [
            {'key': '08X18H10', 'grade': '08X18Н10', 'count': 3, 'types': ['нержавейка']},
        ])
        self.assertEqual(state['stats']['unknown_marks'][1], 3)
        self.assertFalse(state['rows'][3]['unknownMark'])
        self.assertTrue(state['rows'][3]['unlinked'])
        page = self.client.get(state['url'])
        self.assertContains(page, 'Неизвестные марки материалов')
        self.assertContains(page, 'Сохранить соответствие')
        self.assertContains(page, 'AISI 304 (Нержавейка)')

        payload = {'source_key': '08X18H10', 'target_mark': self.target.pk, 'confirmed': 'true'}
        for changes, status in (
            ({'confirmed': ''}, 400), ({'target_mark': 999999}, 400), ({'source_key': 'ДРУГАЯ'}, 409),
        ):
            with self.subTest(changes=changes):
                result = action(self.client, state, 'save_grade_match', **{**payload, **changes})
                self.assertEqual(result.status_code, status, result.content)
        self.assertFalse(MaterialGradeMatch.objects.exists())

        with patch('equipment.import_views._prepare_analysis', side_effect=ValidationError('Сравнение недоступно.')):
            result = action(self.client, state, 'save_grade_match', **payload)
        self.assertEqual(result.status_code, 400)
        self.assertFalse(MaterialGradeMatch.objects.exists())
        self.assertFalse(MaterialGradeMatchChange.objects.exists())
        self.assertEqual(ExcelImportSession.objects.get().revision, state['revision'])

        result = action(self.client, state, 'save_grade_match', **payload)
        self.assertEqual(result.status_code, 200, result.content)
        updated = result.json()
        self.assertEqual(updated['revision'], state['revision'] + 1)
        self.assertEqual(updated['unknownGrades'], [])
        self.assertEqual(updated['stats']['unknown_marks'][1], 0)
        self.assertEqual([row['materialName'] for row in updated['rows']],
                         ['Лист 4 AISI 304', 'Круг 30 AISI 304', 'Круг 25 AISI 304', 'Круг 50 AISI 316'])
        self.assertTrue(all(row['unlinked'] for row in updated['rows']))
        self.assertTrue(all(row['confirmedGrade'] for row in updated['rows'][:3]))
        self.assertEqual({warning['code'] for warning in updated['warnings']}, {'unlinked_material'})
        self.assertEqual(action(self.client, state, 'save_grade_match', **payload).status_code, 409)
        self.assertEqual(MaterialGradeMatchChange.objects.count(), 1)
        self.assertEqual(MaterialGradeMatch.objects.get().source_type_id, self.stainless.pk)
        self.assertEqual(action(self.client, updated, 'confirm').status_code, 200)
        saved = list(EquipmentVersion.objects.get().parts.order_by('drawing_number'))
        self.assertEqual([item.excel_source['material'] for item in saved], [row[4] for row in rows])
        self.assertEqual([item.excel_source['material_requirements']['mark'] for item in saved[:3]],
                         ['08X18Н10', '08Х18Н10', '08Х18h 10'])
        self.assertEqual(saved[0].excel_source['material_requirements']['standards'],
                         ['ГОСТ 19903-2015', 'ГОСТ 7350-77'])

    def test_designer_can_review_unknown_mark_but_cannot_save_group_rule(self):
        self.client.force_login(self.designer)
        state = self.start(MIXED_GRADE_ROWS)
        self.assertEqual(state['unknownGrades'][0]['count'], 3)
        self.assertNotContains(self.client.get(state['url']), 'Сохранить соответствие')
        response = action(self.client, state, 'save_grade_match', source_key='08X18H10',
                          target_mark=self.target.pk, confirmed='true')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(MaterialGradeMatch.objects.exists())
        self.assertEqual(ExcelImportSession.objects.get().revision, state['revision'])

    def test_directory_rule_refreshes_saved_session_and_all_import_modes(self):
        MetalNomenclature.objects.filter(pk__in=(self.metal.pk, self.wrong_size.pk)).delete()
        self.client.force_login(self.chief)
        waiting = self.start(MIXED_GRADE_ROWS, 'Открытый импорт')
        response = self.client.post(reverse('warehouse:grade_match_create'), {
            'action': 'save', 'source_grade': '08X 18H10', 'target_mark': self.target.pk,
            'source_type': self.stainless.pk,
        })
        self.assertEqual(response.status_code, 302)
        restored = self.client.get(waiting['url']).context['state']
        self.assertEqual(restored['revision'], waiting['revision'] + 1)
        primary = self.start(MIXED_GRADE_ROWS, designer=self.designer)
        self.assertEqual(action(self.client, primary, 'confirm').status_code, 200)
        version = EquipmentVersion.objects.get()
        replacement = upload(self.client, version, rows=MIXED_GRADE_ROWS).json()
        self.assertEqual(confirm(self.client, replacement).status_code, 200)
        version.refresh_from_db()
        approved = published(version, self.chief)
        new_version = upload(self.client, approved, rows=MIXED_GRADE_ROWS, mode='new-version').json()
        for state in (restored, primary, replacement, new_version):
            with self.subTest(mode=state['target']):
                self.assertEqual(state['unknownGrades'], [])
                self.assertEqual([row['materialName'] for row in state['rows']],
                                 ['Лист 4 AISI 304', 'Круг 30 AISI 304', 'Круг 25 AISI 304'])
                self.assertTrue(all(row['unlinked'] and not row['unknownMark'] for row in state['rows']))
        self.assertEqual(confirm(self.client, new_version, checked=False).status_code, 200)

    def test_purchased_leaf_without_quantity_blocks_and_articled_leaf_uses_pieces(self):
        rows = (('1', 'A-901', '', '', '', '', 2), ('2', '', 'A-902', '', '', '', ''))
        result = self.analyze(rows)
        self.assertEqual([(item.kind, item.unit, item.quantity) for item in result.positions],
                         [('purchased', 'pcs', Decimal(2)), ('purchased', 'pcs', None)])
        self.assertEqual([issue.code for issue in result.errors], ['invalid_quantity'])
        manual = self.analyze((('1', '', 'Прокладка', '', 'Резина', '', 3),))
        self.assertEqual(manual.positions[0].kind, 'manual')
        fastener = self.analyze((('1', '', 'Болт М10', '', 'Сталь 10', '', 3),))
        self.assertEqual(fastener.positions[0].kind, 'purchased')

    def test_cylinder_rework_grouping_and_independent_purchases_affected_once(self):
        rows = (
            ('1', 'A СБ', 'Рама', '', '', '', 2),
            ('1.1', '', 'Пневмоцилиндр AB12', '', '', '', 3),
            ('1.1.1', 'Чертёж штока', 'Шток', 'Слесарные работы', STEEL_30, '', 1),
            ('1.1.2', '', 'Фитинг отдельный', '', '', '', 2),
            ('1.1.3', '', 'Гильза', 'УДАЛИТЬ', '', '', 1),
            ('1.2', '', 'Входная группа', '', 'Сталь 10 ГОСТ 1050-2013', '', 1),
            ('1.2.1', '', 'Фитинг AB14', 'Пневматика', 'Сталь 10 ГОСТ 1050-2013', '', 1),
            ('1.2.2', '', 'Манометр AB15', 'Пневматика', '', '', 1),
            ('1.2.3', '', 'Фильтр', 'Покупная позиция', '', '', 1),
            ('1.3', 'Б СБ', 'Кронштейн пневмоцилиндра', '', '', '', 1),
            ('1.3.1', '', 'Косынка', 'Лазер', STEEL_30, 100, 1),
        )
        goods = GoodsNomenclature.objects.create(
            name='Пневмоцилиндр AB12', kind=GoodsKind.objects.get(name='Крепёж'),
        )
        result = self.analyze(rows)
        self.assertTrue(result.can_import, result.errors)
        positions = {item.number: item for item in result.positions}
        self.assertTrue(positions['1.1'].requires_rework)
        self.assertEqual(positions['1.3'].kind, 'assembly')
        self.assertEqual({item.source.number for item in result.purchased_descendants}, {'1.1.1', '1.1.3'})
        self.assertEqual(positions['1.1.2'].parent, '1.1')
        self.assertEqual(positions['1.2.1'].kind, 'purchased')
        self.assertEqual(positions['1.2.1'].operations, ())
        self.assertEqual([description for _, description in positions['1.2'].operations], ['Сборка пневматики'])
        self.client.force_login(self.chief)
        response = action(self.client, self.start(rows), 'confirm')
        self.assertEqual(response.status_code, 200, response.content)
        version = EquipmentVersion.objects.get()
        purchases = component_report(version_id=version.pk, actor=self.chief)
        self.assertEqual(purchases.requirements[0].nomenclature_id, goods.pk)
        self.assertEqual(purchases.requirements[0].quantity, 6)
        areas = {item.area_id: item for item in production_area_summary(version_id=version.pk, actor=self.chief)}
        fitting = areas[ProductionArea.objects.get(code='fitting').pk]
        self.assertEqual((fitting.operation_count, fitting.total_operation_executions), (2, 8))
        self.assertEqual(version.parts.count(), 1)

    def test_manual_move_preserves_child_of_marked_parent_and_cylinder_additions_need_no_fake_work(self):
        rows = (
            ('1', '', 'Отмеченный узел', 'УДАЛИТЬ', '', '', 2),
            ('1.1', '', 'Шланг отдельный', '', '', '', 3),
            ('2', '', 'Пневмоцилиндр А12', '', '', '', 1),
            ('2.1', '', 'Фитинг B14', '', '', '', 2),
        )
        result = self.analyze(rows)
        self.assertEqual({item.number for item in result.positions}, {'1.1', '2', '2.1'})
        cylinder = next(item for item in result.positions if item.number == '2')
        self.assertTrue(cylinder.purchase_group)
        self.assertFalse(cylinder.requires_rework)
        self.assertEqual(cylinder.operations, ())
        self.assertIn('deleted_parent', {item.code for item in result.errors})
        fixed = reanalyze_excel(result, actor=self.chief, corrections=(
            PositionCorrection(3, parent_row=0), PositionCorrection(5, parent_row=0),
        ))
        self.assertTrue(fixed.can_import, fixed.errors)
        self.assertEqual({item.number for item in fixed.positions}, {'1.1', '2', '2.1'})

        self.client.force_login(self.chief)
        state = self.start(rows[2:], 'Покупной цилиндр с фитингом')
        self.assertEqual(action(self.client, state, 'confirm').status_code, 200)
        version = EquipmentVersion.objects.get()
        wrapper = version.assembly_units.get()
        self.assertEqual(set(wrapper.purchased_components.values_list('quantity', flat=True)), {1, 2})
        self.assertFalse(wrapper.operations.exists())

    def test_no_arbitrary_replacement_and_unlinked_norm_in_preview_and_draft(self):
        rows = (
            ('1', 'N СБ', 'Опора', '', '', '', 2),
            ('1.1', '', 'Вал', 'Лазер', STEEL_30, 350, 4),
        )
        self.client.force_login(self.designer)
        state = self.start(rows)
        self.assertEqual(state['stats']['unknown_marks'][1], 1)
        self.assertEqual(state['stats']['auto_links'][1], 0)
        self.assertEqual(state['stats']['recognized_materials'][1], 1)
        self.assertTrue(state['canImport'])
        saved = ExcelImportSession.objects.get()
        result = decode_analysis(saved.analysis, self.designer.pk)
        material, = preview_reports(result, reference_objects(result))['materials']
        self.assertFalse(material.linked)
        self.assertEqual(material.quantity, Decimal('2.8'))
        self.assertEqual(action(self.client, state, 'confirm').status_code, 200)
        version = EquipmentVersion.objects.get()
        part = version.parts.get()
        self.assertEqual(part.excel_source['material'], STEEL_30)
        self.assertEqual(part.excel_source['material_requirements']['mark'], '08Х18Н10')
        report = material_requirements(version_id=version.pk, actor=self.designer)
        self.assertEqual(report.unlinked_requirements, (('Круг 30 08Х18Н10', 'm', Decimal('2.8')),))
        self.assertEqual(state['rows'][1]['materialName'], 'Круг 30 08Х18Н10')
        self.assertEqual(state['rows'][1]['consumptionUnit'], 'м')

    def test_rules_format_unlinked_materials_and_legacy_card_without_reimport(self):
        texts = (STEEL_30, 'Труба 53х1,5-Тест-316 ГОСТ 11068-81',
                 'Пруток ПКРНХ 65,0 БрАЖ9-4 ГОСТ 1628-2019', 'Полиамид П-12Б-20 ТУ 6-05-898-73')
        rows = tuple((str(i), f'ВАЛ-{i}', f'Деталь {i}', 'Лазер', value, 100, 1)
                     for i, value in enumerate(texts, 1))
        self.client.force_login(self.chief)
        state = self.start(rows)
        self.assertEqual(action(self.client, state, 'confirm').status_code, 200)
        version = EquipmentVersion.objects.get()
        # Имитация старого импорта с исходной строкой без структурированного разбора.
        part = version.parts.get(name='Деталь 1')
        old_source = {**part.excel_source}
        old_source.pop('material_requirements')
        version.parts.filter(pk=part.pk).update(excel_source=old_source)

        MaterialGradeMatch.objects.create(source_grade='08Х18Н10', target_mark=self.target,
                                          source_type=self.stainless)
        response = self.client.post(reverse('warehouse:grade_match_create'), {
            'action': 'save', 'source_grade': 'Тест-316', 'target_mark': MaterialMark.objects.get(name='AISI 316').pk,
        })
        self.assertEqual(response.status_code, 302)
        inventory = MetalNomenclature.objects.filter(pk__in=(self.metal.pk, self.wrong_size.pk))
        inventory.delete()
        results = self.start(rows, 'Повторный анализ марок')['rows']
        expected = ['Круг 30 AISI 304', 'Труба круглая 53×1,5 AISI 316', 'Круг 65 БрАЖ9-4', 'П-12Б-20']
        self.assertEqual([item['materialName'] for item in results], expected)
        self.assertTrue(all(item['unlinked'] for item in results))
        self.assertEqual(results[2]['material']['material_type'], 'бронза')
        self.assertEqual(results[3]['material']['material_standard_code'], 'ТУ')
        page = self.client.get(reverse('equipment:version_detail', args=[version.equipment_id, version.pk]))
        for name in expected:
            self.assertContains(page, name)
        self.assertContains(page, 'Исходные сведения')
        self.assertContains(page, STEEL_30)
        self.assertContains(page, 'Настроить соответствие марки')
        warning = self.client.get(reverse('equipment:report_detail', args=[
            version.equipment_id, version.pk, 'warning', 'unlinked_material',
        ])).json()['html']
        self.assertIn('Круг 30 AISI 304', warning)
        self.assertIn('ТУ 6-05-898-73', warning)
        part.refresh_from_db()
        self.assertEqual(part.excel_source, old_source)
        report = material_requirements(version_id=version.pk, actor=self.chief)
        self.assertEqual({name for name, _, _ in report.unlinked_requirements}, set(expected))

    def test_remember_grade_applies_to_current_and_future_sessions_with_exact_geometry(self):
        rows = (
            ('1', '', 'Деталь 1', 'Лазер', STEEL_30, 100, 1),
            ('2', '', 'Деталь 2', 'Лазер', STEEL_30.replace('Х', 'X').replace('Н', 'H'), 150, 2),
            ('3', '', 'Деталь 3', 'Лазер', STEEL_30.replace('d30', 'd25'), 200, 1),
        )
        self.client.force_login(self.designer)
        state = self.start(rows)
        self.assertEqual(action(self.client, state, 'correct', row=2, metal_nomenclature_id=self.metal.pk,
                                remember_grade='true').status_code, 403)
        manual = action(self.client, state, 'correct', row=2, metal_nomenclature_id=self.metal.pk)
        self.assertEqual(manual.status_code, 200)
        self.assertFalse(MaterialGradeMatch.objects.exists())
        self.client.force_login(self.chief)
        state = self.start(rows)
        invalid = action(self.client, state, 'correct', row=2, metal_nomenclature_id=self.wrong_size.pk,
                         remember_grade='true')
        self.assertEqual(invalid.status_code, 400)
        self.assertFalse(MaterialGradeMatch.objects.exists())
        models = (GoodsNomenclature, GoodsPiece, GoodsMovement, MetalNomenclature, MetalPiece, MetalMovement)
        before = [list(model.objects.values()) for model in models]
        response = action(self.client, state, 'correct', row=2, metal_nomenclature_id=self.metal.pk,
                          remember_grade='true')
        self.assertEqual(response.status_code, 200, response.content)
        fixed = response.json()
        self.assertEqual([row['matchMethod'] for row in fixed['rows']], ['manual', 'alias', ''])
        self.assertEqual(fixed['stats']['grade_links'][1], 1)
        self.assertEqual(MaterialGradeMatchChange.objects.get().actor, self.chief)
        future = self.start(rows, 'Другой шаблон')
        self.assertEqual([row['matchMethod'] for row in future['rows']], ['alias', 'alias', ''])
        self.assertEqual(action(self.client, fixed, 'confirm').status_code, 200)
        self.assertEqual(before, [list(model.objects.values()) for model in models])
        version = EquipmentVersion.objects.get()
        self.assertEqual(version.parts.filter(metal_nomenclature=self.metal).count(), 2)

    def test_remember_grade_from_position_rolls_back_if_analysis_cannot_be_saved(self):
        self.client.force_login(self.chief)
        state = self.start((('1', '', 'Вал', 'Лазер', STEEL_30, 100, 1),))
        with patch('equipment.import_views._prepare_analysis', side_effect=ValidationError('Сравнение недоступно.')):
            response = action(self.client, state, 'correct', row=2, metal_nomenclature_id=self.metal.pk,
                              remember_grade='true')
        self.assertEqual(response.status_code, 409)
        self.assertFalse(MaterialGradeMatch.objects.exists())
        self.assertFalse(MaterialGradeMatchChange.objects.exists())
        summary = self.client.get(state['url'] + 'summary/', {'revision': state['revision']})
        self.assertEqual(summary.status_code, 200)

    def test_exact_type_and_dimensions_and_ambiguous_catalog(self):
        self.client.force_login(self.chief)
        scoped = self.client.post(reverse('warehouse:grade_match_create'), {
            'action': 'save', 'source_grade': '08Х18Н10', 'target_mark': self.target.pk,
            'source_type': self.stainless.pk,
        })
        self.assertEqual(scoped.status_code, 302)
        rows = (('1', '', 'Вал', 'Лазер', STEEL_30, 100, 1),)
        self.assertEqual(self.analyze(rows).positions[0].match_method, 'alias')
        different_context = (('1', '', 'Вал', 'Лазер', STEEL_30.replace(';', ';Бронза '), 100, 1),)
        self.assertIsNone(self.analyze(different_context).positions[0].nomenclature_id)
        known_context = (('1', '', 'Вал', 'Лазер', STEEL_30.replace(';', ';Нержавейка '), 100, 1),)
        self.assertEqual(self.analyze(known_context).positions[0].match_method, 'alias')
        mark = MaterialMark.objects.create(name='08Х18Н10', material_type=self.stainless)
        metal = MetalNomenclature.objects.create(kind=self.round, type=self.stainless, mark=mark, diameter_mm=30)
        first = self.analyze(rows).positions[0]
        self.assertEqual((first.nomenclature_id, first.match_method), (metal.pk, 'direct'))
        other_type = MaterialType.objects.get(name='Сталь')
        bad = MetalNomenclature.objects.create(kind=self.round, type=other_type, mark=mark, diameter_mm=30)
        self.assertNotEqual(self.analyze(rows).positions[0].nomenclature_id, bad.pk)
        duplicate_mark = MaterialMark.objects.create(name='08X18H10', material_type=self.stainless)
        MetalNomenclature.objects.create(kind=self.round, type=self.stainless, mark=duplicate_mark, diameter_mm=30)
        result = self.analyze(rows)
        self.assertEqual(result.positions[0].match_method, 'ambiguous')
        self.assertIsNone(result.positions[0].nomenclature_id)
        self.assertIn('ambiguous_material', {item.code for item in result.warnings})

    def test_grade_rule_edit_does_not_change_existing_templates_or_bypass_revision(self):
        self.client.force_login(self.chief)
        rows = (('1', '', 'Вал', 'Лазер', STEEL_30, 100, 1),)
        state = self.start(rows)
        self.client.post(reverse('warehouse:grade_match_create'), {
            'action': 'save', 'source_grade': '08Х18Н10', 'target_mark': self.target.pk,
        })
        changed = action(self.client, state, 'confirm')
        self.assertEqual(changed.status_code, 409)
        fixed = changed.json()['state']
        self.assertEqual(fixed['stats']['grade_links'][1], 1)
        self.assertEqual(action(self.client, fixed, 'confirm').status_code, 200)
        match = MaterialGradeMatch.objects.get()
        self.client.post(reverse('warehouse:grade_match_edit', args=[match.pk]), {'action': 'archive'})
        later = self.start(rows, 'Поздний шаблон')
        self.assertEqual(later['stats']['grade_links'][1], 0)
        self.assertEqual(EquipmentVersion.objects.get().parts.get().metal_nomenclature_id, self.metal.pk)


class SeededMaterialRuleImportTests(TestCase):
    rows = (*MIXED_GRADE_ROWS[:2], ('3', 'М-05', 'Профиль', 'Лазер', PROFILE_50, 300, 1))
    labels = ['Лист 4 AISI 304', 'Круг 30 AISI 304', 'Труба профильная 50×30×1,5 AISI 304']

    @classmethod
    def setUpTestData(cls):
        cls.chief, _ = create_importer(CHIEF_DESIGNER, 'seeded-grade-chief')
        cls.designer, _ = create_importer(username='seeded-grade-designer')
        cls.category = EquipmentCategory.objects.create(name='Материалы с начальным соответствием')

    def start_import(self):
        self.client.force_login(self.chief)
        response = start(self.client, self.category, rows=self.rows, designer=self.designer)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def test_initial_rule_in_primary_import_with_and_without_nomenclature(self):
        self.assertFalse(MetalNomenclature.objects.exists())
        self.assertFalse(MetalPiece.objects.exists())
        state = self.start_import()
        self.assertEqual([row['materialName'] for row in state['rows']], self.labels)
        self.assertEqual(state['unknownGrades'], [])
        self.assertTrue(all(row['unlinked'] for row in state['rows']))
        self.assertEqual(state['rows'][-1]['source']['material'], PROFILE_50)
        self.assertEqual(state['rows'][-1]['material']['mark'], '08Х18Н10')
        self.assertEqual(state['rows'][-1]['material']['standards'], ['ГОСТ 8645-68', 'ГОСТ 13663-86'])

        mark = MaterialMark.objects.get(name='AISI 304')
        profile = MetalNomenclature.objects.create(
            kind=MetalKind.objects.get(name='Профиль'), type=mark.material_type, mark=mark,
            width_mm=50, height_mm=30, thickness_mm=Decimal('1.5'),
        )
        state = action(self.client, state, 'reanalyze').json()
        self.assertEqual([row['materialName'] for row in state['rows']], self.labels)
        self.assertEqual([row['matchMethod'] for row in state['rows']], ['', '', 'alias'])
        self.assertTrue(all(row['unlinked'] for row in state['rows'][:2]))
        self.assertEqual(action(self.client, state, 'confirm').status_code, 200)
        self.assertEqual(EquipmentVersion.objects.get().parts.get(name='Профиль').metal_nomenclature_id, profile.pk)
        self.assertFalse(MetalPiece.objects.exists())

    def test_rule_renames_legacy_draft_and_preserves_version_source_and_comparison(self):
        rule = MaterialGradeMatch.objects.filter(source_key=grade_key('08Х18Н10'))
        rule.update(is_active=False)
        state = self.start_import()
        self.assertEqual(action(self.client, state, 'confirm').status_code, 200)
        version = EquipmentVersion.objects.get()
        part = version.parts.get(name='Профиль')
        old_source = part.excel_source
        self.assertEqual(old_source['material_requirements']['warehouse_mark'], '')
        rule.update(is_active=True)
        card = self.client.get(reverse('equipment:version_detail', args=[version.equipment_id, version.pk]))
        for label in self.labels:
            self.assertContains(card, label)
        self.assertContains(card, PROFILE_50)
        editor = self.client.get(reverse('equipment:position_editor',
                                         args=[version.equipment_id, version.pk, 'part', part.pk, 'edit']))
        self.assertContains(editor, self.labels[-1])
        self.assertContains(editor, PROFILE_50)
        report = material_requirements(version_id=version.pk, actor=self.chief)
        self.assertEqual({name for name, _, _ in report.unlinked_requirements}, set(self.labels))
        part.refresh_from_db()
        self.assertEqual(part.excel_source, old_source)

        latin = (*self.rows[:2], (*self.rows[-1][:4], PROFILE_50.replace('08Х18Н10', '08X18H10'), *self.rows[-1][5:]))
        replacement = upload(self.client, version, rows=latin)
        self.assertEqual(replacement.status_code, 201)
        self.assertTrue(all(row['status'] == 'unchanged'
                            for row in positions(reviewed(self.client, replacement.json())['html'])))
        self.assertEqual(confirm(self.client, replacement.json()).status_code, 200)
        version.refresh_from_db()
        approved = published(version, self.chief)
        historical_parts = list(approved.parts.values('pk', 'excel_source', 'material_snapshot', 'metal_nomenclature_id'))
        new_version = upload(self.client, approved, rows=self.rows, mode='new-version')
        self.assertEqual(new_version.status_code, 201)
        summary = reviewed(self.client, new_version.json())['html']
        self.assertTrue(all(row['status'] == 'unchanged' for row in positions(summary)))
        self.assertIn(self.labels[-1], summary)
        self.assertEqual(confirm(self.client, new_version.json(), checked=False).status_code, 200)
        published(approved.equipment.versions.get(number='1.1'), self.chief)
        approved.refresh_from_db()
        self.assertEqual(approved.status, EquipmentVersion.Status.ARCHIVED)
        archived_card = self.client.get(reverse('equipment:version_detail', args=[approved.equipment_id, approved.pk]))
        self.assertContains(archived_card, self.labels[-1])
        self.assertEqual(list(approved.parts.values('pk', 'excel_source', 'material_snapshot', 'metal_nomenclature_id')),
                         historical_parts)

    def test_real_af_300_02_materials_on_isolated_database(self):
        path = Path(settings.BASE_DIR) / 'import_samples' / 'AF-300-02_Otchet_dlya_proizvodstva.xlsm'
        if not path.is_file():
            self.skipTest('Локальный производственный отчёт АФ-300-02 недоступен.')
        with path.open('rb') as file:
            result = analyze_excel(file, filename=path.name, actor=self.chief)
        self.assertFalse(MetalNomenclature.objects.exists())
        self.assertFalse(MetalPiece.objects.exists())
        self.assertEqual(len(result.workbook.rows) - len(result.service_rows), 479)
        self.assertEqual(result.statistics['parts'], 291)
        self.assertEqual([(issue.code, issue.number) for issue in result.errors], [('manual_classification', '88')])
        converted = [item for item in result.positions if item.metal and item.metal.warehouse_mark == 'AISI 304']
        self.assertEqual(len(converted), 270)
        self.assertTrue(all(not item.unknown_mark and item.nomenclature_id is None for item in converted))
        self.assertEqual({item['grade']: item['count'] for item in unknown_grade_groups(result)},
                         {'БрАЖ9-4': 7, 'ПОМ-С': 4, '10': 3, 'П-12Б-20': 1})
        classifier = MaterialClassifier()
        labels, kinds, types = set(), set(), set()
        for row in result.workbook.rows:
            if not row.material:
                continue
            with self.subTest(material=row.material):
                metal = classifier.describe(row.material)
                label = material_label(row.material, metal)
                self.assertTrue(label)
                for token in ('$d', 'ГОСТ', 'ТУ ', 'ПКРНХ'):
                    self.assertNotIn(token, label)
                labels.add(label)
                if metal:
                    kinds.add(metal.kind)
                    types.add(metal.material_type)
        self.assertEqual(kinds - {''}, {'лист', 'круг', 'квадрат', 'профиль', 'труба', 'уголок'})
        self.assertEqual(types - {''}, {'нержавейка', 'сталь', 'алюминий', 'бронза', 'пластик'})
        self.assertTrue({'Круг 35 БрАЖ9-4', 'Круг 60 БрАЖ9-4', 'Круг 65 БрАЖ9-4',
                         'Труба круглая 53×1,5 AISI 304', 'Пластина 25 3414 1004',
                         'Смесь резиновая 3063', 'Без указания материала', 'Не определено',
                         *self.labels} <= labels)
