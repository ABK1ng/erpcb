VIEW_TEMPLATES = 'view_equipment_templates'
MANAGE_REFERENCES = 'manage_equipment_references'
VIEW_HISTORY = 'view_equipment_history'

EQUIPMENT_PERMISSIONS = (
    (VIEW_TEMPLATES, 'Просмотр шаблонов оборудования'),
    ('create_equipment_templates', 'Создание шаблонов оборудования'),
    ('copy_equipment_templates', 'Копирование шаблонов оборудования'),
    ('edit_assigned_equipment_templates', 'Редактирование закреплённых шаблонов'),
    ('edit_all_equipment_templates', 'Редактирование всех шаблонов'),
    ('submit_equipment_templates', 'Отправка шаблонов на согласование'),
    ('approve_equipment_templates', 'Утверждение шаблонов'),
    ('return_equipment_templates', 'Возврат шаблонов на доработку'),
    ('delete_own_equipment_drafts', 'Удаление собственных черновиков'),
    ('delete_all_equipment_drafts', 'Удаление всех черновиков'),
    ('archive_equipment_templates', 'Архивирование шаблонов'),
    ('assign_equipment_designer', 'Назначение ответственного конструктора'),
    (MANAGE_REFERENCES, 'Управление справочниками оборудования'),
    (VIEW_HISTORY, 'Просмотр журнала изменений оборудования'),
)
