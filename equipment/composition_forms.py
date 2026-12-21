import re
from decimal import Decimal

from django import forms
from django.db.models import Q
from django.forms import BaseFormSet, formset_factory

from warehouse.models import GoodsKind, GoodsNomenclature, MetalNomenclature

from .models import AssemblyUnit, Part, ProductionArea, ProductionOperation, PurchasedComponent
from .services.nomenclature import nomenclature_label


class EditorForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if not field.widget.is_hidden:
                css = 'form-select' if isinstance(field.widget, forms.Select) else 'form-control'
                field.widget.attrs.setdefault('class', css)


class PositionForm(EditorForm):
    parent = forms.ChoiceField(label='Размещение', required=False)

    def __init__(self, *args, tree, item=None, parent_id=None, **kwargs):
        self.item = item
        initial = {name: getattr(item, name) for name in self.base_fields if hasattr(item, name) and name != 'parent'}
        initial['parent'] = (getattr(item, self.parent_attr) if item else parent_id) or ''
        super().__init__(*args, initial=initial, **kwargs)
        excluded = set()
        if isinstance(item, AssemblyUnit):
            excluded = {pk for level in tree.branch_levels(item.pk) for pk in level}
        self.fields['parent'].choices = [('', 'Непосредственно в оборудовании'), *(
            (pk, ' / '.join(node.name for node in tree.path(pk))) for pk in tree.order if pk not in excluded
        )]

    def service_fields(self):
        fields = self.cleaned_data.copy()
        fields[self.parent_attr] = int(fields.pop('parent') or 0) or None
        return fields


class AssemblyForm(PositionForm):
    parent_attr = 'parent_id'
    name = forms.CharField(label='Наименование', max_length=150)
    drawing_number = forms.CharField(label='Обозначение чертежа', max_length=100, required=False)
    quantity = forms.IntegerField(label='Количество на родительский объект', min_value=1, initial=1)
    description = forms.CharField(label='Описание', required=False, widget=forms.Textarea(attrs={'rows': 2}))
    notes = forms.CharField(label='Примечания', required=False, widget=forms.Textarea(attrs={'rows': 2}))
    display_order = forms.IntegerField(label='Порядок отображения', min_value=0, initial=0)
    field_order = ('name', 'drawing_number', 'quantity', 'parent', 'display_order', 'description', 'notes')


class NomenclatureForm(PositionForm):
    material = forms.CharField(label='Складская номенклатура', max_length=25, required=False, widget=forms.HiddenInput)
    parent_attr = 'assembly_unit_id'
    goods_only = False

    def __init__(self, *args, item=None, **kwargs):
        super().__init__(*args, item=item, **kwargs)
        metal = getattr(item, 'metal_nomenclature', None)
        goods = getattr(item, 'goods_nomenclature', None)
        self.fields['material'].required = self.goods_only and (item is None or bool(goods))
        self.material_label = nomenclature_label(metal or goods) if metal or goods else ''
        if metal or goods:
            self.initial['material'] = f'metal:{metal.pk}' if metal else f'goods:{goods.pk}'

    def clean_material(self):
        value = self.cleaned_data['material']
        if not value:
            return None
        match = re.fullmatch(r'(metal|goods):([1-9][0-9]{0,18})', value)
        if match and (not self.goods_only or match[1] == 'goods'):
            model = MetalNomenclature if match[1] == 'metal' else GoodsNomenclature
            material = model.objects.filter(pk=int(match[2])).first()
            if material:
                return material
        raise forms.ValidationError('Выберите существующую позицию из результатов поиска.')


class PartForm(NomenclatureForm):
    name = AssemblyForm.base_fields['name']
    drawing_number = AssemblyForm.base_fields['drawing_number']
    quantity = forms.IntegerField(label='Количество', min_value=1, initial=1)
    material_consumption = forms.DecimalField(label='Норма на одну деталь', max_digits=12, decimal_places=3,
                                              min_value=Decimal('0.001'), required=False)
    consumption_unit = forms.ChoiceField(label='Единица нормы', required=False, choices=[('', '—'), *GoodsKind.Unit.choices])
    length_mm = forms.IntegerField(label='Длина заготовки, мм', min_value=1, max_value=999_999_999_999, required=False,
                                   help_text='Для линейного металла. Заполняется отдельно от нормы и сохраняется в метрах.')
    description = AssemblyForm.base_fields['description']
    notes = AssemblyForm.base_fields['notes']
    field_order = ('name', 'drawing_number', 'quantity', 'parent', 'material', 'length_mm', 'material_consumption',
                   'consumption_unit', 'description', 'notes')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['material'].label = 'Исходный материал'

    def clean(self):
        data = super().clean()
        material = data.get('material')
        length = data.get('length_mm')
        norm = data.get('material_consumption')
        unit = data.get('consumption_unit')
        if length is not None:
            if not isinstance(material, MetalNomenclature) or material.kind.name == 'Лист':
                self.add_error('length_mm', 'Длина в миллиметрах доступна для линейной металлической номенклатуры.')
            elif norm is not None or unit:
                self.add_error('length_mm', 'При вводе длины очистите числовую норму и единицу.')
            else:
                data['material_consumption'] = Decimal(length).scaleb(-3)
                data['consumption_unit'] = GoodsKind.Unit.M
        elif norm is not None and not unit:
            self.add_error('consumption_unit', 'Укажите единицу нормы.')
        elif norm is None and unit:
            self.add_error('consumption_unit', 'Укажите норму расхода или очистите единицу.')
        elif unit == GoodsKind.Unit.PCS and isinstance(material, MetalNomenclature):
            self.add_error('consumption_unit', 'Для металлической номенклатуры выберите метры или килограммы.')
        return data

    def service_fields(self):
        fields = super().service_fields()
        fields.pop('length_mm')
        material = fields.pop('material')
        fields['metal_nomenclature_id'] = material.pk if isinstance(material, MetalNomenclature) else None
        fields['goods_nomenclature_id'] = material.pk if isinstance(material, GoodsNomenclature) else None
        return fields


class ComponentForm(NomenclatureForm):
    goods_only = True
    quantity = forms.DecimalField(label='Количество', max_digits=12, decimal_places=3, min_value=Decimal('0.001'))
    notes = forms.CharField(label='Примечание', required=False, widget=forms.Textarea(attrs={'rows': 2}))
    field_order = ('material', 'quantity', 'parent', 'notes')

    def service_fields(self):
        fields = super().service_fields()
        if material := fields.pop('material'):
            fields['goods_nomenclature_id'] = material.pk
        return fields


class OperationForm(EditorForm):
    area = forms.ModelChoiceField(label='Производственный участок', queryset=ProductionArea.objects.none())
    work_description = forms.CharField(label='Описание работы', required=False, widget=forms.Textarea(attrs={'rows': 2}))
    display_order = forms.IntegerField(label='Порядок отображения', required=False, min_value=0)

    def __init__(self, *args, item=None, **kwargs):
        self.item = item
        if item:
            kwargs['initial'] = {'area': item.area_id, 'work_description': item.work_description,
                                 'display_order': item.display_order}
        super().__init__(*args, **kwargs)
        self.fields['area'].queryset = ProductionArea.objects.filter(Q(is_active=True) | Q(pk=getattr(item, 'area_id', None)))

    def service_fields(self):
        fields = {name: self.cleaned_data[name] for name in ('work_description', 'display_order')}
        fields['area_id'] = self.cleaned_data['area'].pk
        return fields


class PartOperations(BaseFormSet):
    def __init__(self, *args, operations, **kwargs):
        self.operations = list(operations)
        super().__init__(*args, initial=[{} for _ in self.operations], **kwargs)

    def get_form_kwargs(self, index):
        kwargs = super().get_form_kwargs(index)
        if index is not None and index < len(self.operations):
            kwargs['item'] = self.operations[index]
        return kwargs

    def clean(self):
        if self.initial_form_count() != len(self.operations) or self.total_form_count() < len(self.operations):
            raise forms.ValidationError('Список операций изменился. Обновите данные.')


def part_operations(data, part):
    operations = list(part.operations.all()) if part else []
    formset = formset_factory(OperationForm, formset=PartOperations, can_delete=True, extra=0,
                              max_num=len(operations) + 100, validate_max=True)
    return formset(data, operations=operations, prefix='operations')
