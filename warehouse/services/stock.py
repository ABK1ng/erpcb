"""Остатки по точному ключу номенклатуры, в том числе отдельные длины металла."""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Count, Q, Sum

from warehouse.models import GoodsKind, GoodsPiece, MetalPiece


def metal_stock_pieces(warehouses):
    return MetalPiece.objects.filter(
        Q(length_mm__gt=0) | Q(length_mm__isnull=True, width_mm__gt=0, height_mm__gt=0),
        warehouse__in=warehouses,
    )


def goods_stock_pieces(warehouses):
    return GoodsPiece.objects.filter(
        Q(length_mm__gt=0, nomenclature__kind__unit=GoodsKind.Unit.M)
        | Q(quantity__gt=0, nomenclature__kind__unit__in=(GoodsKind.Unit.PCS, GoodsKind.Unit.KG)),
        issued_to__isnull=True, issued_at__isnull=True, warehouse__in=warehouses,
    )


def metal_balances(warehouses, nomenclature_ids):
    rows = metal_stock_pieces(warehouses).filter(
        nomenclature_id__in=nomenclature_ids,
    ).order_by().values('nomenclature_id', 'length_mm').annotate(
        count=Count('pk'), weight=Sum('weight_kg'), weighed=Count('weight_kg'),
    )
    result = defaultdict(list)
    for row in rows:
        result[row['nomenclature_id']].append(row)
    return result


def goods_balances(warehouses, nomenclature_ids):
    rows = goods_stock_pieces(warehouses).filter(
        nomenclature_id__in=nomenclature_ids,
    ).order_by().values('nomenclature_id').annotate(quantity=Sum('quantity'), length_mm=Sum('length_mm'))
    return {
        row['nomenclature_id']: (
            Decimal(row['length_mm']) / 1000 if row['length_mm'] is not None else row['quantity']
        ) for row in rows
    }
