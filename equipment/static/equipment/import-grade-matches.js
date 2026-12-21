function setupImportGradeMatches(root, submit) {
    const panel = root.querySelector('[data-grade-panel]');
    const list = root.querySelector('[data-grade-list]');
    const form = root.querySelector('[data-grade-form]');
    const feedback = root.querySelector('[data-grade-feedback]');
    const error = root.querySelector('[data-grade-error]');
    const count = new Intl.NumberFormat('ru-RU');

    function render(groups) {
        panel.hidden = !groups.length;
        feedback.hidden = true;
        if (form) {
            form.reset();
            form.hidden = true;
        }
        list.replaceChildren(...groups.map((group) => {
            const row = document.createElement('li');
            row.className = 'list-group-item px-0 d-flex flex-wrap gap-2 justify-content-between align-items-center';
            const title = document.createElement('span');
            title.textContent = group.grade + ' · Позиций: ' + count.format(group.count);
            row.append(title);
            if (form) {
                const control = document.createElement('button');
                control.type = 'button';
                control.className = 'btn btn-sm btn-outline-success';
                control.textContent = 'Настроить';
                control.setAttribute('aria-label', 'Настроить соответствие марки ' + group.grade);
                control.addEventListener('click', () => {
                    form.reset();
                    form.elements.source_key.value = group.key;
                    form.querySelector('[data-grade-source]').textContent = title.textContent;
                    const type = group.types.length === 1 && group.types[0];
                    form.querySelector('[data-grade-scope]').textContent = type
                        ? 'Контекст материала: ' + type
                        : 'Соответствие будет действовать для всех типов материала.';
                    error.textContent = '';
                    error.hidden = true;
                    feedback.hidden = true;
                    form.hidden = false;
                    form.elements.target_mark.focus();
                });
                row.append(control);
            }
            return row;
        }));
    }

    form?.addEventListener('submit', (event) => {
        event.preventDefault();
        submit(new FormData(form), error, () => {
            feedback.textContent = 'Соответствие сохранено. Анализ обновлён.';
            feedback.hidden = false;
            feedback.focus();
        });
    });

    return {
        render,
        setBusy(busy) {
            for (const control of root.querySelectorAll('button, select, input[type="checkbox"]')) {
                control.disabled = busy;
            }
        },
    };
}
