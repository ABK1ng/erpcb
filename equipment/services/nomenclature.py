from itertools import islice

from equipment.access import EquipmentAccess
from equipment.models import EquipmentVersion
from equipment.permissions import CREATE_TEMPLATES, EDIT_ASSIGNED, VIEW_TEMPLATES
from warehouse.models import GoodsNomenclature, MetalNomenclature

from .validation import _get_position


def search_nomenclature(*, actor, query, version_id=None):
    """Найти складские позиции для нового шаблона или доступного черновика."""
    access = EquipmentAccess.for_user(actor)
    if version_id is None:
        access.require(CREATE_TEMPLATES)
    else:
        access.require(VIEW_TEMPLATES)
        version = _get_position(EquipmentVersion.objects.select_related('equipment'), version_id)
        access.require_version(EDIT_ASSIGNED, version)

    terms = query.casefold().split()
    if not terms:
        return ()
    matches = []
    for kind, items in (
        ('metal', MetalNomenclature.objects.select_related('kind', 'type', 'mark')),
        ('goods', GoodsNomenclature.objects.select_related('kind', 'spec__kind', 'spec__mark')),
    ):
        named = ((item.pk, item.name_display) for item in items.order_by('pk').iterator())
        matches.extend(
            (kind, pk, name) for pk, name in islice(
                ((pk, name) for pk, name in named if all(term in name.casefold() for term in terms)), 20,
            )
        )
    return tuple(matches)
