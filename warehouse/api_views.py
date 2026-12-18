"""DRF-API для формы списания металла.

Эндпоинты:
    GET  /api/metal-kinds/              — виды металла
    GET  /api/metal-pieces/?nomenclature=…&warehouse=…  — куски номенклатуры на складе
    POST /api/write-off/                — атомарное списание с куска
    GET  /api/metal-movements/          — история движений металла

Каскадные селекты шага 2 (Тип → Марка → Номенклатура) уже реализованы в
warehouse.api: api_material_types, api_marks, api_nomenclatures.
"""

from django.core.exceptions import ValidationError as ModelValidationError
from django.db import transaction

from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import serializers, status

from warehouse.models import (
    MetalKind,
    MetalPiece,
    MetalMovement,
    WarehouseOperation as Operation,
)
from warehouse.permissions import warehouse_permissions
from warehouse.serializers import (
    MetalKindSerializer,
    MetalPieceListSerializer,
    MetalMovementSerializer,
    WriteOffRequestSerializer,
    WriteOffResponseSerializer,
)
from warehouse.services.write_off import write_off_piece
from warehouse.services.order_access import journal_movements


class WarehouseAPIView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]


class MetalKindsAPI(WarehouseAPIView):
    """Список видов металла (шаг 1 формы)."""

    def get(self, request):
        warehouse_permissions(request).require_any(Operation.RECEIVE_METAL, Operation.WRITE_OFF_METAL)
        qs = MetalKind.objects.order_by('name')
        serializer = MetalKindSerializer(qs, many=True)
        return Response(serializer.data)


class MetalPiecesAPI(WarehouseAPIView):
    """Список кусков выбранной номенклатуры на складе (шаг 2).

    Параметры запроса:
        nomenclature — id MetalNomenclature (обязательно)
        warehouse    — id Warehouse (опционально)
    """

    def get(self, request):
        access = warehouse_permissions(request)
        access.require(Operation.WRITE_OFF_METAL)
        nomenclature_id = request.query_params.get('nomenclature')
        if not nomenclature_id:
            return Response(
                {'error': 'Параметр nomenclature обязателен'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        qs = (
            MetalPiece.objects
            .select_related(
                'nomenclature__kind', 'nomenclature__mark', 'warehouse',
                'storage_location__warehouse', 'storage_location__parent__parent',
            ).order_by('warehouse__name', 'pk')
            .filter(nomenclature_id=nomenclature_id, warehouse__in=access.warehouses(Operation.WRITE_OFF_METAL))
        )
        warehouse_id = request.query_params.get('warehouse')
        if warehouse_id:
            warehouse_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1).run_validation(warehouse_id)
            access.require(Operation.WRITE_OFF_METAL, warehouse_id)
            qs = qs.filter(warehouse_id=warehouse_id)
        serializer = MetalPieceListSerializer(qs, many=True)
        return Response(serializer.data)


class WriteOffCreateAPI(WarehouseAPIView):
    """Списание металла с куска (атомарная операция).

    Ожидает JSON:
        piece_id         — id MetalPiece (обязательно)
        cut_length_mm    — для погонажа: сколько отреза (мм). Пусто = весь кусок.
        remaining_width_mm / remaining_height_mm — размеры остатка листа (мм).
        cut_width_mm     — для листа: ширина отреза (мм).
        cut_height_mm    — для листа: высота отреза (мм).
        order_id         — заказ (опционально)
        comment          — комментарий (опционально)

    Автор берётся из сессии. Ответ содержит движения и состояние куска после списания.
    """

    @transaction.atomic
    def post(self, request):
        access = warehouse_permissions(request)
        access.require(Operation.WRITE_OFF_METAL)
        serializer = WriteOffRequestSerializer(data=request.data, context={'warehouse_access': access})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        piece = data['piece']
        piece_id = piece.pk

        if data.get('remaining_width_mm') is not None:
            dimensions = {'remaining': {
                'width_mm': data['remaining_width_mm'], 'height_mm': data['remaining_height_mm'],
            }}
        elif piece.nomenclature.kind.name == 'Лист':
            dimensions = {
                'sheet_cut': (
                    data.get('cut_width_mm') or piece.width_mm,
                    data.get('cut_height_mm') or piece.height_mm,
                ),
            }
        else:
            cut_length = data.get('cut_length_mm') or piece.length_mm
            dimensions = {'remaining': {'length_mm': piece.length_mm - cut_length}}

        try:
            movements = write_off_piece(
                piece=piece, user=request.user, order=data['order'],
                comment=data['comment'], **dimensions,
            )
        except ModelValidationError as error:
            raise ValidationError(error.messages) from error

        remainder = MetalPiece.objects.filter(pk=piece_id).first()
        response = {
            'ok': True,
            'piece_id': piece_id,
            'piece_deleted': remainder is None,
            'remaining_length_mm': remainder.length_mm if remainder else None,
            'remaining_width_mm': remainder.width_mm if remainder else None,
            'remaining_height_mm': remainder.height_mm if remainder else None,
            'movements': movements,
        }
        return Response(WriteOffResponseSerializer(response).data, status=status.HTTP_201_CREATED)


class MetalMovementsAPI(WarehouseAPIView):
    """История движений металла (списания, отходы, приходы).

    Параметры запроса:
        type        — фильтр по типу движения (write_off, waste, receipt, …)
        nomenclature — id номенклатуры
        warehouse   — id склада
    """

    def get(self, request):
        access = warehouse_permissions(request)
        access.require(Operation.JOURNAL_METAL)
        qs = journal_movements(MetalMovement.objects.all(), access, Operation.JOURNAL_METAL).select_related(
            'nomenclature', 'warehouse', 'order', 'user_ref',
        ).order_by('-created_at')

        mtype = request.query_params.get('type')
        if mtype:
            qs = qs.filter(type=mtype)
        nomenclature_id = request.query_params.get('nomenclature')
        if nomenclature_id:
            qs = qs.filter(nomenclature_id=nomenclature_id)
        warehouse_id = request.query_params.get('warehouse')
        if warehouse_id:
            warehouse_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1).run_validation(warehouse_id)
            access.require(Operation.JOURNAL_METAL, warehouse_id)
            qs = qs.filter(warehouse_id=warehouse_id)

        serializer = MetalMovementSerializer(qs[:200], many=True)
        return Response(serializer.data)
