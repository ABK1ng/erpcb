from django import forms
from django.core.exceptions import ValidationError
from django.db.models import F

from equipment.models import EquipmentVersion
from orders.models import ProductionOrder
from warehouse.models import Order


class BootstrapForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()

    def style_fields(self):
        for field in self.fields.values():
            if not field.widget.is_hidden:
                if isinstance(field.widget, forms.CheckboxInput):
                    field.widget.attrs['class'] = 'form-check-input'
                else:
                    field.widget.attrs['class'] = ('form-select' if isinstance(field.widget, forms.Select)
                                                   else 'form-control')


def choices(label, values):
    return forms.ChoiceField(label=label, choices=[('', 'Все'), *values], required=False)


class CatalogFilters(BootstrapForm):
    SORTS = {
        'recent': ('Новые первыми', ('-created_at', '-pk')),
        'number': ('По номеру', ('warehouse_order__number', 'pk')),
        'equipment': ('По оборудованию', ('equipment_name', 'pk')),
        'shipping': ('По сроку отгрузки', (F('planned_shipping').asc(nulls_last=True), 'pk')),
    }
    q = forms.CharField(label='Поиск', required=False, max_length=255)
    status = choices('Статус', ProductionOrder.Status.choices)
    equipment = choices('Оборудование', ())
    purpose = choices('Назначение', ProductionOrder.Purpose.choices)
    sort = forms.ChoiceField(label='Сортировка', required=False)

    def __init__(self, data, *, equipment, shipping):
        super().__init__(data or None)
        self.fields['equipment'].choices = [('', 'Все'), *equipment]
        self.fields['sort'].choices = [(key, label) for key, (label, _) in self.SORTS.items()
                                       if key != 'shipping' or shipping]


class CommandForm(BootstrapForm):
    def clean(self):
        data = super().clean()
        if self.data.keys() - self.fields.keys() - {'csrfmiddlewaretoken'} or any(
            len(values) != 1 for _, values in self.data.lists()
        ):
            raise ValidationError('Запрос содержит недопустимые поля.')
        return data


class DetailsFields(CommandForm):
    customer = forms.CharField(label='Заказчик', max_length=255, required=False)
    planned_shipping = forms.DateField(
        label='Плановая дата отгрузки', required=False, input_formats=['%Y-%m-%d'],
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
    )
    notes = forms.CharField(label='Примечание', required=False, widget=forms.Textarea(attrs={'rows': 3}))

    def clean(self):
        data = super().clean()
        purpose = data.get('purpose', self.initial.get('purpose'))
        if purpose == ProductionOrder.Purpose.CUSTOMER and 'planned_shipping' in data and not data['planned_shipping']:
            self.add_error('planned_shipping', 'Укажите плановую дату отгрузки для заказа под заказчика.')
        return data


class CreateOrderForm(DetailsFields):
    number = forms.CharField(label='Номер заказа', max_length=Order._meta.get_field('number').max_length)
    equipment = forms.TypedChoiceField(label='Оборудование', coerce=int)
    version = forms.TypedChoiceField(label='Утверждённая версия', coerce=int, required=False, empty_value=None)
    purpose = forms.ChoiceField(label='Назначение', choices=ProductionOrder.Purpose.choices)
    field_order = ('number', 'equipment', 'version', 'purpose', 'customer', 'planned_shipping', 'notes')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        versions = EquipmentVersion.objects.filter(status=EquipmentVersion.Status.APPROVED).order_by(
            'equipment__name',
        ).values_list('equipment_id', 'equipment__name', 'pk', 'number')
        self.version_map = {str(equipment): {'id': version, 'number': number, 'name': name}
                            for equipment, name, version, number in versions}
        self.fields['equipment'].choices = [('', 'Выберите оборудование'), *(
            (equipment, item['name']) for equipment, item in self.version_map.items()
        )]
        self.fields['version'].choices = [('', 'Активная утверждённая версия'), *(
            (item['id'], f"{item['name']} · {item['number']}") for item in self.version_map.values()
        )]

    def clean(self):
        data = super().clean()
        if data.get('equipment') and data.get('version'):
            if self.version_map[str(data['equipment'])]['id'] != data['version']:
                self.add_error('version', 'Выберите утверждённую версию указанного оборудования.')
        return data


class RevisionForm(CommandForm):
    revision = forms.IntegerField(min_value=1, max_value=2147483647, widget=forms.HiddenInput)


class EditOrderForm(DetailsFields, RevisionForm):
    pass


class ConvertOrderForm(RevisionForm):
    reason = forms.CharField(label='Причина перевода', widget=forms.Textarea(attrs={'rows': 3}))
