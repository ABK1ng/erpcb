from django import template


register = template.Library()

METAL_ICONS = {
    'Лист': 'ti-file',
    'Труба': 'ti-circle-dotted',
    'Профиль': 'ti-square',
    'Круг': 'ti-metal-circle-filled',
    'Квадрат': 'ti-metal-square-filled',
    'Шестигранник': 'ti-hexagon',
    'Уголок': 'ti-corner-down-left',
}

GOODS_ICONS = {
    'крепёж': 'ti-nut',
    'крепеж': 'ti-nut',
    'датчик': 'ti-radar',
    'шланг': 'ti-ruler-measure',
    'инструмент': 'ti-tools',
    'средства защиты': 'ti-shield-check',
    'абразивы': 'ti-disc',
}


@register.simple_tag
def metal_kind_icons():
    return METAL_ICONS.items()


@register.simple_tag
def item_kind_icon(nomenclature, category):
    kind = nomenclature.kind.name.strip()
    if category == 'metal':
        return METAL_ICONS.get(kind.capitalize(), 'ti-dimensions')

    kind = kind.casefold()
    name = nomenclature.name_display.casefold()
    if any(term in name or term in kind for term in ('перчат', 'рукавиц')):
        return 'glove'
    return GOODS_ICONS.get(kind, 'ti-ruler-measure' if nomenclature.unit == 'm' else 'ti-package')
