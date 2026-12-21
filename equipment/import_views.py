from functools import wraps
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, transaction
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from warehouse.models import GoodsNomenclature, MaterialType, MetalNomenclature
from warehouse.services.material_matches import can_manage_grade_matches, remember_grade_match, require_grade_manager

from .access import equipment_access
from .import_forms import EquipmentImportForm, ImportCorrectionForm, ImportGradeMatchForm
from .import_review import review_data, unknown_grade_groups
from .models import EquipmentVersion, ExcelImportSession, ProductionArea
from .permissions import CREATE_TEMPLATES, VIEW_TEMPLATES
from .services.excel_import import PositionType, analyze_excel, create_draft_from_excel, reanalyze_excel
from .services.excel_import.comparison import FIELDS, STATUSES, compare_composition, comparison_fingerprint
from .services.excel_import.importer import import_into_version
from .services.excel_import.matching import MaterialClassifier, _Catalog
from .services.excel_import.parser import MAX_FILE_BYTES, normalized
from .services.excel_import.preview import preview_reports
from .services.excel_import.session import (
    active_sessions, decode_analysis, reference_objects, reference_snapshot, set_analysis, touch_session,
)
from .services.nomenclature import GOODS_RELATED, _search_nomenclature, nomenclature_label
from .services.validation import _lock_version
from .views import _equipment_version, _inline_category_form, _require_equipment_permissions


Mode = ExcelImportSession.Mode


def import_access(view):
    @wraps(view)
    @login_required
    @never_cache
    @_require_equipment_permissions()
    def checked(request, *args, **kwargs):
        try:
            return view(request, equipment_access(request), *args, **kwargs)
        except OperationalError as error:
            code = getattr(error.__cause__, 'sqlite_errorcode', 0) & 0xFF
            if connection.vendor != 'sqlite' or code not in (SQLITE_BUSY, SQLITE_LOCKED):
                raise
            return _error('База завершает другую запись. Повторите действие через несколько секунд.', 409)

    return checked


def _form(access, data=None, initial=None):
    return EquipmentImportForm(data, access=access, auto_id='create_%s', initial=initial)


def _stored_form(access, session, source):
    if source is not None:
        return None
    return _form(access, {key: '' if value is None else value for key, value in session.details.items()})


def _error(message, status=400, **extra):
    return JsonResponse({'message': message, **extra}, status=status)


def _invalid_form(form, status=400):
    return _error('Проверьте поля формы.', status, fields={
        field: [item['message'] for item in messages]
        for field, messages in form.errors.get_json_data().items()
    })


def _state(session, analysis, source=None):
    return {
        **review_data(analysis, session.references),
        'url': reverse('equipment:excel_import_session', args=[session.pk]),
        'revision': session.revision, 'filename': session.filename,
        'size': session.workbook_size, 'details': session.details,
        'target': _target_info(source, session.mode),
        'category': session.references['category'][1],
        'designer': session.references['designer'][1] if session.references['designer'] else 'Без ответственного',
        'areas': list(ProductionArea.objects.filter(is_active=True).values_list('pk', 'name')),
    }


def _target_info(source, mode):
    if source is None:
        return None
    return {
        'mode': mode, 'label': Mode(mode).label, 'name': source.equipment.name, 'number': source.number,
        'status': source.get_status_display(),
        'url': reverse('equipment:version_detail', args=[source.equipment_id, source.pk]),
    }


def _upload(file, actor, mode, source):
    if file.size > MAX_FILE_BYTES:
        return None, _error('Файл Excel превышает предел 8 МиБ.')
    analysis = analyze_excel(file, filename=file.name, actor=actor, mode=mode, version=source)
    if not analysis.workbook:
        return None, _error(analysis.errors[0].message)
    file.seek(0)
    return analysis, None


def _prepare_analysis(session, analysis, form, source):
    objects = reference_objects(analysis)
    references = reference_snapshot(objects, form, equipment=source.equipment if source else None)
    digest = ''
    if source and analysis.can_import:
        comparison, _ = compare_composition(source, analysis, objects)
        digest = comparison_fingerprint(comparison)
    set_analysis(session, analysis, references)
    session.source_revision = source.revision if source else None
    session.comparison_digest = digest
    return ['analysis', 'references', 'source_revision', 'comparison_digest']


def _save_details(session, form, analysis, source=None, file=None):
    fields = _prepare_analysis(session, analysis, form, source)
    if file is not None:
        session.filename, session.workbook, session.workbook_size = file.name, file.read(), file.size
        fields.extend(('filename', 'workbook', 'workbook_size'))
    if form is not None:
        session.details = form.details()
        fields.append('details')
    if session._state.adding:
        session.save()
    else:
        _advance(session, fields)


def _advance(session, fields):
    session.revision += 1
    session.save(update_fields=[*fields, 'revision'])


@require_http_methods(['GET', 'POST'])
@import_access
@transaction.atomic
def excel_import(request, access, equipment_id=None, version_id=None, mode=Mode.CREATE):
    source = None
    if equipment_id is not None:
        access.require(VIEW_TEMPLATES)
        if mode not in (Mode.REPLACE, Mode.NEW_VERSION):
            raise Http404
        _, source = _equipment_version(equipment_id, version_id)
        if request.method == 'POST':
            source = _lock_version(source.pk)
            if source is None:
                raise Http404
    access.require_excel_import(mode, source)
    if request.method == 'GET':
        return _page(request, access, source=source, mode=mode)
    form = _form(access, request.POST) if source is None else None
    if form is not None and not form.is_valid():
        return _invalid_form(form)
    file = request.FILES.get('workbook')
    if file is None:
        return _error('Выберите отчёт Excel в формате XLSX или XLSM.')
    analysis, error = _upload(file, request.user, mode, source)
    if error is not None:
        return error
    session = ExcelImportSession(owner_id=access.user_id, mode=mode, source_version=source)
    try:
        _save_details(session, form, analysis, source, file)
    except ValidationError as exc:
        return _error(' '.join(exc.messages), 409)
    return JsonResponse(_state(session, analysis, source), status=201)


def _page(request, access, session=None, analysis=None, *, source=None, mode=Mode.CREATE):
    target = _target_info(source, mode)
    start_url = (reverse('equipment:excel_import_version', args=[source.equipment_id, source.pk, mode])
                 if source else reverse('equipment:excel_import'))
    grade_manager = can_manage_grade_matches(access)
    return render(request, 'equipment/excel_import.html', {
        'form': None if source else _form(access, initial=session.details if session else None),
        'inline_category_form': None if source else _inline_category_form(access),
        'target': target, 'start_url': start_url,
        'can_manage_grade_matches': grade_manager,
        'grade_match_form': ImportGradeMatchForm(auto_id='import_grade_%s') if grade_manager else None,
        'state': _state(session, analysis, source) if session else None,
        'recent_sessions': active_sessions().filter(
            owner_id=access.user_id, completed=False, mode=mode, source_version=source,
        ).only('filename', 'details', 'touched_at').order_by('-touched_at')[:10] if not session else (),
    })


@require_safe
@import_access
@transaction.atomic
def excel_import_session(request, access, pk):
    session = touch_session(pk, access.user_id)
    if session.completed:
        _require_completed_access(access, session)
        if not (destination := _destination(session)):
            raise Http404('Импорт уже завершён.')
        return redirect(destination)
    source = _session_source(access, session, lock=True)
    analysis = decode_analysis(session.analysis, access.user_id)
    if source is None or session.source_revision == source.revision:
        analysis = _refresh_grade_analysis(request.user, access, session, analysis, source)
    return _page(request, access, session, analysis, source=source, mode=session.mode)


def _refresh_grade_analysis(actor, access, session, analysis, source):
    classifier = MaterialClassifier()
    for item in analysis.positions:
        if item.kind != PositionType.PART:
            continue
        material = classifier.describe(item.source.material)
        if item.metal != material or item.unknown_mark != classifier.unknown_mark(material):
            break
    else:
        return analysis
    form = _stored_form(access, session, source)
    if form is not None and not form.is_valid():
        return analysis
    current = reanalyze_excel(analysis, corrections=analysis.corrections, actor=actor,
                              mode=session.mode, version=source)
    try:
        fields = _prepare_analysis(session, current, form, source)
    except ValidationError:
        return analysis
    _advance(session, fields)
    return current


def _session_source(access, session, *, lock=False):
    source = None
    if session.mode != Mode.CREATE:
        if session.source_version_id is None:
            raise Http404('Исходная версия импорта больше недоступна.')
        source = (_lock_version(session.source_version_id) if lock else
                  EquipmentVersion.objects.select_related('equipment__category', 'equipment__responsible_designer')
                  .filter(pk=session.source_version_id).first())
        if source is None:
            raise Http404('Исходная версия импорта больше недоступна.')
    access.require_excel_import(session.mode, source)
    return source


def _require_completed_access(access, session):
    access.require(CREATE_TEMPLATES if session.mode == Mode.CREATE else VIEW_TEMPLATES)


def _destination(session):
    if session.mode != Mode.CREATE:
        return (reverse('equipment:version_detail', args=[session.equipment_id, session.result_version_id])
                if session.equipment_id and session.result_version_id else None)
    return reverse('equipment:detail', args=[session.equipment_id]) if session.equipment_id else None


def _changed_references(previous, current):
    labels = {'category': 'Категория', 'designer': 'Ответственный конструктор',
              'areas': 'Производственные участки', 'goods': 'Товарная номенклатура', 'metal': 'Металл'}
    changes = []
    for key, label in labels.items():
        old, new = previous.get(key), current.get(key)
        if old == new:
            continue
        if isinstance(old, dict) and isinstance(new, dict):
            ids = [pk for pk in sorted(old.keys() | new.keys()) if old.get(pk) != new.get(pk)]
            label += ' (№ ' + ', '.join(ids[:12]) + ('…' if len(ids) > 12 else '') + ')'
        else:
            label += f' ({old[1] if old else "—"} → {new[1] if new else "—"})'
        changes.append(label)
    return changes


def _confirm(request, session, analysis, form, source):
    if not analysis.can_import:
        return _error('Устраните критические ошибки перед созданием черновика.', 409)
    if form is not None and not form.is_valid():
        return _invalid_form(form, 409)
    if source and source.revision != session.source_revision:
        return _error('Состав исходной версии изменился. Повторите анализ и проверьте сравнение.', 409)
    if source and (not session.comparison_digest or request.POST.get('comparison') != session.comparison_digest):
        return _error('Откройте актуальное сравнение перед подтверждением импорта.', 409)
    if session.mode == Mode.REPLACE and request.POST.get('replace_confirmed') != 'yes':
        return _error('Подтвердите полную замену технического состава черновика.', 400)
    current = reanalyze_excel(analysis, corrections=analysis.corrections, actor=request.user,
                              mode=session.mode, version=source)
    references = reference_snapshot(reference_objects(current), form, equipment=source.equipment if source else None)
    if current != analysis or references != session.references:
        changes = _changed_references(session.references, references)
        if current != analysis:
            before = {item.source.row: item for item in analysis.positions}
            after = {item.source.row: item for item in current.positions}
            rows = [str(pk) for pk in sorted(before.keys() | after.keys()) if before.get(pk) != after.get(pk)]
            change = 'Распознанная структура, складские привязки или диагностика'
            if rows:
                change += ' (строки ' + ', '.join(rows[:12]) + ('…' if len(rows) > 12 else '') + ')'
            changes.append(change)
        try:
            _advance(session, _prepare_analysis(session, current, form, source))
        except ValidationError as exc:
            return _error(' '.join(exc.messages), 409)
        return _error(
            'Данные изменились после анализа. Проверьте обновлённый результат перед подтверждением.',
            409, changes=changes, state=_state(session, current, source),
        )
    details = session.details
    try:
        with transaction.atomic():
            if source:
                version = import_into_version(
                    mode=session.mode, source_version_id=source.pk, expected_revision=session.source_revision,
                    analysis=analysis, actor=request.user, filename=session.filename,
                    comparison_digest=session.comparison_digest,
                )
            else:
                version = create_draft_from_excel(
                    analysis=analysis, actor=request.user, filename=session.filename,
                    name=details['name'], category_id=details['category'],
                    responsible_designer_id=details['responsible_designer'], icon=details['icon'],
                    description=details['description'], notes=details['notes'],
                )
    except ValidationError as exc:
        return _error(' '.join(exc.messages), 409)
    session.completed, session.equipment_id = True, version.equipment_id
    session.result_version_id = version.pk
    session.workbook, session.analysis, session.references, session.details = None, {}, {}, {}
    session.comparison_digest = ''
    _advance(session, ['completed', 'equipment', 'result_version', 'workbook', 'analysis', 'references',
                       'details', 'comparison_digest'])
    return JsonResponse({'redirect': _destination(session)})


def _source_material_type(name):
    return next((item for item in MaterialType.objects.all() if normalized(item.name) == name), None) if name else None


def _remember_material(actor, analysis, edit):
    require_grade_manager(actor)
    entry = next((item for item in analysis.positions if item.source.row == edit.row), None)
    target = MetalNomenclature.objects.filter(pk=edit.metal_nomenclature_id).select_related(
        'kind', 'mark',
    ).first()
    if not (entry and entry.metal and entry.metal.kind and target and entry.nomenclature_id == target.pk
            and entry.nomenclature_type == 'metal'):
        raise ValidationError('Для соответствия марок выберите металл для детали с распознанными маркой и размерами.')
    geometry = tuple(getattr(target, field, None) for field in target.kind.geometry_fields)
    if (normalized(target.kind.name) != entry.metal.kind or geometry != entry.metal.dimensions
            or target.type_id != target.mark.material_type_id):
        raise ValidationError('Для сохранения соответствия должны совпадать вид и размеры металлопроката.')
    source_type = _source_material_type(entry.metal.material_type)
    remember_grade_match(actor=actor, source_grade=entry.metal.mark, target_mark=target.mark, source_type=source_type)


def _save_unknown_grade(request, session, analysis, form, source):
    require_grade_manager(request.user)
    match_form = ImportGradeMatchForm(request.POST)
    if not match_form.is_valid():
        return _error(' '.join(message for errors in match_form.errors.values() for message in errors))
    if form is not None and not form.is_valid():
        return _invalid_form(form, 409)
    if source is not None and source.revision != session.source_revision:
        return _error('Состав исходной версии изменился. Повторите анализ перед настройкой марки.', 409)
    key = match_form.cleaned_data['source_key']
    group = next((item for item in unknown_grade_groups(analysis) if item['key'] == key), None)
    if group is None:
        return _error('Эта неизвестная марка отсутствует в текущем анализе.', 409)
    source_type = _source_material_type(group['types'][0]) if len(group['types']) == 1 else None
    try:
        with transaction.atomic():
            remember_grade_match(actor=request.user, source_grade=group['grade'],
                                 target_mark=match_form.cleaned_data['target_mark'], source_type=source_type)
            current = reanalyze_excel(analysis, corrections=analysis.corrections, actor=request.user,
                                      mode=session.mode, version=source)
            _advance(session, _prepare_analysis(session, current, form, source))
    except ValidationError as exc:
        return _error(' '.join(exc.messages))
    return JsonResponse(_state(session, current, source))


@require_http_methods(['POST'])
@import_access
@transaction.atomic
def excel_import_action(request, access, pk):
    session = touch_session(pk, access.user_id)
    action = request.POST.get('action')
    if session.completed:
        _require_completed_access(access, session)
        if action == 'confirm' and (destination := _destination(session)):
            return JsonResponse({'redirect': destination})
        return _error('Импорт уже завершён.', 409)
    source = _session_source(access, session, lock=True)
    if request.POST.get('revision') != str(session.revision):
        return _error('Анализ уже обновлён в другой вкладке. Откройте актуальную сессию.', 409)
    if action == 'cancel':
        session.delete()
        return JsonResponse({'redirect': (_target_info(source, session.mode)['url']
                                          if source else reverse('equipment:catalog'))})

    analysis = decode_analysis(session.analysis, access.user_id)
    if action == 'details':
        form = _form(access, request.POST) if source is None else None
        if form is not None and not form.is_valid():
            return _invalid_form(form)
        file = request.FILES.get('workbook')
        if file is not None:
            analysis, error = _upload(file, request.user, session.mode, source)
            if error is not None:
                return error
        else:
            analysis = reanalyze_excel(analysis, corrections=analysis.corrections, actor=request.user,
                                       mode=session.mode, version=source)
        try:
            _save_details(session, form, analysis, source, file)
        except ValidationError as exc:
            return _error(' '.join(exc.messages), 409)
        return JsonResponse(_state(session, analysis, source))
    form = _stored_form(access, session, source)
    if action == 'confirm':
        return _confirm(request, session, analysis, form, source)
    if action == 'save_grade_match':
        return _save_unknown_grade(request, session, analysis, form, source)
    if action not in ('correct', 'reset', 'reanalyze'):
        return _error('Неизвестное действие импорта.')
    edits = {item.row: item for item in analysis.corrections}
    remember = False
    if action != 'reanalyze':
        correction = ImportCorrectionForm(request.POST if action == 'correct' else {'row': request.POST.get('row')})
        if not correction.is_valid():
            return _invalid_form(correction)
        edit = correction.correction()
        remember = correction.cleaned_data['remember_grade']
        if remember:
            require_grade_manager(request.user)
        if (edit.row not in {row.row for row in analysis.workbook.rows}
                or edit.row in {row.row for row in analysis.service_rows}):
            return _error('В отчёте нет такой строки позиции.')
        if action == 'reset' or not edit.as_data():
            edits.pop(edit.row, None)
        else:
            edits[edit.row] = edit
    if form is not None and not form.is_valid():
        return _invalid_form(form, 409)
    corrections = [edits[key] for key in sorted(edits)]
    analysis = reanalyze_excel(analysis, corrections=corrections, actor=request.user,
                               mode=session.mode, version=source)
    if remember and source is not None and source.revision != session.source_revision:
        return _error('Состав исходной версии изменился. Повторите анализ перед настройкой марки.', 409)
    try:
        with transaction.atomic():
            if remember:
                try:
                    _remember_material(request.user, analysis, edit)
                except ValidationError as exc:
                    return _error(' '.join(exc.messages))
                analysis = reanalyze_excel(analysis, corrections=corrections, actor=request.user,
                                           mode=session.mode, version=source)
            _advance(session, _prepare_analysis(session, analysis, form, source))
    except ValidationError as exc:
        return _error(' '.join(exc.messages), 409)
    return JsonResponse(_state(session, analysis, source))


@require_safe
@import_access
@transaction.atomic
def excel_import_summary(request, access, pk):
    session = touch_session(pk, access.user_id)
    if session.completed:
        _require_completed_access(access, session)
        return _error('Импорт уже завершён.', 409)
    source = _session_source(access, session, lock=True)
    if request.GET.get('revision') != str(session.revision):
        return _error('Обновите страницу для получения актуальных ведомостей.', 409)
    analysis = decode_analysis(session.analysis, access.user_id)
    data = review_data(analysis, session.references)
    objects = reference_objects(analysis)
    reports = preview_reports(analysis, objects)
    comparison = None
    if source and analysis.can_import:
        if source.revision != session.source_revision:
            return _error('Состав исходной версии изменился. Повторите анализ.', 409)
        try:
            comparison, _ = compare_composition(source, analysis, objects)
        except ValidationError as exc:
            return _error(' '.join(exc.messages), 409)
        if comparison_fingerprint(comparison) != session.comparison_digest:
            return _error('Сравнение изменилось. Повторите анализ.', 409)
    return JsonResponse({'html': render_to_string('equipment/_import_summary.html', {
        'reports': reports, 'data': data,
        'comparison': comparison, 'comparison_fields': FIELDS, 'comparison_statuses': STATUSES,
        'excluded': [row for row in data['rows'] if row['kind'] == 'excluded'],
    }, request=request), 'comparison': session.comparison_digest if comparison else ''})


@require_safe
@import_access
def excel_import_nomenclature(request, access, pk):
    session = touch_session(pk, access.user_id)
    if session.completed:
        _require_completed_access(access, session)
        return _error('Импорт уже завершён.', 409)
    _session_source(access, session)
    if request.GET.get('revision') != str(session.revision):
        return _error('Обновите страницу для получения актуальной номенклатуры.', 409)
    query = request.GET.get('q', '').strip()[:160]
    goods_only = request.GET.get('goods') == '1'
    if query:
        return JsonResponse({'items': _search_nomenclature(
            query, goods_only=goods_only, detailed=True,
        )})
    row_param = request.GET.get('row', '')
    if not row_param.isascii() or not row_param.isdigit() or len(row_param) > 5:
        return _error('Укажите строку Excel.')
    raw_rows = session.analysis['workbook']['rows']
    source = next((row for row in raw_rows if row['row'] == int(row_param)), None)
    if source is None:
        raise Http404('Строка не найдена.')
    catalog = _Catalog()
    matches = ([('goods', key, unit) for key, unit in catalog.purchased(source['name'], source['drawing'])]
               if goods_only else catalog.material(source['material'], catalog.describe(source['material'])))
    matches = matches[:40]
    metals = MetalNomenclature.objects.select_related('kind', 'mark', 'type').in_bulk(
        [key for kind, key, _ in matches if kind == 'metal'],
    )
    goods = GoodsNomenclature.objects.select_related(*GOODS_RELATED).in_bulk(
        [key for kind, key, _ in matches if kind == 'goods'],
    )
    by_kind = {'metal': metals, 'goods': goods}
    return JsonResponse({'items': [(kind, key, nomenclature_label(by_kind[kind][key]))
                                   for kind, key, _ in matches if key in by_kind[kind]]})
