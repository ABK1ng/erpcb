import re
from collections import defaultdict

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import FieldDoesNotExist
from django.core.paginator import Paginator
from django.db.models import Exists, OuterRef, Value
from django.db.models.functions import Coalesce, NullIf
from django.shortcuts import get_object_or_404, render
from django.utils import formats, timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from core.icons import ICON_INDEX
from warehouse.models import GoodsKind, GoodsNomenclature, MetalNomenclature

from .models import AssemblyUnit, Equipment, EquipmentCategory, EquipmentChangeLog, EquipmentVersion, Part, ProductionArea
from .models import ProductionOperation, PurchasedComponent
from .permissions import VIEW_HISTORY, VIEW_TEMPLATES
from .services.history import equipment_history_query
from .services.excel_import.comparison import FIELDS, STATUSES
from .views import _require_equipment_permissions


ACTIONS = {
    'create_equipment': 'Создание оборудования',
    'update_equipment': 'Изменение реквизитов оборудования',
    'update_version_details': 'Изменение реквизитов версии',
    'assign_designer': 'Назначение ответственного',
    'update_photo': 'Изменение фотографии',
    'add': 'Добавление позиции',
    'update': 'Изменение позиции',
    'move': 'Перемещение позиции',
    'delete': 'Удаление позиции',
    'submit': 'Отправка на согласование',
    'approve': 'Утверждение',
    'return': 'Возврат на доработку',
    'archive': 'Архивирование',
    'delete_draft': 'Удаление черновика',
    'create_version': 'Создание новой версии',
    'copy_equipment': 'Копирование оборудования',
    'copy_composition': 'Копирование состава',
    'import_excel': 'Импорт из Excel',
    'replace_draft_excel': 'Обновление черновика из Excel',
    'create_version_excel': 'Создание технической версии из Excel',
}
OBJECT_MODELS = {
    model._meta.model_name: model
    for model in (Equipment, EquipmentVersion, AssemblyUnit, Part, PurchasedComponent, ProductionOperation)
}
FIELD_LABELS = {
    'assemblies': 'Сборочные узлы', 'parts': 'Детали', 'components': 'Комплектующие',
    'operations': 'Производственные операции', 'excluded_rows': 'Исключённые строки',
    'corrected_rows': 'Исправленные строки', 'imported_positions': 'Импортированные позиции',
    'source_version_id': 'Исходная версия', 'source_number': 'Номер исходной версии',
    'filename': 'Имя файла', 'warnings': 'Предупреждения',
    'row': 'Строка', 'message': 'Сообщение', 'number': 'Номер',
    'photo': 'Фотография',
}
REFERENCE_MODELS = {
    'category_id': EquipmentCategory, 'responsible_designer_id': get_user_model(),
    'submitted_by_id': get_user_model(), 'approved_by_id': get_user_model(),
    'returned_by_id': get_user_model(), 'archived_by_id': get_user_model(),
    'parent_id': AssemblyUnit, 'assembly_unit_id': AssemblyUnit, 'part_id': Part,
    'area_id': ProductionArea, 'goods_nomenclature_id': GoodsNomenclature,
    'metal_nomenclature_id': MetalNomenclature, 'source_version_id': EquipmentVersion,
}


class HistoryFilters(forms.Form):
    q = forms.CharField(label='Наименование объекта', required=False, max_length=150,
                        widget=forms.SearchInput(attrs={'class': 'form-control'}))
    version = forms.ChoiceField(label='Версия', required=False, widget=forms.Select(attrs={'class': 'form-select'}))
    actor = forms.ChoiceField(label='Сотрудник', required=False, widget=forms.Select(attrs={'class': 'form-select'}))
    action = forms.ChoiceField(label='Действие', required=False, widget=forms.Select(attrs={'class': 'form-select'}))
    date_from = forms.DateField(label='С даты', required=False,
                                widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}))
    date_to = forms.DateField(label='По дату включительно', required=False,
                              widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}))

    def __init__(self, *args, entries, **kwargs):
        super().__init__(*args, **kwargs)
        versions = entries.exclude(display_version_number__isnull=True).order_by('display_version_number').values_list(
            'display_version_number', flat=True,
        ).distinct()
        actors = {}
        for actor_id, name in entries.order_by('actor_full_name').values_list('actor_id', 'actor_full_name').distinct():
            token = f'id:{actor_id}' if actor_id else f'name:{name}'
            actors.setdefault(token, name)
        actions = entries.order_by().values_list('action', flat=True).distinct()
        self.fields['version'].choices = [('', 'Все версии'), *((number, number) for number in versions)]
        self.fields['actor'].choices = [('', 'Все сотрудники'), *actors.items()]
        self.fields['action'].choices = [('', 'Все действия'), *sorted(
            ((action, ACTIONS.get(action, 'Другое действие')) for action in actions), key=lambda choice: choice[1],
        )]

    def clean(self):
        data = super().clean()
        start, end = data.get('date_from'), data.get('date_to')
        if start and end and start > end:
            raise forms.ValidationError('Дата начала периода должна быть не позже даты окончания.')
        return data

    def filter_entries(self, entries):
        if not self.is_valid():
            return entries.none()
        data = self.cleaned_data
        for term in data['q'].split():
            entries = entries.filter(object_name__iregex=re.escape(term))
        if number := data['version']:
            entries = entries.filter(display_version_number=number)
        if actor := data['actor']:
            kind, identifier = actor.split(':', 1)
            entries = entries.filter(actor_id=identifier) if kind == 'id' else entries.filter(
                actor__isnull=True, actor_full_name=identifier,
            )
        if action := data['action']:
            entries = entries.filter(action=action)
        if start := data['date_from']:
            entries = entries.filter(created_at__date__gte=start)
        if end := data['date_to']:
            entries = entries.filter(created_at__date__lte=end)
        return entries


def _object_label(entry):
    model = OBJECT_MODELS.get(entry.object_type)
    return str(model._meta.verbose_name).capitalize() if model else 'Объект'


def _entry_labels(entry):
    return {'entry': entry, 'action_label': ACTIONS.get(entry.action, 'Другое действие'),
            'object_label': _object_label(entry)}


def _field_label(model, key):
    if key in FIELD_LABELS:
        return FIELD_LABELS[key]
    if model is not None:
        try:
            return str(model._meta.get_field(key).verbose_name).capitalize()
        except FieldDoesNotExist:
            pass
    return 'Дополнительное значение'


def _reference_labels(entries, values):
    ids_by_model = defaultdict(set)
    for row in values:
        for key, value in row.items():
            if key in REFERENCE_MODELS and type(value) is int:
                ids_by_model[REFERENCE_MODELS[key]].add(value)
    labels = {}
    for model, ids in ids_by_model.items():
        archived_names = entries.filter(object_type=model._meta.model_name, object_id__in=ids).values_list(
            'object_id', 'object_name',
        )
        for pk, name in archived_names:
            labels.setdefault((model, pk), name)
        for pk, item in model.objects.in_bulk(ids).items():
            labels.setdefault((model, pk), str(item))
    return labels


def _format_value(key, value, references):
    if value is None or value == '':
        return '—'
    if isinstance(value, bool):
        return 'Да' if value else 'Нет'
    if key in REFERENCE_MODELS and type(value) is int:
        return references.get((REFERENCE_MODELS[key], value), f'Запись №{value}')
    if key == 'icon':
        icon = ICON_INDEX.get(value)
        return icon.title if icon else 'Иконка из прежней настройки'
    if key == 'status':
        return dict(EquipmentVersion.Status.choices).get(value, 'Неизвестный статус')
    if key in ('unit', 'consumption_unit'):
        return dict(GoodsKind.Unit.choices).get(value, 'Неизвестная единица')
    if key == 'photo':
        return {'upload': 'Загружена', 'replace': 'Заменена', 'remove': 'Удалена', 'copy': 'Скопирована'}.get(value, 'Изменена')
    if key.endswith('_at') and isinstance(value, str) and (date := parse_datetime(value)):
        return formats.date_format(timezone.template_localtime(date), 'd.m.Y H:i')
    if isinstance(value, list):
        return '\n'.join(_format_value(key, item, references) for item in value) or '—'
    if isinstance(value, dict):
        if key == 'warnings' and 'message' in value:
            return f"Строка {value['row']}. {value['message']}" if value.get('row') else value['message']
        return '\n'.join(f'{_field_label(None, field)} · {_format_value(field, item, references)}'
                         for field, item in value.items()) or '—'
    return str(value)


def _entries(request, pk):
    return equipment_history_query(equipment_id=pk, actor=request.user).annotate(
        display_version_number=Coalesce(NullIf('version_number', Value('')), 'version__number'),
    )


def _history_context(request, pk):
    entries = _entries(request, pk)
    equipment = get_object_or_404(Equipment, pk=pk)
    filters = HistoryFilters(request.GET, entries=entries)
    filtered = filters.filter_entries(entries).defer('old_values', 'new_values', 'comment')
    page = Paginator(filtered, 25).get_page(request.GET.get('page'))
    return {'equipment': equipment, 'filters': filters, 'page': page,
            'rows': [_entry_labels(entry) for entry in page]}


@login_required
@require_safe
@never_cache
@_require_equipment_permissions(VIEW_TEMPLATES, VIEW_HISTORY)
def history(request, pk):
    context = _history_context(request, pk)
    context['has_versions'] = context['equipment'].versions.exists()
    return render(request, 'equipment/history.html', context)


@login_required
@require_safe
@never_cache
@_require_equipment_permissions(VIEW_TEMPLATES, VIEW_HISTORY)
def history_results(request, pk):
    return render(request, 'equipment/_history_results.html', _history_context(request, pk))


@login_required
@require_safe
@never_cache
@_require_equipment_permissions(VIEW_TEMPLATES, VIEW_HISTORY)
def history_entry(request, pk, entry_id):
    entries = _entries(request, pk)
    entry = get_object_or_404(entries.select_related('equipment'), pk=entry_id)
    old, new = entry.old_values, entry.new_values
    references = _reference_labels(entries, (old, new))
    model = OBJECT_MODELS.get(entry.object_type)
    changes = [
        (_field_label(model, key), _format_value(key, old.get(key), references),
         _format_value(key, new.get(key), references))
        for key in dict.fromkeys((*old, *new)) if key != 'comparison' and old.get(key) != new.get(key)
    ]
    template = ('equipment/_history_entry.html' if request.headers.get('X-Requested-With') == 'XMLHttpRequest'
                else 'equipment/history_entry.html')
    return render(request, template, {
        **_entry_labels(entry), 'changes': changes, 'comparison': new.get('comparison'),
        'comparison_fields': FIELDS, 'comparison_statuses': STATUSES,
    })


@login_required
@require_safe
@never_cache
@_require_equipment_permissions(VIEW_TEMPLATES, VIEW_HISTORY)
def deleted_draft_histories(request):
    models = Equipment.objects.filter(
        ~Exists(EquipmentVersion.objects.filter(equipment_id=OuterRef('pk'))),
        Exists(EquipmentChangeLog.objects.filter(equipment_id=OuterRef('pk'), action='delete_draft')),
    )
    query = request.GET.get('q', '')[:150].strip()
    for term in query.split():
        models = models.filter(name__iregex=re.escape(term))
    page = Paginator(models.only('name').order_by('name', 'pk'), 25).get_page(request.GET.get('page'))
    template = ('equipment/_deleted_draft_results.html' if request.headers.get('X-Requested-With') == 'XMLHttpRequest'
                else 'equipment/deleted_draft_histories.html')
    return render(request, template, {'page': page, 'query': query})
