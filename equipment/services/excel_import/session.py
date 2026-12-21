from dataclasses import asdict
from datetime import timedelta
from decimal import Decimal

from django.http import Http404
from django.utils import timezone

from equipment.models import ExcelImportSession, ProductionArea
from equipment.services.nomenclature import GOODS_RELATED, nomenclature_snapshot
from warehouse.models import GoodsNomenclature, MetalNomenclature

from .corrections import PositionCorrection
from .matching import MetalDescription
from .parser import Diagnostic, SourceRow, WorkbookRows
from .validation import ImportAnalysis, Position, PurchasedDescendant


def decode_analysis(data, owner_id):
    """Восстановить типизированный анализ из JSON, записанного сервером."""
    data = {**data, 'owner_id': owner_id}
    workbook = data['workbook']
    if workbook:
        data['workbook'] = WorkbookRows(
            **{**workbook, 'rows': tuple(SourceRow(**row) for row in workbook['rows']),
               **_diagnostics(workbook)},
        )
    data.update(_diagnostics(data))
    for key in ('service_rows', 'deletion_rows', 'excluded_rows'):
        data[key] = tuple(SourceRow(**row) for row in data[key])
    data['purchased_descendants'] = tuple(
        PurchasedDescendant(**{**item, 'source': SourceRow(**item['source'])})
        for item in data['purchased_descendants']
    )
    data['corrections'] = tuple(PositionCorrection(**item) for item in data['corrections'])
    data['positions'] = tuple(_decode_position(item) for item in data['positions'])
    return ImportAnalysis(**data)


def _diagnostics(data):
    return {key: tuple(Diagnostic(**item) for item in data[key]) for key in ('warnings', 'errors')}


def _decode_position(item):
    position = {**item, 'source': SourceRow(**item['source']),
                'operations': tuple(map(tuple, item['operations']))}
    for field in ('quantity', 'consumption'):
        if position[field] is not None:
            position[field] = Decimal(position[field])
    if metal := item['metal']:
        position['metal'] = MetalDescription(**{
            **metal, 'dimensions': tuple(map(Decimal, metal['dimensions'])), 'standards': tuple(metal.get('standards', ())),
        })
    if correction := item['correction']:
        position['correction'] = PositionCorrection(**correction)
    return Position(**position)


def expiration_cutoff():
    return timezone.now() - timedelta(hours=24)


def active_sessions():
    return ExcelImportSession.objects.filter(touched_at__gt=expiration_cutoff())


def touch_session(pk, owner_id):
    sessions = active_sessions().filter(pk=pk, owner_id=owner_id)
    # UPDATE первым запросом берёт блокировку записи и на SQLite.
    if not sessions.update(touched_at=timezone.now()):
        raise Http404('Сессия импорта недоступна или срок её хранения истёк.')
    session = sessions.defer('workbook').first()
    if session is None:
        raise Http404('Сессия импорта недоступна или срок её хранения истёк.')
    return session


def reference_objects(analysis):
    positions = analysis.positions
    return {
        'areas': ProductionArea.objects.in_bulk({pk for item in positions for pk, _ in item.operations}),
        'goods': GoodsNomenclature.objects.select_related(*GOODS_RELATED).in_bulk({
            item.nomenclature_id for item in positions if item.nomenclature_type == 'goods'
        }),
        'metal': MetalNomenclature.objects.select_related('kind', 'mark', 'type').in_bulk({
            item.nomenclature_id for item in positions if item.nomenclature_type == 'metal'
        }),
    }


def reference_snapshot(objects, form=None, *, equipment=None):
    category = form.cleaned_data['category'] if form is not None else equipment.category
    designer = form.cleaned_data['responsible_designer'] if form is not None else equipment.responsible_designer
    return {
        'category': [category.pk, category.name, category.icon],
        'designer': [designer.pk, str(designer)] if designer else None,
        'areas': {str(pk): [area.name, area.code, area.is_active, area.icon]
                  for pk, area in objects['areas'].items()},
        **{kind: {str(pk): nomenclature_snapshot(item) for pk, item in objects[kind].items()}
           for kind in ('goods', 'metal')},
    }


def set_analysis(session, analysis, references):
    session.analysis = asdict(analysis)
    session.references = references
