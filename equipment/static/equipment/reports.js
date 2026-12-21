(() => {
    const root = document.getElementById('equipment-detail');
    const overview = document.getElementById('equipment-overview');
    const modalElement = document.getElementById('equipment-report-modal');
    const modal = bootstrap.Modal.getOrCreateInstance(modalElement);
    const title = document.getElementById('equipment-report-title');
    const content = modalElement.querySelector('[data-report-content]');
    const controls = ['search', 'sort', 'type'];
    const panelStates = new Map();
    const collator = new Intl.Collator('ru', { numeric: true, sensitivity: 'base' });
    let activeUrl;
    let request;
    let editUrl;
    let returnUrl;
    let detailState;

    function filterRows(table, sort = false) {
        const terms = (table.querySelector('[data-report-search]')?.value || '')
            .toLocaleLowerCase('ru').trim().split(/\s+/);
        const type = table.querySelector('[data-report-type]')?.value;
        const rows = [...table.querySelectorAll('[data-report-row]')];
        let visible = 0;
        for (const row of rows) {
            const text = row.textContent.toLocaleLowerCase('ru');
            row.hidden = (type && row.dataset.type !== type) || !terms.every((term) => text.includes(term));
            if (!row.hidden) visible++;
        }
        table.querySelector('[data-report-empty]').hidden = visible > 0;
        if (!sort || rows.length < 2) return;
        const order = table.querySelector('[data-report-sort]').value;
        rows.sort((a, b) => {
            if (order === '-count') {
                const left = BigInt(a.dataset.count);
                const right = BigInt(b.dataset.count);
                if (left !== right) return left > right ? -1 : 1;
            }
            if (order === 'path') {
                const result = collator.compare(
                    a.querySelector('[data-report-path]').textContent,
                    b.querySelector('[data-report-path]').textContent,
                );
                if (result) return result;
            }
            if (order === 'unit') {
                const result = collator.compare(a.dataset.unit, b.dataset.unit);
                if (result) return result;
            }
            return collator.compare(a.dataset.name, b.dataset.name) * (order === '-name' ? -1 : 1);
        });
        const body = rows[0].parentNode;
        const fragment = document.createDocumentFragment();
        for (const row of rows) fragment.append(row);
        body.append(fragment);
    }

    function captureControls(container, previous = {}) {
        const state = { ...previous };
        for (const control of controls) {
            const input = container.querySelector(`[data-report-${control}]`);
            if (input) state[control] = input.value;
        }
        return state;
    }

    function restoreControls(container, state = {}) {
        for (const control of controls) {
            const input = container.querySelector(`[data-report-${control}]`);
            if (input && state[control] !== undefined) input.value = state[control];
        }
        const table = container.querySelector('[data-report-table]');
        if (table?.querySelector('[data-report-sort]')) filterRows(table, true);
    }

    function findTrigger(url) {
        return [...overview.querySelectorAll('[data-report-url]')].find((button) => button.dataset.reportUrl === url);
    }

    function showMessage(message, error = false) {
        const paragraph = document.createElement('p');
        paragraph.className = error ? 'alert alert-warning mb-0' : 'text-body-secondary mb-0';
        paragraph.setAttribute('role', error ? 'alert' : 'status');
        paragraph.textContent = message;
        content.replaceChildren(paragraph);
    }

    async function loadDetail(url) {
        request?.abort();
        const controller = new AbortController();
        request = controller;
        const revision = overview.firstElementChild.dataset.revision;
        showMessage('Загрузка…');
        try {
            const response = await fetch(url, { signal: controller.signal, cache: 'no-store' });
            if (response.redirected) throw new Error('Войдите в ERP повторно.');
            if (response.status === 404) throw new Error('Расшифровка больше не доступна.');
            if (response.status === 403) throw new Error('Просмотр расшифровки недоступен.');
            if (response.status === 409) throw new Error('Состав изменился. Обновите карточку оборудования.');
            if (!response.ok) throw new Error('Не удалось получить расшифровку.');
            const data = await response.json();
            if (controller.signal.aborted) return;
            if (String(data.revision) !== revision) throw new Error('Состав изменился. Обновите карточку оборудования.');
            title.textContent = data.title;
            content.innerHTML = data.html;
            restoreControls(content, detailState);
        } catch (error) {
            if (!controller.signal.aborted) showMessage(error.message, true);
        }
    }

    root.addEventListener('click', (event) => {
        const trigger = event.target.closest('[data-report-url]');
        if (trigger) openDetail(trigger);
        const edit = event.target.closest('[data-report-editor]');
        if (edit) {
            editUrl = edit.dataset.reportEditor;
            modal.hide();
        }
    });
    root.addEventListener('input', (event) => {
        if (event.target.matches('[data-report-search]')) filterRows(event.target.closest('[data-report-table]'));
    });
    root.addEventListener('change', (event) => {
        if (event.target.matches('[data-report-sort], [data-report-type]')) {
            filterRows(event.target.closest('[data-report-table]'), event.target.matches('[data-report-sort]'));
        }
    });
    modalElement.addEventListener('hide.bs.modal', () => request?.abort());
    modalElement.addEventListener('hidden.bs.modal', () => {
        const trigger = findTrigger(activeUrl);
        activeUrl = null;
        content.replaceChildren();
        if (editUrl && trigger) {
            returnUrl = trigger.dataset.reportUrl;
            root.dispatchEvent(new CustomEvent('equipment:report-editor', { detail: { trigger, url: editUrl } }));
        } else {
            trigger?.focus();
        }
        editUrl = null;
    });
    document.getElementById('equipment-workspace').addEventListener('hidden.bs.modal', () => {
        const trigger = returnUrl && findTrigger(returnUrl);
        returnUrl = null;
        if (trigger) openDetail(trigger);
    });

    function openDetail(trigger) {
        activeUrl = trigger.dataset.reportUrl;
        detailState = {};
        title.textContent = trigger.textContent.trim();
        modal.show(trigger);
        loadDetail(activeUrl);
    }
    root.addEventListener('equipment:before-fragments', () => {
        for (const panel of overview.querySelectorAll('[data-report-panel]')) {
            const key = panel.dataset.reportPanel;
            panelStates.set(key, { ...captureControls(panel, panelStates.get(key)), open: panel.open });
        }
        if (activeUrl) {
            request?.abort();
            detailState = captureControls(content, detailState);
        }
    });
    function restorePanels() {
        for (const panel of overview.querySelectorAll('[data-report-panel]')) {
            const state = panelStates.get(panel.dataset.reportPanel);
            if (state) panel.open = state.open;
            restoreControls(panel, state);
        }
        if (activeUrl) {
            if (findTrigger(activeUrl)) loadDetail(activeUrl);
            else modal.hide();
        }
    }
    root.addEventListener('equipment:fragments', restorePanels);
    restorePanels();
})();
