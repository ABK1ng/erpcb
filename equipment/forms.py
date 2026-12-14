from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import NON_FIELD_ERRORS
from django.db.models import Q

from core.icons import Icon, icon_choices
from core.widgets import IconPicker

from .access import eligible_designers
from .models import Equipment, EquipmentCategory, EquipmentVersion, ProductionArea
from .permissions import ASSIGN_DESIGNER


CATALOG_SORTS = (
    ('name', 'Название (А–Я)'),
    ('name_desc', 'Название (Я–А)'),
    ('recent', 'Сначала изменённые'),
)


class CatalogFilters(forms.Form):
    q = forms.CharField(label='Поиск', required=False, max_length=150, widget=forms.TextInput(attrs={
        'type': 'search', 'class': 'form-control', 'placeholder': 'Наименование оборудования',
    }))
    category = forms.ModelChoiceField(
        label='Категория', queryset=EquipmentCategory.objects.all(), required=False,
        empty_label='Все категории', widget=forms.Select(attrs={'class': 'form-select'}),
    )
    status = forms.ChoiceField(
        label='Статус версии', required=False, widget=forms.Select(attrs={'class': 'form-select'}),
        choices=[('', 'Текущие версии'), *EquipmentVersion.Status.choices],
    )
    designer = forms.ModelChoiceField(
        label='Ответственный', queryset=get_user_model().objects.none(), required=False,
        empty_label='Все ответственные', widget=forms.Select(attrs={'class': 'form-select'}),
    )
    sort = forms.ChoiceField(
        label='Сортировка', required=False, choices=CATALOG_SORTS,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        assigned = Equipment.objects.filter(versions__isnull=False).order_by().values('responsible_designer_id')
        self.fields['designer'].queryset = eligible_designers().filter(pk__in=assigned)


class DesignerAssignmentForm(forms.Form):
    responsible_designer = forms.ModelChoiceField(
        label='Ответственный конструктор', queryset=get_user_model().objects.none(), required=False,
        empty_label='Без ответственного', widget=forms.Select(attrs={'class': 'form-select'}),
        error_messages={'invalid_choice': 'Выберите доступного для назначения сотрудника.'},
    )

    def __init__(self, *args, access, **kwargs):
        super().__init__(*args, **kwargs)
        candidates = eligible_designers()
        if not access.allows(ASSIGN_DESIGNER):
            default = object()
            candidates = candidates.filter(pk=access.initial_responsible(default, default=default))
        self.fields['responsible_designer'].queryset = candidates

    @property
    def designer_id(self):
        designer = self.cleaned_data['responsible_designer']
        return designer.pk if designer is not None else None


class CategorySelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if hasattr(value, 'instance'):
            option['attrs']['data-icon'] = value.instance.icon
        return option


def equipment_icon_picker(*, source=''):
    return IconPicker(source=source, default_label='Использовать иконку категории')


class EquipmentIconForm(forms.Form):
    icon = forms.ChoiceField(label='Иконка оборудования', choices=[('', ''), *icon_choices()], required=False,
                             widget=equipment_icon_picker())

    def __init__(self, *args, equipment, **kwargs):
        super().__init__(*args, initial={'icon': equipment.icon}, **kwargs)
        self.fields['icon'].widget.fallback = equipment.category.icon or Icon.SETTINGS


class EquipmentCreateForm(DesignerAssignmentForm):
    name = forms.CharField(
        label='Наименование оборудования', max_length=Equipment._meta.get_field('name').max_length,
        widget=forms.TextInput(attrs={'class': 'form-control'}),
    )
    category = forms.ModelChoiceField(
        label='Категория', queryset=EquipmentCategory.objects.filter(is_active=True),
        empty_label='Выберите категорию', widget=CategorySelect(attrs={'class': 'form-select'}),
    )
    icon = forms.ChoiceField(label='Иконка оборудования', choices=[('', ''), *icon_choices()], required=False,
                             widget=equipment_icon_picker(source='#create_category'))
    description = forms.CharField(label='Описание', required=False, widget=forms.Textarea(attrs={
        'class': 'form-control', 'rows': 3,
    }))
    notes = forms.CharField(label='Примечания', required=False, widget=forms.Textarea(attrs={
        'class': 'form-control', 'rows': 2,
    }))
    photo = forms.FileField(label='Основная фотография', required=False, widget=forms.FileInput(attrs={
        'class': 'form-control', 'accept': 'image/jpeg,image/png,image/webp', 'data-photo-input': '',
    }), help_text='JPEG, PNG или WebP, до 10 МБ.')
    field_order = ('name', 'category', 'icon', 'responsible_designer', 'description', 'notes', 'photo')

    def __init__(self, *args, access, **kwargs):
        super().__init__(*args, access=access, **kwargs)
        default = object()
        self.initial.setdefault('responsible_designer', access.initial_responsible(default, default=default))


class EquipmentDetailsForm(EquipmentCreateForm):
    remove_photo = forms.BooleanField(label='Удалить текущую фотографию', required=False, widget=forms.CheckboxInput(
        attrs={'class': 'form-check-input', 'data-remove-photo': ''},
    ))

    def __init__(self, *args, access, equipment, version, **kwargs):
        super().__init__(*args, access=access, initial={
            'name': equipment.name, 'category': equipment.category_id, 'icon': equipment.icon,
            'responsible_designer': equipment.responsible_designer_id,
            'description': version.description, 'notes': version.notes,
        }, **kwargs)
        self.fields['category'].queryset = EquipmentCategory.objects.filter(
            Q(is_active=True) | Q(pk=equipment.category_id),
        )
        if access.allows(ASSIGN_DESIGNER):
            if equipment.responsible_designer_id:
                field = self.fields['responsible_designer']
                field.queryset = field.queryset | get_user_model().objects.filter(pk=equipment.responsible_designer_id)
        else:
            del self.fields['responsible_designer']
        if not equipment.photo:
            del self.fields['remove_photo']

    def clean(self):
        data = super().clean()
        if data.get('photo') and data.get('remove_photo'):
            self.add_error('photo', 'Выберите замену или удаление фотографии.')
        return data


class EquipmentCopyForm(DesignerAssignmentForm):
    name = EquipmentCreateForm.base_fields['name']
    category = EquipmentCreateForm.base_fields['category']
    field_order = ('name', 'category', 'responsible_designer')

    def __init__(self, *args, access, equipment, **kwargs):
        default = object()
        super().__init__(*args, access=access, initial={
            'category': equipment.category_id, 'responsible_designer': access.initial_responsible(default, default=default),
        }, **kwargs)


class EquipmentCategoryForm(forms.ModelForm):
    class Meta:
        model = EquipmentCategory
        fields = ('name', 'description', 'icon')
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
            'icon': IconPicker(fallback=Icon.CATEGORY),
        }
        error_messages = {'name': {'unique': 'Категория с таким наименованием уже существует.'}}


class ProductionAreaForm(forms.ModelForm):
    class Meta:
        model = ProductionArea
        fields = ('name', 'code', 'description', 'icon')
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'code': forms.TextInput(attrs={'class': 'form-control'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
            'icon': IconPicker(fallback=Icon.TOOLS),
        }
        help_texts = {'code': 'Латинские буквы, цифры, дефисы или подчёркивания. Сохраняется после создания.'}
        error_messages = {'code': {'unique': 'Участок с таким кодом уже существует.'}}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            del self.fields['code']


def add_service_errors(form, error):
    errors = getattr(error, 'error_dict', {NON_FIELD_ERRORS: error})
    for field, messages in errors.items():
        form.add_error(field if field in form.fields else None, messages)
