from django.contrib import admin
from .models import MaterialType, MaterialGroup, MaterialGrade, Material

# Register your models here.

admin.site.register(MaterialType)
admin.site.register(MaterialGroup)
admin.site.register(MaterialGrade)
admin.site.register(Material)