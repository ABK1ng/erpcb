from django.conf import settings
from django.db import models


class FinishedEquipment(models.Model):
    order = models.OneToOneField('orders.ProductionOrder', on_delete=models.PROTECT,
                                 related_name='finished_equipment')
    location = models.ForeignKey('warehouse.StorageLocation', on_delete=models.PROTECT,
                                 related_name='finished_equipment', verbose_name='место хранения')
    received_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+',
                                    verbose_name='принял на склад')
    shipped_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+',
                                   null=True, blank=True, verbose_name='отгрузил')

    class Meta:
        default_permissions = ()
        verbose_name = 'единица готового оборудования'
        verbose_name_plural = 'готовое оборудование'

    @property
    def status(self):
        return self.order.status

    @property
    def received_at(self):
        return self.order.stored_at

    @property
    def shipped_at(self):
        return self.order.shipped_at
