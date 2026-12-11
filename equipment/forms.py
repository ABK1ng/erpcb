from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import NON_FIELD_ERRORS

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


class EquipmentCreateForm(DesignerAssignmentForm):
    name = forms.CharField(
        label='Наименование оборудования', max_length=Equipment._meta.get_field('name').max_length,
        widget=forms.TextInput(attrs={'class': 'form-control'}),
    )
    category = forms.ModelChoiceField(
        label='Категория', queryset=EquipmentCategory.objects.filter(is_active=True),
        empty_label='Выберите категорию', widget=forms.Select(attrs={'class': 'form-select'}),
    )
    description = forms.CharField(label='Описание', required=False, widget=forms.Textarea(attrs={
        'class': 'form-control', 'rows': 3,
    }))
    notes = forms.CharField(label='Примечания', required=False, widget=forms.Textarea(attrs={
        'class': 'form-control', 'rows': 2,
    }))
    field_order = ('name', 'category', 'responsible_designer', 'description', 'notes')

    def __init__(self, *args, access, **kwargs):
        super().__init__(*args, access=access, **kwargs)
        default = object()
        self.initial['responsible_designer'] = access.initial_responsible(default, default=default)


class EquipmentCategoryForm(forms.ModelForm):
    class Meta:
        model = EquipmentCategory
        fields = ('name', 'description')
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
        }
        error_messages = {'name': {'unique': 'Категория с таким наименованием уже существует.'}}


class ProductionAreaForm(forms.ModelForm):
    class Meta:
        model = ProductionArea
        fields = ('name', 'code', 'description')
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'code': forms.TextInput(attrs={'class': 'form-control'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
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
