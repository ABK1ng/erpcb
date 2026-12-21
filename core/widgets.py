from django import forms
from django.template.loader import render_to_string

from .icon_catalog import ICON_GROUPS
from .icons import ICON_INDEX, Icon, resolve_icon


class IconPicker(forms.Select):
    def __init__(self, *, fallback=Icon.SETTINGS, source='', default_label='Стандартная иконка'):
        super().__init__(attrs={'class': 'form-select', 'data-icon-value': ''})
        self.fallback = resolve_icon(fallback)
        self.source = source
        self.default_label = default_label

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        if value in ('', None):
            label = self.default_label
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if info := ICON_INDEX.get(str(value)):
            option['attrs']['data-group'] = info.group
            option['attrs']['data-keywords'] = info.keywords
        return option

    def render(self, name, value, attrs=None, renderer=None):
        return render_to_string('widgets/icon_picker.html', {
            'select': super().render(name, value, attrs, renderer),
            'picker_id': (attrs or {}).get('id', name),
            'fallback': self.fallback,
            'source': self.source,
            'groups': [(key, label) for key, label, _ in ICON_GROUPS],
        })
