from django.core.exceptions import ValidationError


class OrderServiceError(ValidationError):
    pass


class OrderConflict(OrderServiceError):
    """Данные устарели либо заказ занят конкурирующей транзакцией."""


class IntegrationRequired(OrderServiceError):
    """Для перехода нужна специализированная команда."""
