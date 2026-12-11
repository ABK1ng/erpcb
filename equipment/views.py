import re
from functools import wraps

from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Case, Count, Exists, Max, OuterRef, Q, Subquery, When
from django.db.models.functions import Coalesce, Greatest
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .access import equipment_access
from .forms import (
    CatalogFilters, DesignerAssignmentForm, EquipmentCategoryForm, EquipmentCreateForm,
    ProductionAreaForm, add_service_errors,
)
from .models import Equipment, EquipmentCategory, EquipmentVersion, ProductionArea
from .permissions import ASSIGN_DESIGNER, CREATE_TEMPLATES, MANAGE_REFERENCES, VIEW_TEMPLATES
from .services.equipment import create_equipment, update_equipment
from .services.references import save_reference


Status = EquipmentVersion.Status
ACTIVE_STATUSES = (Status.APPROVED, Status.DRAFT, Status.PENDING)
CATALOG_ORDERING = {'name_desc': ('-name', 'pk'), 'recent': ('-last_changed', 'name', 'pk')}
PAGE_SIZE = 24
REFERENCES = {
    'categories': (EquipmentCategory, EquipmentCategoryForm, 'Категории оборудования'),
    'areas': (ProductionArea, ProductionAreaForm, 'Производственные участки'),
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
        form = EquipmentCreateForm(request.POST, access=access, auto_id='create_%s')
        if form.is_valid():
            data = form.cleaned_data
            assignment = {'responsible_designer_id': form.designer_id} if 'responsible_designer' in request.POST else {}
            try:
                version = create_equipment(
                    name=data['name'], category_id=data['category'].pk, actor=request.user,
                    description=data['description'], notes=data['notes'], **assignment,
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
    return render(request, 'equipment/catalog.html', {
        **_catalog_results(request), 'stats': stats, 'has_models': bool(stats['models']), 'create_form': form,
        'can_manage_references': access.allows(MANAGE_REFERENCES),
    })


def _equipment_version(pk, version_id=None):
    equipment = get_object_or_404(Equipment.objects.select_related('category', 'responsible_designer'), pk=pk)
    versions = equipment.versions.defer('excel_import_exclusions')
    if version_id is None:
        version = _ordered_versions(versions).first()
        if version is None:
            raise Http404('У шаблона нет доступных версий.')
    else:
        version = get_object_or_404(versions, pk=version_id)
    return equipment, version


@login_required
@require_safe
@_require_equipment_permissions(VIEW_TEMPLATES)
def detail(request, pk, version_id=None):
    equipment, version = _equipment_version(pk, version_id)
    access = equipment_access(request)
    form = None
    if access.allows(ASSIGN_DESIGNER):
        form = DesignerAssignmentForm(access=access, initial={'responsible_designer': equipment.responsible_designer_id})
    return render(request, 'equipment/detail.html', {'equipment': equipment, 'version': version, 'designer_form': form})


@login_required
@require_POST
@_require_equipment_permissions(VIEW_TEMPLATES, ASSIGN_DESIGNER)
def assign_designer(request, pk):
    equipment, version = _equipment_version(pk)
    form = DesignerAssignmentForm(request.POST, access=equipment_access(request))
    if form.is_valid():
        try:
            update_equipment(equipment_id=pk, actor=request.user, responsible_designer_id=form.designer_id)
        except ValidationError as exc:
            add_service_errors(form, exc)
        else:
            messages.success(request, 'Ответственный конструктор обновлён.')
            return redirect('equipment:detail', pk=pk)
    return render(request, 'equipment/detail.html', {'equipment': equipment, 'version': version, 'designer_form': form})


def _render_references(request, **context):
    activity = request.GET.get('activity', '')
    active_flags = {'active': True, 'archived': False}
    sections = []
    for kind, (model, _, heading) in REFERENCES.items():
        items = model.objects.all()
        if activity in active_flags:
            items = items.filter(is_active=active_flags[activity])
        sections.append({'kind': kind, 'heading': heading, 'items': items})
    references_url = reverse('equipment:references', query={'activity': activity} if activity else None)
    return render(request, 'equipment/references.html', {
        'sections': sections, 'activity': activity, 'references_url': references_url, **context,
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
    error = ''
    if request.method == 'POST' and (form is None or form.is_valid()):
        fields = form.cleaned_data if form is not None else {'is_active': action == 'restore'}
        try:
            save_reference(model, pk=pk, actor=request.user, **fields)
        except ValidationError as exc:
            if form is None:
                error = ' '.join(exc.messages)
            else:
                add_service_errors(form, exc)
        else:
            messages.success(request, 'Изменения справочника сохранены.')
            return redirect(reverse('equipment:references', query=request.GET))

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
            return JsonResponse({'id': category.pk, 'name': category.name}, status=201)
    return JsonResponse({'errors': form.errors.get_json_data()}, status=400)
