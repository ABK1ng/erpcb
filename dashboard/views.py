from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .selectors import dashboard_context


@login_required
@never_cache
@require_safe
def dashboard(request):
    return render(request, 'dashboard/home.html', dashboard_context(request))
