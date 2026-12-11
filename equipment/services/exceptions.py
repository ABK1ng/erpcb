from django.core.exceptions import ValidationError


class EquipmentServiceError(ValidationError):
    """Ошибка бизнес-логики equipment."""


class DraftRequired(EquipmentServiceError):
    """Версия закрыта для редактирования состава."""


class RevisionConflict(EquipmentServiceError):
    def __init__(self, expected, actual):
        self.expected = expected
        self.actual = actual
        super().__init__(
            'Состав уже изменён. Обновите данные и повторите действие '
            '(ожидалась ревизия %(expected)s, текущая ревизия %(actual)s).',
            code='revision_conflict',
            params={'expected': expected, 'actual': actual},
        )


class InvalidStructure(EquipmentServiceError):
    """Состав версии содержит повреждённые связи."""
