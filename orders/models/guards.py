from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.signals import pre_delete
from django.dispatch import receiver


class OrderQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if set(kwargs) & set((*self.model.service_fields, *self.model.fixed_fields, 'technical_data',
                             'version', 'warehouse_order', 'created_by', 'chat')):
            raise ValidationError('Изменяйте состояние заказа через сервис orders.')
        return super().update(**kwargs)


class SnapshotQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError('Снимок и историю изменять нельзя.')


@receiver(pre_delete)
def protect_order_records(sender, instance, **kwargs):
    if sender._meta.label_lower in {
        'orders.reworkdetail', 'orders.externalprocessing',
        'orders.checklistitem', 'orders.inspection', 'orders.inspectionresult', 'orders.inspectionresolution',
        'orders.productionorder', 'orders.orderposition', 'orders.orderoperation',
        'orders.requirement', 'orders.orderevent', 'orders.workresult', 'orders.resultcorrection', 'orders.timecorrection',
    }:
        raise models.ProtectedError('Удаление заказа, снимка и истории запрещено.', [instance])
