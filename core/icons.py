from enum import StrEnum
from typing import NamedTuple

from django.db import models

from .icon_catalog import ICON_GROUPS


class Icon(StrEnum):
    CATEGORY = 'category'
    SETTINGS = 'settings'
    TOOLS = 'tools'


class IconInfo(NamedTuple):
    group: str
    title: str
    keywords: str


ICON_INDEX = {
    identifier: IconInfo(group, title, keywords)
    for group, _, entries in ICON_GROUPS
    for identifier, title, keywords in entries
}
ICON_ID_PATTERN = r'\A[a-z0-9][a-z0-9-]{0,31}\Z'


def icon_choices():
    return [(label, [(identifier, title) for identifier, title, _ in entries])
            for _, label, entries in ICON_GROUPS]


def icon_field():
    return models.CharField('иконка', max_length=32, choices=icon_choices, blank=True, default='')


def icon_constraint(name):
    return models.CheckConstraint(condition=models.Q(icon='') | models.Q(icon__regex=ICON_ID_PATTERN), name=name)


def resolve_icon(*values, fallback=Icon.SETTINGS):
    return next((value for value in values if value in ICON_INDEX), fallback)
