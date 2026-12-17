import re
from functools import wraps

from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, Count, Exists, Max, OuterRef, Q, Subquery, When
from django.db.models.functions import Coalesce, Greatest
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe
from warehouse.services.material_matches import can_manage_grade_matches

from .access import equipment_access
from .composition import composition_context
from .composition_forms import AssemblyForm, ComponentForm, OperationForm, PartForm, part_operations
from .reports import report_detail_context
from .forms import (
    CatalogFilters, DesignerAssignmentForm, EquipmentCategoryForm, EquipmentCopyForm, EquipmentCreateForm,
    EquipmentDetailsForm, EquipmentIconForm, ProductionAreaForm, add_service_errors,
)
from .models import Equipment, EquipmentCategory, EquipmentVersion, ProductionArea, ProductionOperation
from .permissions import (
    APPROVE, ARCHIVE, ASSIGN_DESIGNER, COPY_TEMPLATES, CREATE_TEMPLATES, DELETE_OWN, EDIT_ASSIGNED,
    MANAGE_REFERENCES, RETURN, SUBMIT, VIEW_HISTORY, VIEW_TEMPLATES,
)
from .services import assembly, lifecycle, operations, parts
from .services.copying import copy_equipment, create_new_version
from .services.equipment import create_equipment, delete_draft, update_equipment
from .services.exceptions import ActiveVersionConflict, EquipmentDetailsConflict, InvalidStructure, RevisionConflict
from .services.history import _composition_counts
from .services.excel_import.matching import MaterialClassifier
from .services.nomenclature import part_material, search_nomenclature
from .services.references import save_reference
from .services.structure import _AssemblyTree
from .services.validation import _require_revision


Status = EquipmentVersion.Status
ACTIVE_STATUSES = (Status.APPROVED, Status.DRAFT, Status.PENDING)
CATALOG_ORDERING = {'name_desc': ('-name', 'pk'), 'recent': ('-last_changed', 'name', 'pk')}
PAGE_SIZE = 24
REFERENCES = {
    'categories': (EquipmentCategory, EquipmentCategoryForm, 'Категории оборудования'),
    'areas': (ProductionArea, ProductionAreaForm, 'Производственные участки'),
}
VERSION_ACTIONS = {
    'submit': (SUBMIT, 'Отправить на согласование', 'send', lifecycle.submit_for_approval),
    'approve': (APPROVE, 'Утвердить', 'check', lifecycle.approve_version),
    'return': (RETURN, 'Вернуть на доработку', 'arrow-back-up', lifecycle.return_for_revision),
    'new-version': (COPY_TEMPLATES, 'Создать новую версию', 'versions', create_new_version),
    'archive': (ARCHIVE, 'Архивировать', 'archive', lifecycle.archive_version),
    'delete-draft': (DELETE_OWN, 'Удалить черновик', 'trash', delete_draft),
}


def _require_equipment_permissions(*permissions):
    def decorate(view):
        @wraps(view)
        def checked(request, *args, **kwargs):
            try:
                access = equipment_access(request)
                for permission in permissions:
                    access.require(permission)
                return view(request, *args, **kwargs)
            except PermissionDenied as exc:
                return render(request, 'equipment/forbidden.html', {'reason': str(exc)}, status=403)

        return checked

    return decorate


def _ordered_versions(versions):
    return versions.order_by(Case(
        When(status=Status.APPROVED, then=0),
        When(status=Status.ARCHIVED, then=2),
        default=1,
    ), '-created_at', '-pk')


def _catalog_page(filters, page_number):
    versions = EquipmentVersion.objects.filter(equipment_id=OuterRef('pk'))
    status = filters.get('status')
    matching = versions.filter(status=status) if status else versions.filter(status__in=ACTIVE_STATUSES)
    equipment = Equipment.objects.filter(Exists(matching))
    for term in filters.get('q', '').split():
        # SQLite icontains folds ASCII only. Django's iregex also folds Cyrillic.
        equipment = equipment.filter(name__iregex=re.escape(term))
    if category := filters.get('category'):
        equipment = equipment.filter(category=category)
    if designer := filters.get('designer'):
        equipment = equipment.filter(responsible_designer=designer)

    equipment = equipment.select_related('category', 'responsible_designer').annotate(
        display_version_id=Subquery(_ordered_versions(matching).values('pk')[:1]),
        approved_version_id=Subquery(versions.filter(status=Status.APPROVED).order_by().values('pk')[:1]),
        draft_count=Count('versions', filter=Q(versions__status=Status.DRAFT)),
        pending_count=Count('versions', filter=Q(versions__status=Status.PENDING)),
        last_changed=Greatest('updated_at', Coalesce(Max('versions__updated_at'), 'updated_at')),
    ).order_by(*CATALOG_ORDERING.get(filters.get('sort'), ('name', 'pk')))

    page = Paginator(equipment, PAGE_SIZE).get_page(page_number)
    page.object_list = list(page.object_list)
    version_ids = {item.display_version_id for item in page} | {item.approved_version_id for item in page}
    versions_by_id = EquipmentVersion.objects.only('number', 'status').in_bulk(version_ids - {None})
    for item in page:
        item.display_version = versions_by_id.get(item.display_version_id)
        item.other_approved_version = (
            versions_by_id.get(item.approved_version_id) if item.display_version_id != item.approved_version_id else None
        )
        item.other_drafts = item.draft_count
        item.other_pending = item.pending_count
        if item.display_version and item.display_version.status == Status.DRAFT:
            item.other_drafts -= 1
        if item.display_version and item.display_version.status == Status.PENDING:
            item.other_pending -= 1
    return page


def _catalog_results(request):
    filters = CatalogFilters(request.GET)
    filters.is_valid()
    return {
        'filters': filters,
        'page': _catalog_page(filters.cleaned_data, request.GET.get('page')),
        'has_filters': any(request.GET.get(key) for key in ('q', 'category', 'status', 'designer')),
    }


@login_required
@require_safe
@_require_equipment_permissions(VIEW_TEMPLATES)
def catalog_results(request):
    context = _catalog_results(request)
    if not context['page'] and not context['has_filters']:
        context['has_models'] = EquipmentVersion.objects.exists()
    return render(request, 'equipment/_catalog_results.html', context)


@login_required
@require_http_methods(['GET', 'HEAD', 'POST'])
@_require_equipment_permissions(VIEW_TEMPLATES)
def catalog(request):
    access = equipment_access(request)
    form = None
    if request.method == 'POST':
        access.require(CREATE_TEMPLATES)
        form = EquipmentCreateForm(request.POST, request.FILES, access=access, auto_id='create_%s')
        if form.is_valid():
            data = form.cleaned_data
            assignment = {'responsible_designer_id': form.designer_id} if 'responsible_designer' in request.POST else {}
            try:
                version = create_equipment(
                    name=data['name'], category_id=data['category'].pk, actor=request.user,
                    description=data['description'], notes=data['notes'], icon=data['icon'], photo=data['photo'],
                    **assignment,
                )
            except ValidationError as exc:
                if hasattr(exc, 'error_dict'):
                    for field, errors in exc.error_dict.items():
                        if field == 'name' and any(error.code == 'unique' for error in errors):
                            errors = ['Оборудование с таким наименованием уже существует.']
                        form.add_error(field if field in form.fields else None, errors)
                else:
                    form.add_error(None, exc)
            else:
                return redirect('equipment:detail', pk=version.equipment_id)
    elif access.allows(CREATE_TEMPLATES):
        form = EquipmentCreateForm(access=access, auto_id='create_%s')

    stats = EquipmentVersion.objects.aggregate(
        models=Count('equipment_id', distinct=True),
        approved=Count('pk', filter=Q(status=Status.APPROVED)),
        drafts=Count('pk', filter=Q(status=Status.DRAFT)),
        pending=Count('pk', filter=Q(status=Status.PENDING)),
    )
    inline_category_form = _inline_category_form(access) if form is not None else None
    return render(request, 'equipment/catalog.html', {
        **_catalog_results(request), 'stats': stats, 'has_models': bool(stats['models']), 'create_form': form,
        'can_manage_references': access.allows(MANAGE_REFERENCES), 'inline_category_form': inline_category_form,
        'can_view_history': access.allows(VIEW_HISTORY),
    })


def _inline_category_form(access):
    if not access.allows(MANAGE_REFERENCES):
        return None
    form = EquipmentCategoryForm(auto_id='inline_category_%s')
    for field in form.fields.values():
        field.widget.attrs['form'] = 'equipment-inline-category'
    return form


def _equipment_version(pk, version_id=None):
    equipment = get_object_or_404(Equipment.objects.select_related('category', 'responsible_designer'), pk=pk)
    versions = equipment.versions.defer('excel_import_exclusions')
    if version_id is None:
        version = _ordered_versions(versions).first()
        if version is None:
            raise Http404('У шаблона нет доступных версий.')
    else:
        version = get_object_or_404(versions, pk=version_id)
    version.equipment = equipment
    return equipment, version


@login_required
@require_safe
@_require_equipment_permissions(VIEW_TEMPLATES)
def detail(request, pk, version_id=None):
    equipment, version = _equipment_version(pk, version_id)
    return _render_detail(request, equipment, version)


def _render_detail(request, equipment, version, *, designer_form=None, icon_form=None):
    context = _detail_context(request, equipment, version)
    if designer_form is not None:
        context['designer_form'] = designer_form
    return render(request, 'equipment/detail.html', {
        **context, 'icon_form': icon_form,
    })


def _can_edit_details(access, version):
    return (access.allows_version(EDIT_ASSIGNED, version)
            and not version.equipment.versions.filter(status=Status.PENDING).exists())


def _detail_context(request, equipment, version, unit_id=None):
    access = equipment_access(request)
    can_edit = _can_edit_details(access, version)
    can_assign = access.allows(ASSIGN_DESIGNER) and access.can_edit_equipment(equipment) and not can_edit
    try:
        composition = composition_context(version, access, unit_id)
    except InvalidStructure as exc:
        if unit_id is not None:
            raise Http404 from exc
        composition = {'version': version, 'structure_error': exc.messages[0]}
    return {
        **composition,
        'equipment': equipment, 'can_edit_details': can_edit,
        'can_assign_designer': can_assign,
        'can_manage_grade_matches': can_manage_grade_matches(access),
        'designer_form': DesignerAssignmentForm(
            access=access, initial={'responsible_designer': equipment.responsible_designer_id},
        ) if can_assign else None,
        'can_copy': access.allows(COPY_TEMPLATES) and access.allows(CREATE_TEMPLATES),
        'can_view_history': access.allows(VIEW_HISTORY),
        'can_replace_from_excel': access.allows_version(EDIT_ASSIGNED, version),
        'versions': _ordered_versions(equipment.versions.only('id', 'number', 'status', 'created_at', 'approved_at')),
        'version_actions': [
            {'key': key, 'label': label, 'icon': icon}
            for key, (permission, label, icon, _) in VERSION_ACTIONS.items()
            if _can_run_version_action(access, version, key, permission)
        ],
    }


def _can_run_version_action(access, version, action, permission, *, check_status=True):
    if action == 'new-version':
        return access.can_create_version(version, check_status=check_status)
    return access.allows_version(permission, version, check_status=check_status)


@login_required
@require_safe
@_require_equipment_permissions(VIEW_TEMPLATES)
def equipment_photo(request, pk, size):
    equipment, _ = _equipment_version(pk)
    return equipment_photo_response(equipment, size)


def equipment_photo_response(equipment, size):
    field = {'full': equipment.photo, 'thumbnail': equipment.photo_thumbnail}.get(size)
    if not field:
        raise Http404
    try:
        response = FileResponse(field.open('rb'), content_type='image/webp', filename='equipment.webp')
    except FileNotFoundError as exc:
        raise Http404 from exc
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def _request_id(value):
    if not value:
        return None
    if not re.fullmatch(r'[1-9][0-9]{0,18}', value):
        raise Http404
    return int(value)


def _revision(request):
    value = request.POST.get('revision', '')
    return int(value) if re.fullmatch(r'[1-9][0-9]{0,9}', value) else None


def _require_equipment_timestamp(request):
    value = request.POST.get('equipment_updated_at', '')
    try:
        timestamp = parse_datetime(value[:40])
    except ValueError:
        timestamp = None
    if timestamp is None:
        raise ValidationError('Откройте актуальную форму оборудования.')
    return timestamp


def _fragment_response(request, equipment, version, *, unit_id=None):
    context = _detail_context(request, equipment, version, unit_id)
    return JsonResponse({
        'overview': render_to_string('equipment/_overview.html', context, request=request),
        'designer': render_to_string('equipment/_designer_modal.html', context, request=request),
        'unit': render_to_string('equipment/_unit.html', context, request=request) if unit_id is not None else '',
        'unit_id': unit_id, 'revision': version.revision,
        'version_id': version.pk,
        'url': reverse('equipment:version_detail', args=[equipment.pk, version.pk]),
        'structure_url': reverse('equipment:structure', args=[equipment.pk, version.pk]),
        'nomenclature_url': reverse('equipment:nomenclature', args=[equipment.pk, version.pk]),
    })


@login_required
@require_safe
@never_cache
@_require_equipment_permissions(VIEW_TEMPLATES)
def structure(request, pk, version_id):
    equipment, version = _equipment_version(pk, version_id)
    return _fragment_response(request, equipment, version, unit_id=_request_id(request.GET.get('unit')))


@login_required
@require_safe
@never_cache
@_require_equipment_permissions(VIEW_TEMPLATES)
def report_detail(request, pk, version_id, kind, key):
    equipment, version = _equipment_version(pk, version_id)
    context = report_detail_context(version, kind, key)
    if not equipment.versions.filter(pk=version.pk, revision=version.revision).exists():
        return JsonResponse({'error': 'Состав изменился. Обновите карточку оборудования.'}, status=409)
    return JsonResponse({
        'title': context['report_title'], 'revision': version.revision,
        'html': render_to_string('equipment/_report_detail.html', {
            **context, 'equipment': equipment, 'version': version,
            'can_edit_structure': equipment_access(request).allows_version(EDIT_ASSIGNED, version),
            'can_manage_grade_matches': can_manage_grade_matches(equipment_access(request)),
        }, request=request),
    })


@login_required
@require_safe
@_require_equipment_permissions(VIEW_TEMPLATES)
def nomenclature(request, pk, version_id):
    _, version = _equipment_version(pk, version_id)
    results = search_nomenclature(actor=request.user, query=request.GET.get('q', '')[:150], version_id=version.pk,
                                  goods_only=request.GET.get('kind') == 'component', detailed=True)
    return JsonResponse({'results': [{'value': f'{kind}:{item_id}', 'label': label} for kind, item_id, label in results]})


def _form_errors(form, operations_formset=None, *, status=400):
    errors = [item['message'] for messages in form.errors.get_json_data().values() for item in messages]
    if operations_formset is not None:
        errors.extend(str(error) for error in operations_formset.non_form_errors())
        for operation_form in operations_formset.forms:
            if not getattr(operation_form, 'cleaned_data', {}).get('DELETE'):
                errors.extend(item['message'] for messages in operation_form.errors.get_json_data().values()
                              for item in messages)
    return JsonResponse({'errors': errors}, status=status)


def _conflict_response(error):
    return JsonResponse({'errors': ['Шаблон был изменён другим сотрудником. Обновите состав и проверьте свои правки.',
                                    *error.messages]}, status=409)


def _readiness_corrections(access, version, readiness):
    equipment = version.equipment
    ids = [equipment.pk, version.pk]
    details = _can_edit_details(access, version)
    editable = access.allows_version(EDIT_ASSIGNED, version)
    structure_editable = editable and not any(issue.code == 'invalid_structure' for issue in readiness.errors)
    for issue in (*readiness.errors, *readiness.warnings):
        url = None
        assign = False
        if structure_editable and issue.position_kind:
            url = reverse('equipment:position_editor', args=[*ids, issue.position_kind, issue.position_id, 'edit'])
        elif details and (issue.code in ('missing_name', 'missing_category')
                          or issue.code == 'missing_designer' and access.allows(ASSIGN_DESIGNER)):
            url = reverse('equipment:model_editor', args=[*ids, 'edit'])
        elif structure_editable and issue.code == 'empty_composition':
            url = reverse('equipment:position_add', args=[*ids, 'assembly', 'add'])
        elif issue.code == 'missing_designer' and access.allows(ASSIGN_DESIGNER):
            assign = access.can_edit_equipment(equipment)
        yield {'issue': issue, 'url': url, 'assign': assign}


@login_required
@require_http_methods(['GET', 'POST'])
@never_cache
@_require_equipment_permissions(VIEW_TEMPLATES)
def version_action(request, pk, version_id, action):
    if action not in VERSION_ACTIONS:
        raise Http404
    equipment, version = _equipment_version(pk, version_id)
    permission, label, _, service = VERSION_ACTIONS[action]
    access = equipment_access(request)
    expected_revision = _revision(request) if request.method == 'POST' else None
    if not _can_run_version_action(access, version, action, permission):
        if (expected_revision is not None and expected_revision != version.revision
                and _can_run_version_action(access, version, action, permission, check_status=False)):
            return _conflict_response(RevisionConflict(expected_revision, version.revision))
        raise PermissionDenied('Действие недоступно для этой версии оборудования.')
    context = {'equipment': equipment, 'version': version, 'title': label, 'editor_action': action}
    try:
        if request.method == 'GET':
            if action == 'submit':
                readiness = lifecycle.approval_readiness(
                    version_id=version.pk, expected_revision=version.revision, actor=request.user,
                )
                issues = list(_readiness_corrections(access, version, readiness))
                context.update(errors=issues[:len(readiness.errors)], warnings=issues[len(readiness.errors):],
                               blocked=not readiness.is_ready)
            if action in ('submit', 'delete-draft'):
                context['counts'] = _composition_counts(version)
            if action == 'approve':
                context['active'] = equipment.approved_version
            return render(request, 'equipment/_version_action.html', context)

        mutation = {'expected_revision': expected_revision, 'actor': request.user}
        if action in ('approve', 'archive', 'delete-draft') and request.POST.get('confirm') != 'yes':
            return JsonResponse({'errors': ['Подтвердите действие.']}, status=400)
        if action == 'return':
            mutation['reason'] = request.POST.get('reason')
        if action == 'approve':
            if 'active_version' not in request.POST:
                return JsonResponse({'errors': ['Откройте актуальное подтверждение утверждения.']}, status=400)
            mutation['expected_active_id'] = _request_id(request.POST['active_version'])
        if action == 'new-version':
            selected = service(source_version_id=version.pk, **mutation).pk
        else:
            service(version_id=version.pk, **mutation)
            selected = version.pk
    except RevisionConflict as exc:
        return _conflict_response(exc)
    except ActiveVersionConflict as exc:
        return JsonResponse({'errors': exc.messages}, status=409)
    except ValidationError as exc:
        return JsonResponse({'errors': exc.messages}, status=400)

    if action == 'delete-draft':
        selected = _ordered_versions(equipment.versions).values_list('pk', flat=True).first()
        if selected is None:
            url = reverse('equipment:history', args=[pk]) if access.allows(VIEW_HISTORY) else reverse('equipment:catalog')
            return JsonResponse({'url': url})
    equipment, version = _equipment_version(pk, selected)
    return _fragment_response(request, equipment, version)


@login_required
@require_http_methods(['GET', 'POST'])
@_require_equipment_permissions(VIEW_TEMPLATES)
def model_editor(request, pk, version_id, action):
    equipment, version = _equipment_version(pk, version_id)
    access = equipment_access(request)
    if action == 'edit':
        if not _can_edit_details(access, version):
            raise PermissionDenied('Редактировать реквизиты можно из доступного черновика без согласования.')
        form_class = EquipmentDetailsForm
        kwargs = {'version': version, 'files': request.FILES if request.method == 'POST' else None}
    elif action == 'copy':
        access.require(COPY_TEMPLATES)
        access.require(CREATE_TEMPLATES)
        form_class = EquipmentCopyForm
        kwargs = {}
    else:
        raise Http404
    form = form_class(request.POST if request.method == 'POST' else None, access=access, equipment=equipment,
                      auto_id='create_%s', **kwargs)
    if request.method == 'GET':
        return render(request, 'equipment/_editor.html', {
            'form': form, 'equipment': equipment, 'editor_action': action, 'is_model_editor': True,
            'title': 'Реквизиты оборудования' if action == 'edit' else 'Копирование оборудования',
            'version': version, 'action_url': request.path,
            'inline_category_form': _inline_category_form(access) if action == 'edit' else None,
        })
    if not form.is_valid():
        return _form_errors(form)
    fields = dict(form.cleaned_data)
    fields['category_id'] = fields.pop('category').pk
    designer = fields.pop('responsible_designer', None)
    if 'responsible_designer' in form.fields and (action == 'copy' or 'responsible_designer' in form.changed_data):
        fields['responsible_designer_id'] = designer.pk if designer else None
    try:
        timestamp = _require_equipment_timestamp(request)
        if action == 'copy':
            copied = copy_equipment(source_version_id=version.pk, actor=request.user,
                                    expected_revision=_revision(request), expected_equipment_updated_at=timestamp,
                                    **fields)
            return JsonResponse({'url': reverse('equipment:detail', args=[copied.equipment_id])})
        if fields['category_id'] == equipment.category_id:
            del fields['category_id']
        photo = fields.pop('photo')
        if fields.pop('remove_photo', False) or photo is not None:
            fields['photo'] = photo
        update_equipment(equipment_id=pk, version_id=version.pk, expected_revision=_revision(request),
                         actor=request.user, expected_equipment_updated_at=timestamp, **fields)
    except (RevisionConflict, EquipmentDetailsConflict) as exc:
        return _conflict_response(exc)
    except ValidationError as exc:
        add_service_errors(form, exc)
        return _form_errors(form)
    equipment, version = _equipment_version(pk, version_id)
    return _fragment_response(request, equipment, version)


POSITION_EDITORS = {
    'assembly': (AssemblyForm, 'assembly_units', assembly.add_assembly, assembly.update_assembly,
                 assembly.delete_assembly, 'assembly_id', 'Сборочный узел'),
    'part': (PartForm, 'parts', parts.add_part, parts.update_part, parts.delete_part, 'part_id', 'Деталь'),
    'component': (ComponentForm, 'purchased_components', parts.add_component, parts.update_component,
                  parts.delete_component, 'component_id', 'Покупное комплектующее'),
    'operation': (OperationForm, None, operations.add_operation, operations.update_operation,
                  operations.delete_operation, 'operation_id', 'Производственная операция'),
}


def _save_part_operations(formset, part, mutation):
    for form in formset.forms:
        if not form.has_changed():
            continue
        data = form.cleaned_data
        if data.get('DELETE'):
            if form.item:
                operations.delete_operation(operation_id=form.item.pk, **mutation)
            else:
                continue
        elif form.item:
            operations.update_operation(operation_id=form.item.pk, **mutation, **form.service_fields())
        else:
            operations.add_operation(part_id=part.pk, **mutation, **form.service_fields())
        mutation['expected_revision'] += 1


@login_required
@require_http_methods(['GET', 'POST'])
@_require_equipment_permissions(VIEW_TEMPLATES)
def position_editor(request, pk, version_id, kind, action, item_id=None):
    equipment, version = _equipment_version(pk, version_id)
    equipment_access(request).require_version(EDIT_ASSIGNED, version)
    if kind not in POSITION_EDITORS or action not in (('add',) if item_id is None else ('edit', 'delete')):
        raise Http404
    data = request.POST if request.method == 'POST' else None
    expected_revision = _revision(request)
    if data is not None:
        try:
            _require_revision(version, expected_revision)
        except RevisionConflict as exc:
            return _conflict_response(exc)
        except ValidationError as exc:
            return JsonResponse({'errors': exc.messages}, status=400)
    form_class, relation, add, update, delete, id_field, title = POSITION_EDITORS[kind]
    queryset = (getattr(version, relation).all() if relation else
                ProductionOperation.objects.filter(assembly_unit__version=version))
    item = get_object_or_404(queryset, pk=item_id) if item_id is not None else None
    unit_id = _request_id(request.GET.get('unit'))
    tree = _AssemblyTree(version.pk)
    if unit_id is not None and unit_id not in tree.nodes:
        raise Http404
    if kind == 'operation' and action == 'add' and unit_id is None:
        raise Http404
    if action == 'delete':
        if request.method == 'GET':
            branch = assembly.inspect_branch(version_id=version.pk, assembly_id=item.pk, actor=request.user) if kind == 'assembly' else None
            return render(request, 'equipment/_editor.html', {
                'editor_action': action, 'title': f'Удалить «{item}»?', 'version': version,
                'action_url': request.get_full_path(), 'branch': branch,
            })
        if request.POST.get('confirm') != 'yes':
            return JsonResponse({'errors': ['Подтвердите удаление.']}, status=400)
    else:
        form_kwargs = {'tree': tree, 'parent_id': unit_id} if relation else {}
        form = form_class(data, item=item, **form_kwargs)
    formset = part_operations(data, item) if kind == 'part' and action != 'delete' else None
    if request.method == 'GET':
        imported_material = part_material(version, item, MaterialClassifier())[0] if kind == 'part' and item else None
        return render(request, 'equipment/_editor.html', {
            'form': form, 'formset': formset, 'title': title, 'version': version, 'editor_action': action,
            'action_url': request.get_full_path(), 'kind': kind,
            'imported_material': imported_material,
            'can_manage_grade_matches': can_manage_grade_matches(equipment_access(request)),
        })
    mutation = {'version_id': version.pk, 'expected_revision': expected_revision, 'actor': request.user}
    identity = {id_field: item.pk} if item is not None else {}
    try:
        if action == 'delete':
            deleted = delete(**mutation, **identity)
            if kind == 'assembly' and unit_id in deleted.assembly_unit_ids:
                unit_id = item.parent_id
        else:
            valid = form.is_valid()
            if formset is not None:
                valid = formset.is_valid() and valid
            if not valid:
                return _form_errors(form, formset)
            fields = form.service_fields()
            if kind == 'operation' and action == 'add':
                fields['assembly_unit_id'] = unit_id
            with transaction.atomic():
                saved = (add if action == 'add' else update)(**mutation, **identity, **fields)
                if formset is not None:
                    mutation['expected_revision'] += 1
                    _save_part_operations(formset, saved, mutation)
    except RevisionConflict as exc:
        return _conflict_response(exc)
    except ValidationError as exc:
        return JsonResponse({'errors': exc.messages}, status=400)
    equipment, version = _equipment_version(pk, version_id)
    return _fragment_response(request, equipment, version, unit_id=unit_id)


@login_required
@require_POST
@_require_equipment_permissions(VIEW_TEMPLATES, ASSIGN_DESIGNER)
def assign_designer(request, pk):
    equipment, version = _equipment_version(pk, _request_id(request.POST.get('version_id')))
    form = DesignerAssignmentForm(request.POST, access=equipment_access(request))
    if form.is_valid():
        try:
            update_equipment(equipment_id=pk, actor=request.user, responsible_designer_id=form.designer_id,
                             version_id=version.pk, expected_revision=_revision(request),
                             expected_equipment_updated_at=_require_equipment_timestamp(request))
        except (RevisionConflict, EquipmentDetailsConflict):
            form.add_error(None, 'Шаблон был изменён другим сотрудником. Проверьте текущее назначение.')
        except ValidationError as exc:
            add_service_errors(form, exc)
        else:
            messages.success(request, 'Ответственный конструктор обновлён.')
            return redirect('equipment:detail', pk=pk)
    return _render_detail(request, equipment, version, designer_form=form)


@login_required
@require_POST
@_require_equipment_permissions(VIEW_TEMPLATES)
def update_icon(request, pk):
    selected_id = _request_id(request.POST.get('version_id'))
    equipment, version = _equipment_version(pk, selected_id)
    if selected_id is None:
        version = equipment.versions.filter(status=Status.DRAFT).first() or version
    equipment_access(request).require_equipment_edit(equipment)
    form = EquipmentIconForm(request.POST, equipment=equipment)
    ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    if form.is_valid():
        try:
            updated = update_equipment(equipment_id=pk, actor=request.user, icon=form.cleaned_data['icon'],
                                       version_id=version.pk, expected_revision=_revision(request),
                                       expected_equipment_updated_at=_require_equipment_timestamp(request))
        except (RevisionConflict, EquipmentDetailsConflict) as exc:
            if ajax:
                return _conflict_response(exc)
            add_service_errors(form, exc)
        except ValidationError as exc:
            add_service_errors(form, exc)
        else:
            if ajax:
                return JsonResponse({'html': render_to_string('equipment/_model_icon.html', {'equipment': updated})})
            return redirect('equipment:detail', pk=pk)
    if ajax:
        return JsonResponse({'errors': form.errors.get_json_data()}, status=400)
    return _render_detail(request, equipment, version, icon_form=form)


def _reference_sections(request):
    activity = request.GET.get('activity', '')
    active_flags = {'active': True, 'archived': False}
    sections = []
    for kind, (model, _, heading) in REFERENCES.items():
        items = model.objects.all()
        if activity in active_flags:
            items = items.filter(is_active=active_flags[activity])
        sections.append({'kind': kind, 'heading': heading, 'items': items})
    return sections, activity


def _render_references(request, **context):
    sections, activity = _reference_sections(request)
    references_url = reverse('equipment:references', query={'activity': activity} if activity else None)
    return render(request, 'equipment/references.html', {
        'sections': sections, 'activity': activity, 'references_url': references_url, **context,
        'can_manage_grade_matches': can_manage_grade_matches(equipment_access(request)),
    })


@login_required
@require_safe
@_require_equipment_permissions(VIEW_TEMPLATES, MANAGE_REFERENCES)
def references(request):
    return _render_references(request)


@login_required
@require_http_methods(['GET', 'HEAD', 'POST'])
@_require_equipment_permissions(VIEW_TEMPLATES, MANAGE_REFERENCES)
def reference_change(request, kind, action, pk=None):
    actions = ('create',) if pk is None else ('edit', 'archive', 'restore')
    if kind not in REFERENCES or action not in actions:
        raise Http404
    model, form_class, _ = REFERENCES[kind]
    item = get_object_or_404(model, pk=pk) if pk is not None else None
    editing = action in ('create', 'edit')
    form = form_class(request.POST if request.method == 'POST' else None, instance=item) if editing else None
    ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' and editing
    error = ''
    if request.method == 'POST' and (form is None or form.is_valid()):
        fields = dict(form.cleaned_data) if form is not None else {'is_active': action == 'restore'}
        if 'icon' not in request.POST:
            fields.pop('icon', None)
        try:
            save_reference(model, pk=pk, actor=request.user, **fields)
        except ValidationError as exc:
            if form is None:
                error = ' '.join(exc.messages)
            else:
                add_service_errors(form, exc)
        else:
            url = reverse('equipment:references', query=request.GET)
            if ajax:
                sections, _ = _reference_sections(request)
                section = next(section for section in sections if section['kind'] == kind)
                return JsonResponse({'url': url, 'html': render_to_string(
                    'equipment/_reference_list.html', {'section': section}, request=request,
                )})
            messages.success(request, 'Изменения справочника сохранены.')
            return redirect(url)
    if request.method == 'POST' and ajax:
        return JsonResponse({'errors': form.errors.get_json_data()}, status=400)

    labels = {'create': 'Создать запись', 'edit': 'Редактировать запись', 'archive': 'Архивировать запись',
              'restore': 'Восстановить запись'}
    return _render_references(request, modal={
        'kind': kind, 'title': labels[action], 'action': action, 'item': item, 'form': form, 'error': error,
    })


@login_required
@require_POST
@_require_equipment_permissions(VIEW_TEMPLATES, MANAGE_REFERENCES)
def create_category(request):
    form = EquipmentCategoryForm(request.POST)
    if form.is_valid():
        try:
            category = save_reference(EquipmentCategory, actor=request.user, **form.cleaned_data)
        except ValidationError as exc:
            add_service_errors(form, exc)
        else:
            return JsonResponse({'id': category.pk, 'name': category.name, 'icon': category.icon}, status=201)
    return JsonResponse({'errors': form.errors.get_json_data()}, status=400)
