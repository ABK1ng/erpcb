(() => {
    const root = document.getElementById('equipment-detail');
    const overview = document.getElementById('equipment-overview');
    const workspace = document.getElementById('equipment-workspace');
    const modal = bootstrap.Modal.getOrCreateInstance(workspace);
    const dialog = workspace.querySelector('.modal-dialog');
    const title = document.getElementById('equipment-workspace-title');
    const body = workspace.querySelector('[data-workspace-body]');
    const unit = workspace.querySelector('[data-unit-content]');
    const editor = workspace.querySelector('[data-editor-content]');
    const footer = workspace.querySelector('[data-workspace-footer]');
    const submit = workspace.querySelector('[data-editor-submit]');
    const refresh = workspace.querySelector('[data-workspace-refresh]');
    const fullscreen = workspace.querySelector('[data-workspace-fullscreen]');
    const modalError = workspace.querySelector('[data-workspace-error]');
    const pageError = document.getElementById('equipment-detail-feedback');
    const designerModal = root.querySelector('[data-designer-modal]');
    const versionFeedback = root.querySelector('[data-version-feedback]');
    const retry = workspace.querySelector('[data-version-retry]');
    const photoModal = document.getElementById('equipment-photo-modal');
    const tabs = new Map();
    const csrfHeaders = { 'X-Requested-With': 'XMLHttpRequest' };
    let activeUnit;
    let opener;
    let busy = false;
    let editorScroll = 0;
    let searchRequest;
    let searchDelay;
    let assignDesigner = false;

    function showError(message) {
        const target = workspace.classList.contains('show') ? modalError : pageError;
        target.textContent = message;
        target.hidden = !message;
        if (message && target === modalError) body.scrollTop = 0;
    }

    async function request(url, options) {
        const response = await fetch(url, { headers: csrfHeaders, ...options });
        if (response.status === 403) throw new Error('Действие недоступно для этой версии.');
        if (response.redirected) throw new Error('Сеанс завершён. Войдите в ERP повторно.');
        if (response.status === 404) throw new Error('Позиция больше не доступна. Обновите состав.');
        if (!response.ok && ![400, 409].includes(response.status)) throw new Error('Не удалось получить данные. Повторите попытку.');
        return response;
    }

    function withUnit(path, unitId) {
        const url = new URL(path, location.origin);
        if (unitId) url.searchParams.set('unit', unitId);
        return url;
    }

    function showWorkspace(trigger) {
        if (!workspace.classList.contains('show')) {
            opener = trigger;
            modal.show(trigger);
        }
    }

    function filterParts(input) {
        const list = input.closest('[data-part-list]');
        const terms = input.value.toLocaleLowerCase('ru').trim().split(/\s+/);
        let visible = 0;
        for (const row of list.querySelectorAll('[data-part-row]')) {
            const text = row.textContent.toLocaleLowerCase('ru');
            row.hidden = !terms.every((term) => text.includes(term));
            if (!row.hidden) visible++;
        }
        list.querySelector('[data-part-empty]').hidden = visible > 0;
    }

    function applyFragments(data, { keepEditor = false, scroll = 0 } = {}) {
        const rootSearch = overview.querySelector('[data-part-search]')?.value;
        const versionsOpen = overview.querySelector('[data-version-list]')?.open;
        const partSearch = activeUnit === data.unit_id ? unit.querySelector('[data-part-search]')?.value : '';
        root.dispatchEvent(new Event('equipment:before-fragments'));
        overview.innerHTML = data.overview;
        if (data.structure_url) {
            root.dataset.structureUrl = data.structure_url;
            root.dataset.nomenclatureUrl = data.nomenclature_url;
            const previousModal = designerModal.querySelector('.modal');
            if (previousModal) bootstrap.Modal.getInstance(previousModal)?.dispose();
            designerModal.innerHTML = data.designer;
            const versions = overview.querySelector('[data-version-list]');
            if (versions) versions.open = versionsOpen;
        }
        const name = overview.querySelector('[data-equipment-name]').textContent;
        document.querySelector('[data-equipment-breadcrumb]').textContent = name;
        document.title = `${name} — APS ERP`;
        activeUnit = data.unit_id;
        unit.innerHTML = data.unit;
        if (activeUnit) {
            const activeTab = unit.querySelector(`[data-bs-target="${tabs.get(activeUnit) || '#unit-parts'}"]`);
            if (activeTab) bootstrap.Tab.getOrCreateInstance(activeTab).show();
        }
        for (const [container, value] of [[overview, rootSearch], [unit, partSearch]]) {
            const search = container.querySelector('[data-part-search]');
            if (search && value) {
                search.value = value;
                filterParts(search);
            }
        }
        if (!keepEditor) showUnit(scroll);
        root.dispatchEvent(new Event('equipment:fragments'));
    }

    function cancelSearch() {
        clearTimeout(searchDelay);
        searchRequest?.abort();
        searchRequest = null;
    }

    function showUnit(scroll) {
        cancelSearch();
        editor.dispatchEvent(new CustomEvent('equipment:editor-discard', { bubbles: true }));
        editor.replaceChildren();
        editor.hidden = true;
        footer.hidden = true;
        retry.hidden = true;
        unit.hidden = false;
        dialog.classList.remove('equipment-compact');
        title.textContent = unit.querySelector('[data-title]')?.dataset.title || 'Сборочный узел';
        body.scrollTop = scroll;
    }

    async function run(action) {
        if (busy) return;
        busy = true;
        showError('');
        workspace.setAttribute('aria-busy', 'true');
        try {
            await action();
        } catch (error) {
            showError(error instanceof TypeError ? 'Не удалось связаться с сервером.' : error.message);
        } finally {
            busy = false;
            workspace.removeAttribute('aria-busy');
        }
    }

    function openUnit(id, trigger) {
        return run(async () => {
            const response = await request(withUnit(root.dataset.structureUrl, id));
            applyFragments(await response.json());
            showWorkspace(trigger);
            workspace.focus();
        });
    }

    function openEditor(trigger, url = trigger.dataset.editorUrl) {
        return run(async () => {
            const response = await request(withUnit(url, activeUnit));
            editorScroll = body.scrollTop;
            if (!response.ok) throw new Error((await response.json()).errors.join(' '));
            displayEditor(await response.text());
            body.scrollTop = 0;
            showWorkspace(trigger);
            editor.querySelector('input:not([type="hidden"]), select, textarea')?.focus();
        });
    }

    function displayEditor(html) {
        editor.innerHTML = html;
        editor.dispatchEvent(new CustomEvent('equipment:editor', { bubbles: true }));
        const form = editor.querySelector('form[data-editor-action]');
        const action = form.dataset.editorAction;
        const danger = ['delete', 'delete-draft'].includes(action);
        title.textContent = form.dataset.editorTitle;
        submit.textContent = form.dataset.submitLabel || { delete: 'Удалить', copy: 'Создать копию' }[action] || 'Сохранить';
        submit.classList.toggle('btn-danger', danger);
        submit.classList.toggle('btn-primary', !danger);
        submit.disabled = form.hasAttribute('data-submit-blocked');
        retry.hidden = true;
        dialog.classList.toggle('equipment-compact', !activeUnit);
        unit.hidden = true;
        editor.hidden = false;
        footer.hidden = false;
        return form;
    }

    function refreshConfirmation() {
        return run(async () => {
            const original = editor.querySelector('[data-version-action]');
            const reason = original.elements.reason?.value;
            const card = await request(root.dataset.structureUrl);
            applyFragments(await card.json(), { keepEditor: true, scroll: 0 });
            const response = await request(original.action);
            if (!response.ok) throw new Error((await response.json()).errors.join(' '));
            const updated = displayEditor(await response.text());
            if (reason !== undefined) {
                updated.elements.reason.value = reason;
                updated.elements.reason.focus();
            }
        });
    }

    async function switchVersion(url) {
        const response = await request(url);
        applyFragments(await response.json());
        versionFeedback.hidden = true;
    }

    function saveEditor(form) {
        if (form.hasAttribute('data-submit-blocked') || !retry.hidden) return;
        return run(async () => {
            submit.disabled = true;
            try {
                const response = await request(form.action, { method: 'POST', body: new FormData(form) });
                const data = await response.json();
                if (!response.ok) {
                    showError(data.errors.join(' '));
                    if (response.status === 409 && form.matches('[data-version-action]')) retry.hidden = false;
                    return;
                }
                if (!data.overview && data.url) {
                    location.assign(data.url);
                    return;
                }
                const changedVersion = data.structure_url && data.structure_url !== root.dataset.structureUrl;
                applyFragments(data, { scroll: editorScroll });
                if (changedVersion) {
                    if (form.dataset.editorAction === 'delete-draft') {
                        history.replaceState({ equipmentStructure: data.structure_url }, '', data.url);
                    } else {
                        history.pushState({ equipmentStructure: data.structure_url }, '', data.url);
                    }
                }
                if (form.matches('[data-version-action]')) {
                    versionFeedback.textContent = {
                        submit: 'Версия отправлена на согласование.',
                        approve: 'Версия утверждена.',
                        return: 'Версия возвращена на доработку.',
                        'new-version': 'Создан черновик новой версии.',
                        archive: 'Версия архивирована.',
                        'delete-draft': 'Черновик удалён.',
                    }[form.dataset.editorAction];
                    versionFeedback.hidden = false;
                }
                if (!activeUnit) {
                    busy = false;
                    modal.hide();
                } else {
                    workspace.focus();
                }
            } finally {
                submit.disabled = !retry.hidden || form.hasAttribute('data-submit-blocked');
            }
        });
    }

    async function refreshStructure() {
        return run(async () => {
            const editing = !editor.hidden;
            let response = await fetch(withUnit(root.dataset.structureUrl, activeUnit), { headers: csrfHeaders });
            // Если открытый узел уже удалён, показываем актуальный состав оборудования.
            if (response.status === 404 && activeUnit) response = await request(root.dataset.structureUrl);
            if (!response.ok || response.redirected) throw new Error('Не удалось обновить состав.');
            const data = await response.json();
            applyFragments(data, { keepEditor: editing, scroll: body.scrollTop });
            const formTimestamp = editor.querySelector('[name="equipment_updated_at"]')?.value;
            if (editing && (editor.querySelector('[name="revision"]').value !== String(data.revision) ||
                (formTimestamp && formTimestamp !== overview.firstElementChild.dataset.equipmentUpdatedAt))) {
                showError('Состав обновлён. В форме сохранён ваш ввод. Откройте форму заново, чтобы проверить свежие данные.');
            } else if (!editing && !activeUnit) {
                busy = false;
                modal.hide();
            }
        });
    }

    function searchNomenclature(input) {
        cancelSearch();
        const picker = input.closest('[data-nomenclature-picker]');
        const results = picker.querySelector('[data-nomenclature-results]');
        results.replaceChildren();
        const query = input.value.trim();
        if (!query) return;
        const controller = new AbortController();
        searchRequest = controller;
        searchDelay = setTimeout(async () => {
            const url = new URL(root.dataset.nomenclatureUrl, location.origin);
            url.searchParams.set('q', query);
            url.searchParams.set('kind', picker.dataset.kind);
            try {
                const response = await request(url, { signal: controller.signal });
                const data = await response.json();
                if (controller.signal.aborted) return;
                for (const row of data.results) {
                    const button = document.createElement('button');
                    button.type = 'button';
                    button.className = 'list-group-item list-group-item-action small';
                    button.dataset.nomenclatureValue = row.value;
                    button.textContent = row.label;
                    results.append(button);
                }
                if (!data.results.length) results.textContent = 'Ничего не найдено.';
            } catch (error) {
                if (!controller.signal.aborted) results.textContent = 'Не удалось выполнить поиск.';
            }
        }, 300);
    }

    function selectNomenclature(button) {
        cancelSearch();
        const picker = button.closest('[data-nomenclature-picker]');
        const input = picker.querySelector('[data-nomenclature-query]');
        const value = button.dataset.nomenclatureValue || '';
        picker.querySelector('[name="material"]').value = value;
        picker.querySelector('[data-nomenclature-selection]').textContent = value ? button.textContent : 'Позиция не выбрана';
        picker.querySelector('[data-nomenclature-results]').replaceChildren();
        input.value = '';
        input.focus();
    }

    function addOperation(button) {
        const section = button.closest('[data-operation-forms]');
        const count = section.querySelector('[name="operations-TOTAL_FORMS"]');
        const initial = section.querySelector('[name="operations-INITIAL_FORMS"]');
        if (Number(count.value) - Number(initial.value) >= 100) return;
        const list = section.querySelector('[data-operation-list]');
        list.insertAdjacentHTML('beforeend', section.querySelector('template').innerHTML.replaceAll('__prefix__', count.value));
        count.value = Number(count.value) + 1;
        list.lastElementChild.querySelector('select')?.focus();
    }

    root.addEventListener('click', (event) => {
        const version = event.target.closest('[data-version-url]');
        if (version && event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
            event.preventDefault();
            if (version.getAttribute('aria-current') === 'page') return;
            run(async () => {
                await switchVersion(version.dataset.versionUrl);
                history.pushState({ equipmentStructure: root.dataset.structureUrl }, '', version.href);
                overview.querySelector('[data-version-url][aria-current="page"]')?.focus();
            });
            return;
        }
        const button = event.target.closest('button');
        if (!button) return;
        if (button.dataset.unitId) openUnit(Number(button.dataset.unitId), button);
        else if (button.dataset.editorUrl) openEditor(button);
        else if (button.matches('[data-readiness-assign]') && !busy) {
            assignDesigner = true;
            modal.hide();
        }
        else if (button.matches('[data-editor-cancel]') && !busy) {
            showError('');
            if (activeUnit) {
                showUnit(editorScroll);
                workspace.focus();
            } else modal.hide();
        } else if (button.matches('[data-nomenclature-value], [data-clear-nomenclature]')) selectNomenclature(button);
        else if (button.matches('[data-add-operation]')) addOperation(button);
    });

    root.addEventListener('input', (event) => {
        if (event.target.matches('[data-part-search]')) filterParts(event.target);
        if (event.target.matches('[data-nomenclature-query]')) searchNomenclature(event.target);
    });
    root.addEventListener('equipment:report-editor', (event) => {
        openEditor(event.detail.trigger, event.detail.url);
    });
    editor.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' && event.target.matches('[data-nomenclature-query]')) event.preventDefault();
    });
    editor.addEventListener('submit', (event) => {
        if (event.target.id !== 'equipment-editor-form') return;
        event.preventDefault();
        saveEditor(event.target);
    });
    retry.addEventListener('click', refreshConfirmation);
    history.replaceState({ ...history.state, equipmentStructure: root.dataset.structureUrl }, '');
    window.addEventListener('popstate', (event) => {
        const url = event.state?.equipmentStructure;
        if (!url || url === root.dataset.structureUrl) return;
        if (busy || workspace.classList.contains('show')) {
            location.reload();
            return;
        }
        run(() => switchVersion(url));
    });
    workspace.addEventListener('shown.bs.tab', (event) => {
        if (activeUnit) tabs.set(activeUnit, event.target.dataset.bsTarget);
    });
    workspace.addEventListener('hide.bs.modal', (event) => {
        if (busy) event.preventDefault();
    });
    workspace.addEventListener('hidden.bs.modal', () => {
        const selected = opener?.dataset.unitId;
        activeUnit = null;
        unit.replaceChildren();
        showUnit(0);
        showError('');
        if (assignDesigner) {
            assignDesigner = false;
            bootstrap.Modal.getOrCreateInstance(designerModal.querySelector('.modal')).show();
        } else if (opener?.isConnected) opener.focus();
        else if (selected) overview.querySelector(`[data-unit-id="${selected}"]`)?.focus();
        else overview.querySelector('[data-version-list] > summary')?.focus();
    });
    fullscreen.addEventListener('click', () => {
        const expanded = dialog.classList.toggle('modal-fullscreen');
        const label = expanded ? 'Выйти из полноэкранного режима' : 'На весь экран';
        fullscreen.setAttribute('aria-pressed', String(expanded));
        fullscreen.setAttribute('aria-label', label);
        fullscreen.title = label;
        fullscreen.firstElementChild.className = expanded ? 'ti ti-minimize' : 'ti ti-maximize';
        modal.handleUpdate();
    });
    refresh.addEventListener('click', refreshStructure);
    photoModal.addEventListener('show.bs.modal', (event) => {
        const image = photoModal.querySelector('img');
        image.src = event.relatedTarget.dataset.fullPhoto;
        image.alt = overview.querySelector('[data-equipment-name]').textContent;
    });
    photoModal.addEventListener('hidden.bs.modal', () => photoModal.querySelector('img').removeAttribute('src'));
})();
