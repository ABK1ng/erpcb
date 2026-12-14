from django import forms

from warehouse.models import MaterialMark

from .forms import EquipmentCreateForm
from .models import Equipment
from .services.excel_import import PositionCorrection
from .services.excel_import.parser import MAX_ROWS


class EquipmentImportForm(EquipmentCreateForm):
    photo = None

    def clean_name(self):
        name = self.cleaned_data['name']
        if Equipment.objects.filter(name=name).exists():
            raise forms.ValidationError('Оборудование с таким наименованием уже существует.')
        return name

    def details(self):
        data = self.cleaned_data
        return {key: data[key] for key in ('name', 'description', 'notes', 'icon')} | {
            'category': data['category'].pk, 'responsible_designer': self.designer_id,
        }


class ImportCorrectionForm(forms.Form):
    row = forms.IntegerField(min_value=1, max_value=MAX_ROWS)
    kind = forms.ChoiceField(required=False, choices=(
        ('assembly', 'Сборочный узел'), ('part', 'Изготавливаемая деталь'),
        ('purchased', 'Покупное комплектующее'),
    ))
    requires_rework = forms.NullBooleanField()
    excluded = forms.NullBooleanField()
    unlinked = forms.NullBooleanField()
    quantity = forms.CharField(max_length=37, required=False)
    unit = forms.ChoiceField(required=False, choices=(('pcs', 'шт.'), ('m', 'м'), ('kg', 'кг')))
    parent_row = forms.IntegerField(required=False, min_value=0, max_value=MAX_ROWS)
    area_id = forms.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    goods_nomenclature_id = forms.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    metal_nomenclature_id = forms.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    remember_grade = forms.BooleanField(required=False)

    def clean(self):
        data = super().clean()
        links = [data.get(key) for key in ('goods_nomenclature_id', 'metal_nomenclature_id', 'unlinked')]
        if sum(bool(value) for value in links) > 1:
            raise forms.ValidationError('Выберите один вариант складской привязки.')
        return data

    def correction(self):
        return PositionCorrection(**{key: None if value == '' else value
                                     for key, value in self.cleaned_data.items() if key != 'remember_grade'})


class ImportGradeMatchForm(forms.Form):
    source_key = forms.CharField(max_length=300)
    target_mark = forms.ModelChoiceField(
        label='Складская марка',
        queryset=MaterialMark.objects.select_related('material_type'),
        widget=forms.Select(attrs={'class': 'form-select'}),
        empty_label='Выберите складскую марку',
    )
    confirmed = forms.BooleanField(error_messages={'required': 'Подтвердите соответствие марок.'})
