from django.http import Http404

from orders.models import InspectionResult, TaskAssignment


def object_id(value):
    if not value.isascii() or not value.isdecimal() or len(value) > 19 or not 0 < int(value) < 2 ** 63:
        raise Http404
    return int(value)


def employee_name(user):
    return user.get_full_name() or user.get_username()


def position_name(position):
    if position is None:
        return 'Без узла'
    return f'{position.drawing_number} {position.name}'.strip()


def task_name(task):
    return f'№ {task.pk} · {task.area.name} · {position_name(task.assembly)}'


def order_assignments(order):
    return TaskAssignment.objects.filter(task__order=order).select_related(
        'member__user', 'task__area', 'task__assembly',
    ).order_by('member__user__last_name', 'member__user__first_name', 'task_id', 'pk')


def order_remarks(order):
    return InspectionResult.objects.filter(
        inspection__order=order, verdict=InspectionResult.Verdict.FAILED,
    ).order_by('inspection__number', 'pk')

