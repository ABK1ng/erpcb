import re

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from .models import MaterialGradeMatch
from .models.material_match import grade_key
from .services.material_matches import require_grade_manager, save_grade_match


class GradeMatchForm(forms.ModelForm):
    class Meta:
        model = MaterialGradeMatch
        fields = ('source_grade', 'target_mark', 'source_type', 'comment')
        widgets = {
            'source_grade': forms.TextInput(attrs={'class': 'form-control'}),
            'target_mark': forms.Select(attrs={'class': 'form-select'}),
            'source_type': forms.Select(attrs={'class': 'form-select'}),
            'comment': forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields['target_mark']
        field.queryset = field.queryset.select_related('material_type')


def _list_context(request):
    q = request.GET.get('q', '').strip()[:100]
    activity = request.GET.get('activity', '')
    matches = MaterialGradeMatch.objects.select_related('target_mark__material_type', 'source_type')
    if activity in ('active', 'archived'):
        matches = matches.filter(is_active=activity == 'active')
    if q:
        matches = matches.filter(
            Q(source_key__contains=grade_key(q)) | Q(target_mark__name__iregex=re.escape(q))
            | Q(source_type__name__iregex=re.escape(q)),
        )
    return {'matches': matches, 'q': q, 'activity': activity}


@login_required
@require_safe
@never_cache
def grade_matches(request):
    require_grade_manager(request.user)
    if request.GET.get('fragment') == '1':
        return render(request, 'warehouse/_grade_match_results.html', _list_context(request))
    return render(request, 'warehouse/grade_matches.html', _list_context(request))


@login_required
@require_http_methods(['GET', 'POST'])
@never_cache
def grade_match_editor(request, pk=None):
    require_grade_manager(request.user)
    match = get_object_or_404(MaterialGradeMatch, pk=pk) if pk is not None else None
    form = GradeMatchForm(request.POST if request.method == 'POST' else None, instance=match)
    change = request.POST.get('action') if request.method == 'POST' else None
    error, status = '', 200
    if change:
        if change in ('archive', 'restore') and match is not None:
            data = {}
        elif change == 'save' and form.is_valid():
            data = form.cleaned_data
            change = 'edit' if match is not None else 'create'
        else:
            data = None
        if data is not None:
            try:
                save_grade_match(actor=request.user, pk=pk, action=change, **data)
            except ValidationError as exc:
                error = ' '.join(exc.messages)
            else:
                return redirect('warehouse:grade_matches')
        status = 400
    elif request.method == 'POST':
        return render(request, 'warehouse/grade_match_editor.html', {
            'form': form, 'match': match, 'error': 'Укажите действие.',
        }, status=400)
    return render(request, 'warehouse/grade_match_editor.html', {
        'form': form, 'match': match, 'error': error,
        'changes': match.changes.all()[:30] if match else (),
    }, status=status)
