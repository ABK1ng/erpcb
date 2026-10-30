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
        return str(self.name)

class MaterialGroup(models.Model):
    name = models.CharField(max_length=100, unique=True, verbose_name="Название")
    slug = models.SlugField(verbose_name="URL код")

    class Meta:
        verbose_name = "Группа материалов"
        verbose_name_plural = "Группы материалов"
        ordering = ["name"]

    def __str__(self):
        return str(self.name)


class MaterialGrade(models.Model):
    name = models.CharField(max_length=100, unique=True, verbose_name="Название")
    slug = models.SlugField(verbose_name="URL код")
    group = models.ForeignKey(MaterialGroup, on_delete=models.PROTECT, verbose_name="Группа")

    class Meta:
        verbose_name ="Марка материала"
        verbose_name_plural = "Марки материалов"
        ordering = ["name"]

    def __str__(self):
        return str(self.name)

class Material(models.Model):
    type = models.ForeignKey(MaterialType, on_delete=models.PROTECT, verbose_name="Вид")
    grade = models.ForeignKey(MaterialGrade, on_delete=models.PROTECT, verbose_name="Марка")
    width = models.PositiveIntegerField(blank=True, null=True, verbose_name="Ширина")
    height = models.PositiveIntegerField(blank=True, null=True, verbose_name="Высота")
    diameter = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True, verbose_name="Диаметр")
    wall = models.DecimalField(max_digits=4, decimal_places=2, blank=True, null=True, verbose_name="Толщина")

    class Meta:
        verbose_name = "Материал"
        verbose_name_plural = "Материалы"

    def __str__(self):
        base = f"{self.type} {self.grade.group} {self.grade}"
        
        # Собираем только непустые значения
        dims = []
        if self.width: dims.append(str(self.width))
        if self.height: dims.append(str(self.height))
        if self.diameter: dims.append(f"Ø{self.diameter}")
        if self.wall: dims.append(str(self.wall))
    
        size = "×".join(dims)
        return f"{base} {size}".strip() if size else base
        
class MaterialStock(models.Model):
    material = models.ForeignKey( Material, on_delete=models.PROTECT,  verbose_name="Материал", related_name="stocks")
    length = models.PositiveIntegerField(verbose_name="Длина (мм)")
    
    class Meta:
        verbose_name = "Остаток на складе"
        verbose_name_plural = "Остатки на складе"
        ordering = ['material', 'length']

    def __str__(self):
        return f"{self.material} | {self.length} м"

class StockTransaction(models.Model):
    TYPE_CHOICES = [
        ('IN', 'Приход'),
        ('OUT', 'Расход'),
    ]
    
    material = models.ForeignKey( Material, on_delete=models.CASCADE, verbose_name="Материал", related_name="transactions")
    transaction_type = models.CharField(max_length=3, choices=TYPE_CHOICES, verbose_name="Тип")
    length = models.DecimalField(max_digits=6, decimal_places=2, verbose_name="Длина (м)")
    order = models.PositiveIntegerField(verbose_name="Номер заказа")
    user = models.CharField(max_length=25, verbose_name="Пользователь")
    comment = models.CharField(max_length=255, blank=True, verbose_name="Комментарий")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата")
    
    class Meta:
        verbose_name = "Движение склада"
        verbose_name_plural = "Движения склада"
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['material', '-created_at']),  # Для быстрых запросов
        ]
    
    def __str__(self):
        return f"{self.transaction_type} {self.material.__str__()} {self.length} {self.order} {self.created_at} {self.user}"