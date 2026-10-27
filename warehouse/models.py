from django.db import models

# Create your models here.

class MaterialType(models.Model):
    name = models.CharField(max_length=100, unique=True, verbose_name="Название")
    slug = models.SlugField(verbose_name="URL код")
    
    class Meta:
        verbose_name = "Вид материала"
        verbose_name_plural = "Виды материалов"
        ordering = ["name"]
    
    def __str__(self):
        return f"self.name"

class MaterialGroup(models.Model):
    name = models.CharField(max_length=100, unique=True, verbose_name="Название")
    slug = models.SlugField(verbose_name="URL код")

    class Meta:
        verbose_name = "Группа материалов"
        verbose_name_plural = "Группы материалов"
        ordering = ["name"]

    def __str__(self):
        return f"self.name"


class MaterialGrade(models.Model):
    name = models.CharField(max_length=100, unique=True, verbose_name="Название")
    slug = models.SlugField(verbose_name="URL код")
    group = models.ForeignKey(MaterialGroup, on_delete=models.PROTECT, verbose_name="Группа")

    class Meta:
        verbose_name = "Марка материала"
        verbose_name_plural = "Марки материалов"
        ordering = ["name"]

    def __str__(self):
        return f"self.name"

class Material(models.Model):
    type = models.ForeignKey(MaterialType, on_delete=models.PROTECT, verbose_name="Вид")
    group = models.ForeignKey(MaterialGroup, on_delete=models.PROTECT, verbose_name="Группа")
    grade = models.ForeignKey(MaterialGrade, on_delete=models.PROTECT, verbose_name="Марка")
    width = models.PositiveIntegerField(blank=True, null=True, verbose_name="Ширина")
    height = models.PositiveIntegerField(blank=True, null=True, verbose_name="Высота")
    deameter = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True, verbose_name="Диаметр")
    wall = models.DecimalField(max_digits=4, decimal_places=2, blank=True, null=True, verbose_name="Толщина")

    class Meta:
        verbose_name = "Материал"
        verbose_name_plural = "Материалы"
