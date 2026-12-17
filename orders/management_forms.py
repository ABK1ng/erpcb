from django import forms
from django.core.exceptions import ValidationError

from orders.forms import BootstrapForm


class ManagementForm(BootstrapForm):
    def __init__(self, data, fields, *, initial=None, revision=None, strict=True):
        self.strict = strict
        initial = dict(initial or {})
        if revision is not None:
            initial['revision'] = revision
        super().__init__(data, initial=initial)
        self.fields.update(fields)
        if revision is not None:
            self.fields['revision'] = forms.IntegerField(min_value=1, max_value=2147483647,
                                                        widget=forms.HiddenInput)
        self.style_fields()

    def clean(self):
        data = super().clean()
        if self.strict and (self.data.keys() - self.fields.keys() - {'csrfmiddlewaretoken'} or any(
            len(values) != 1 and not isinstance(self.fields.get(name), forms.MultipleChoiceField)
            for name, values in self.data.lists()
        )):
            raise ValidationError('Запрос содержит недопустимые поля.')
        return data


def select(label, options, *, multiple=False, required=True, coerce=int, empty='Выберите'):
    if multiple:
        return forms.TypedMultipleChoiceField(label=label, choices=list(options), coerce=coerce, required=required,
                                              widget=forms.SelectMultiple(attrs={'size': 6}))
    return forms.TypedChoiceField(label=label, choices=[('', empty), *options], coerce=coerce,
                                  required=required, empty_value=None)


def string(value):
    return value


def note(label, required=True):
    return forms.CharField(label=label, widget=forms.Textarea(attrs={'rows': 3}), required=required)


def toggle(label):
    return forms.BooleanField(label=label, required=False, widget=forms.CheckboxInput)


def calendar_day(label='Дата', *, required=True):
    from datetime import date

    from django.core.validators import MaxValueValidator, MinValueValidator

    return forms.DateField(label=label, required=required, input_formats=['%Y-%m-%d'],
                           validators=[MinValueValidator(date(2, 1, 1)), MaxValueValidator(date(9998, 12, 31))],
                           widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}))


def timestamp(label):
    return forms.DateTimeField(label=label, input_formats=['%Y-%m-%dT%H:%M'],
                               widget=forms.DateTimeInput(format='%Y-%m-%dT%H:%M', attrs={'type': 'datetime-local'}))


def clock(label):
    return forms.TimeField(label=label, input_formats=['%H:%M'],
                           widget=forms.TimeInput(format='%H:%M', attrs={'type': 'time'}))

