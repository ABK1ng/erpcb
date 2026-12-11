"""DRF-сериализаторы для формы списания металла и справочников склада."""

from rest_framework import serializers

from warehouse.models import (
    MetalKind,
    MetalPiece,
    MetalMovement,
    Order,
    WarehouseOperation as Operation,
)
from warehouse.services.stock_lock import lock_warehouse


class MetalKindSerializer(serializers.ModelSerializer):
    """Вид металла: Лист, Труба, Профиль, Круг, Квадрат, Шестигранник, Уголок."""

    class Meta:
        model = MetalKind
        fields = (
            'id',
            'name',
            'geometry_fields',
            'min_keep_length_mm',
            'min_keep_side_mm',
        )


class MetalPieceListSerializer(serializers.ModelSerializer):
    """Кусок металла на складе — для списка перед выбором в форме списания."""

    nomenclature_name = serializers.CharField(
        source='nomenclature.name_display', read_only=True
    )
    kind = serializers.CharField(source='nomenclature.kind.name', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    location_path = serializers.CharField(
        source='storage_location.short_path', read_only=True, allow_null=True
    )
    min_keep_length_mm = serializers.IntegerField(
        source='nomenclature.kind.min_keep_length_mm', read_only=True, allow_null=True,
    )
    min_keep_side_mm = serializers.IntegerField(
        source='nomenclature.kind.min_keep_side_mm', read_only=True, allow_null=True,
    )

    class Meta:
        model = MetalPiece
        fields = (
            'id',
            'nomenclature',
            'nomenclature_name',
            'kind',
            'warehouse',
            'warehouse_name',
            'storage_location',
            'location_path',
            'length_mm',
            'width_mm',
            'height_mm',
            'weight_kg',
            'min_keep_length_mm',
            'min_keep_side_mm',
            'created_at',
        )


class MetalMovementSerializer(serializers.ModelSerializer):
    """Движение металла (списание / отходы / приход)."""

    type_display = serializers.CharField(source='get_type_display', read_only=True)
    user_ref = serializers.StringRelatedField()

    class Meta:
        model = MetalMovement
        fields = (
            'id',
            'type',
            'type_display',
            'nomenclature',
            'warehouse',
            'length_mm',
            'width_mm',
            'height_mm',
            'weight_kg',
            'order',
            'user_ref',
            'comment',
            'created_at',
            'is_reverted',
        )


class WriteOffRequestSerializer(serializers.Serializer):
    """Входные данные формы списания металла.

    Один кусок списывается атомарно сервисом write_off_piece.
    """

    piece_id = serializers.IntegerField(required=True)
    cut_length_mm = serializers.IntegerField(
        required=False, allow_null=True, min_value=1,
        help_text='Для погонажа: сколько отрезаем (мм). Если пусто — весь кусок.',
    )
    cut_width_mm = serializers.IntegerField(
        required=False, allow_null=True, min_value=1,
        help_text='Для листа: ширина отреза (мм).',
    )
    cut_height_mm = serializers.IntegerField(
        required=False, allow_null=True, min_value=1,
        help_text='Для листа: высота отреза (мм).',
    )
    remaining_width_mm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    remaining_height_mm = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    order_id = serializers.IntegerField(
        required=False, allow_null=True,
        help_text='Заказ (опционально).',
    )
    comment = serializers.CharField(
        required=False, allow_blank=True, default='',
        help_text='Комментарий (опционально).',
    )

    def validate_piece_id(self, value):
        pieces = MetalPiece.objects.filter(pk=value)
        warehouse_id = pieces.values_list('warehouse_id', flat=True).first()
        if warehouse_id is None:
            raise serializers.ValidationError('Кусок металла не найден')
        self.context['warehouse_access'].require(Operation.WRITE_OFF_METAL, warehouse_id)
        # Приёмка, списание и инвентаризация блокируют сначала склад, затем остатки.
        lock_warehouse(warehouse_id)
        try:
            return pieces.select_for_update(of=('self',)).select_related(
                'nomenclature__kind', 'nomenclature__mark', 'warehouse'
            ).get(warehouse_id=warehouse_id)
        except MetalPiece.DoesNotExist:
            raise serializers.ValidationError('Кусок металла не найден')

    def validate(self, attrs):
        piece = attrs['piece_id']
        attrs['piece'] = piece
        is_sheet = piece.nomenclature.kind.name == 'Лист'
        cut_length = attrs.get('cut_length_mm')
        cut_width = attrs.get('cut_width_mm')
        cut_height = attrs.get('cut_height_mm')
        remaining_width = attrs.get('remaining_width_mm')
        remaining_height = attrs.get('remaining_height_mm')

        if is_sheet:
            if cut_length is not None:
                raise serializers.ValidationError(
                    {'cut_length_mm': 'Для листа не применим.'}
                )
            if cut_width is not None and cut_width > piece.width_mm:
                raise serializers.ValidationError({'cut_width_mm': 'Превышает ширину листа.'})
            if cut_height is not None and cut_height > piece.height_mm:
                raise serializers.ValidationError({'cut_height_mm': 'Превышает высоту листа.'})
            if (remaining_width is None) != (remaining_height is None):
                raise serializers.ValidationError('Укажите оба размера остатка листа.')
            if remaining_width is not None and (cut_width is not None or cut_height is not None):
                raise serializers.ValidationError('Укажите либо размеры остатка, либо размеры отреза.')
        else:
            if remaining_width is not None or remaining_height is not None:
                raise serializers.ValidationError('Ширина и высота остатка применимы только к листу.')
            if cut_width is not None or cut_height is not None:
                raise serializers.ValidationError(
                    {'cut_width_mm': 'Для погонажа не применимо.'}
                )
            if cut_length is not None and cut_length > piece.length_mm:
                raise serializers.ValidationError(
                    {'cut_length_mm': 'Превышает длину куска.'}
                )

        # Кг-номенклатура: вес отреза можно посчитать только если у марки есть плотность.
        if (
            piece.nomenclature.arrival_unit == 'kg'
            and not piece.nomenclature.mark.density_g_cm3
        ):
            raise serializers.ValidationError(
                'У марки номенклатуры не задана плотность — нельзя посчитать вес отреза.'
            )

        order_id = attrs.get('order_id')
        if order_id is not None:
            try:
                attrs['order'] = Order.objects.get(pk=order_id)
            except Order.DoesNotExist:
                raise serializers.ValidationError(
                    {'order_id': 'Заказ не найден.'}
                )
        else:
            attrs['order'] = None

        return attrs


class WriteOffMovementSerializer(serializers.Serializer):
    """Одно движение, созданное при списании (оставлено для обратной совместимости)."""

    id = serializers.IntegerField()
    type = serializers.CharField()
    length_mm = serializers.IntegerField()
    width_mm = serializers.IntegerField(allow_null=True)
    height_mm = serializers.IntegerField(allow_null=True)
    weight_kg = serializers.DecimalField(
        max_digits=10, decimal_places=3, allow_null=True
    )
    comment = serializers.CharField()
    created_at = serializers.DateTimeField()


class WriteOffResponseSerializer(serializers.Serializer):
    """Ответ endpoint'а списания."""

    ok = serializers.BooleanField()
    piece_id = serializers.IntegerField()
    piece_deleted = serializers.BooleanField()
    remaining_length_mm = serializers.IntegerField(allow_null=True)
    remaining_width_mm = serializers.IntegerField(allow_null=True)
    remaining_height_mm = serializers.IntegerField(allow_null=True)
    movements = WriteOffMovementSerializer(many=True)

