VIEW_TEMPLATES = 'view_equipment_templates'
CREATE_TEMPLATES = 'create_equipment_templates'
COPY_TEMPLATES = 'copy_equipment_templates'
EDIT_ASSIGNED = 'edit_assigned_equipment_templates'
EDIT_ALL = 'edit_all_equipment_templates'
SUBMIT = 'submit_equipment_templates'
APPROVE = 'approve_equipment_templates'
RETURN = 'return_equipment_templates'
DELETE_OWN = 'delete_own_equipment_drafts'
DELETE_ALL = 'delete_all_equipment_drafts'
ARCHIVE = 'archive_equipment_templates'
ASSIGN_DESIGNER = 'assign_equipment_designer'
MANAGE_REFERENCES = 'manage_equipment_references'
VIEW_HISTORY = 'view_equipment_history'

MANAGING_DIRECTOR = 'managing-director'
TECHNICAL_DIRECTOR = 'technical-director'
CHIEF_DESIGNER = 'chief-designer'
PRODUCTION_HEAD = 'production-head'
DEPUTY_PRODUCTION_HEAD = 'deputy-production-head'
DESIGNER = 'designer'

ROLE_NAMES = {
    MANAGING_DIRECTOR: 'Генеральный директор',
    TECHNICAL_DIRECTOR: 'Технический директор',
    CHIEF_DESIGNER: 'Главный конструктор',
    PRODUCTION_HEAD: 'Начальник производства',
    DEPUTY_PRODUCTION_HEAD: 'Заместитель начальника производства',
    DESIGNER: 'Конструктор',
}
ROLE_MARKERS = {role: 'equipment_role_' + role.replace('-', '_') for role in ROLE_NAMES}

_COMMON = frozenset({VIEW_TEMPLATES, CREATE_TEMPLATES, COPY_TEMPLATES, EDIT_ASSIGNED, SUBMIT, VIEW_HISTORY})
_DEPUTY = _COMMON | {EDIT_ALL}
_HEAD = _DEPUTY | {APPROVE, RETURN, DELETE_OWN, DELETE_ALL, ARCHIVE, MANAGE_REFERENCES}
ROLE_PERMISSIONS = {
    MANAGING_DIRECTOR: _HEAD | {ASSIGN_DESIGNER},
    TECHNICAL_DIRECTOR: _HEAD | {ASSIGN_DESIGNER},
    CHIEF_DESIGNER: _HEAD | {ASSIGN_DESIGNER},
    PRODUCTION_HEAD: _HEAD,
    DEPUTY_PRODUCTION_HEAD: _DEPUTY,
    DESIGNER: _COMMON | {DELETE_OWN},
}

EQUIPMENT_PERMISSIONS = (
    (VIEW_TEMPLATES, 'Просмотр шаблонов оборудования'),
    (CREATE_TEMPLATES, 'Создание шаблонов оборудования'),
    (COPY_TEMPLATES, 'Копирование шаблонов оборудования'),
    (EDIT_ASSIGNED, 'Редактирование закреплённых шаблонов'),
    (EDIT_ALL, 'Редактирование всех шаблонов'),
    (SUBMIT, 'Отправка шаблонов на согласование'),
    (APPROVE, 'Утверждение шаблонов'),
    (RETURN, 'Возврат шаблонов на доработку'),
    (DELETE_OWN, 'Удаление собственных черновиков'),
    (DELETE_ALL, 'Удаление всех черновиков'),
    (ARCHIVE, 'Архивирование шаблонов'),
    (ASSIGN_DESIGNER, 'Назначение ответственного конструктора'),
    (MANAGE_REFERENCES, 'Управление справочниками оборудования'),
    (VIEW_HISTORY, 'Просмотр журнала изменений оборудования'),
) + tuple((ROLE_MARKERS[role], f'Должность оборудования: {name}') for role, name in ROLE_NAMES.items())
