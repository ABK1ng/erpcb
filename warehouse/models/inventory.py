from django.db import models

from .core import InventorySession, StorageLocation
from .goods import GoodsNomenclature
from .metal import MetalNomenclature


class InventoryMetalCount(models.Model):
    session = models.ForeignKey(InventorySession, on_delete=models.CASCADE, related_name='metal_counts')
    nomenclature = models.ForeignKey(MetalNomenclature, on_delete=models.PROTECT)
    storage_location = models.ForeignKey(StorageLocation, on_delete=models.PROTECT, null=True, blank=True)
    count = models.PositiveIntegerField()
    length_mm = models.PositiveIntegerField(null=True, blank=True)
    width_mm = models.PositiveIntegerField(null=True, blank=True)
    height_mm = models.PositiveIntegerField(null=True, blank=True)
    weight_kg = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)


class InventoryGoodsCount(models.Model):
    session = models.ForeignKey(InventorySession, on_delete=models.CASCADE, related_name='goods_counts')
    nomenclature = models.ForeignKey(GoodsNomenclature, on_delete=models.PROTECT)
    storage_location = models.ForeignKey(StorageLocation, on_delete=models.PROTECT, null=True, blank=True)
    quantity = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)
    length_mm = models.PositiveIntegerField(null=True, blank=True)
