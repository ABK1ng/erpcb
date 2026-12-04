from django.views.generic import TemplateView
from django.shortcuts import render

from .models import MetalMovement, GoodsMovement


class StubView(TemplateView):
    """Заглушка для разделов, которые ещё не сделаны."""
    template_name = 'warehouse/stub.html'
    page_title = 'Раздел'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['page_title'] = self.page_title
        return ctx


class WarehouseIndexView(TemplateView):
    """Главная склада: быстрые действия + последние приёмки/списания."""
    template_name = 'warehouse/index.html'
    page_title = 'Главная склада'

    # движения, которые считаем «приёмка / списание» на главной
    METAL_TYPES = (
        MetalMovement.Type.RECEIPT,
        MetalMovement.Type.WRITE_OFF,
        MetalMovement.Type.WASTE,
    )
    GOODS_TYPES = (
        GoodsMovement.Type.RECEIPT,
        GoodsMovement.Type.WRITE_OFF,
        GoodsMovement.Type.WASTE,
    )
    MOVEMENTS_LIMIT = 10

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['page_title'] = self.page_title

        ctx['metal_movements'] = (
            MetalMovement.objects
            .filter(type__in=self.METAL_TYPES, is_reverted=False)
            .select_related(
                'nomenclature__kind',
                'nomenclature__mark',
                'warehouse',
            )
            .order_by('-created_at')[:self.MOVEMENTS_LIMIT]
        )
        ctx['goods_movements'] = (
            GoodsMovement.objects
            .filter(type__in=self.GOODS_TYPES, is_reverted=False)
            .select_related(
                'nomenclature__kind',
                'nomenclature__spec',
                'warehouse',
            )
            .order_by('-created_at')[:self.MOVEMENTS_LIMIT]
        )
        return ctx


def receipt(request):
    return render(request, 'warehouse/receipt.html', {
        'page_title': 'Приёмка металла',
    })