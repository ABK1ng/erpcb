(() => {
    'use strict';

    const content = document.querySelector('#workspace-content');
    if (!content) return;

    const refresh = document.querySelector('#workspace-refresh');
    const feedback = document.querySelector('#workspace-feedback');
    const headers = {'X-Orders-Fragment': 'workspace'};
    const stateFields = ['day', 'active_task', 'shift_kind', 'shift_id', 'shift_end', 'can_start_overtime'];
    const drafts = new Map();
    let snapshot = readSnapshot();
    let busy = false;
    let polling = false;
    let needsReview = false;
    let revision = 0;

    function readSnapshot() {
        return JSON.parse(content.querySelector('#workspace-snapshot').textContent);
    }

    function show(message, tone) {
        feedback.className = `alert alert-${tone}`;
        feedback.textContent = message;
        feedback.hidden = false;
    }

    function enhanceForms() {
        const canGenerate = typeof globalThis.crypto?.getRandomValues === 'function';
        for (const button of content.querySelectorAll('[data-work-new-code]')) button.hidden = !canGenerate;
    }

    function remember(form) {
        const fields = [...form.querySelectorAll('input:not([type="hidden"]), textarea')];
        if (fields.some(field => field.value)) {
            drafts.set(form.dataset.workForm, Object.fromEntries(fields.map(field => [field.name, field.value])));
        } else {
            drafts.delete(form.dataset.workForm);
        }
    }

    function setBusy(value) {
        if (value) revision += 1;
        busy = value;
        refresh.disabled = value;
        for (const button of content.querySelectorAll('button')) button.disabled = value;
    }

    async function fetchWithTimeout(url, options) {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 15000);
        try {
            const response = await fetch(url, {credentials: 'same-origin', ...options, signal: controller.signal});
            if (response.redirected) throw new Error('Сеанс завершён. Войдите в ERP и проверьте данные.');
            const data = response.headers.get('content-type')?.includes('application/json')
                ? await response.json() : await response.text();
            return {ok: response.ok, status: response.status, data};
        } finally {
            clearTimeout(timer);
        }
    }

    async function reload() {
        const {ok, data} = await fetchWithTimeout(window.location.href, {headers});
        if (!ok || typeof data !== 'string') throw new Error('Обновление недоступно.');
        const page = new DOMParser().parseFromString(data, 'text/html');
        if (!page.querySelector('#workspace-snapshot')) throw new Error('Рабочее пространство недоступно.');
        const opened = new Map([...content.querySelectorAll('details[data-work-details]')]
            .map(details => [details.dataset.workDetails, details.open]));
        const previousTask = snapshot.active_task;
        content.replaceChildren(...page.body.childNodes);
        snapshot = readSnapshot();
        for (const details of content.querySelectorAll('details[data-work-details]')) {
            const key = details.dataset.workDetails;
            if (key === `task-${snapshot.active_task}` && previousTask !== snapshot.active_task) continue;
            if (opened.has(key)) details.open = opened.get(key);
        }
        for (const form of content.querySelectorAll('form[data-work-form]')) {
            const fields = drafts.get(form.dataset.workForm);
            if (!fields) continue;
            for (const [name, value] of Object.entries(fields)) {
                const field = form.elements.namedItem(name);
                if (field) field.value = value;
            }
        }
        needsReview = false;
        enhanceForms();
    }

    async function refreshWorkspace() {
        if (busy) return;
        setBusy(true);
        try {
            await reload();
            show('Данные обновлены.', 'success');
        } catch {
            show('Не удалось обновить данные. Повторите обновление.', 'warning');
        } finally {
            setBusy(false);
        }
    }

    function showFormError(form, message) {
        let error = form.querySelector('[data-work-error]');
        if (!error) {
            error = document.createElement('div');
            error.dataset.workError = '';
            error.className = 'alert alert-danger mt-2 mb-0';
            error.setAttribute('role', 'alert');
            form.append(error);
        }
        error.textContent = message;
    }

    async function submit(event) {
        const form = event.target.closest('form[data-work-form]');
        if (!form) return;
        event.preventDefault();
        if (busy) return;
        if (needsReview) {
            showFormError(form, 'Нажмите «Обновить» и проверьте состояние работы перед отправкой.');
            return;
        }

        remember(form);
        const body = new FormData(form, event.submitter);
        form.querySelector('[data-work-error]')?.remove();
        setBusy(true);
        try {
            let result;
            try {
                result = await fetchWithTimeout(form.action, {method: 'POST', headers, body});
            } catch {
                needsReview = true;
                showFormError(form, 'Сервер не подтвердил действие. Введённые данные сохранены. Обновите страницу кнопкой «Обновить» и проверьте результат.');
                return;
            }
            const {ok, data, status} = result;
            if (!ok || typeof data?.message !== 'string') {
                needsReview = status === 409 || status >= 500 || typeof data?.message !== 'string';
                showFormError(form, data?.message || 'Не удалось подтвердить действие. Обновите данные и проверьте результат.');
                return;
            }
            drafts.delete(form.dataset.workForm);
            show(data.message, 'success');
            try {
                await reload();
            } catch {
                needsReview = true;
                show(`${data.message} Нажмите «Обновить», чтобы увидеть изменения.`, 'warning');
            }
        } finally {
            setBusy(false);
        }
    }

    async function updateClock() {
        if (busy || polling || document.hidden) return;
        polling = true;
        const beforeRequest = revision;
        const clockStatus = content.querySelector('[data-work-clock-status]');
        try {
            const {ok, data} = await fetchWithTimeout(content.dataset.timeUrl, {headers});
            if (busy || revision !== beforeRequest) return;
            if (!ok || !data?.times) throw new Error('Показания недоступны.');
            clockStatus.hidden = true;
            for (const field of content.querySelectorAll('[data-work-clock]')) {
                const key = field.dataset.workClock;
                if (key === 'current_time' && snapshot.active_task !== data.active_task) continue;
                field.textContent = data[key] ?? data.times[key];
            }
            const shiftOrTaskChanged = stateFields.some(key => snapshot[key] !== data[key]);
            const activeWorkChanged = snapshot.active_revision !== data.active_revision && !drafts.size;
            if (!needsReview && (shiftOrTaskChanged || activeWorkChanged)) {
                setBusy(true);
                try {
                    await reload();
                } finally {
                    setBusy(false);
                }
            }
        } catch {
            if (revision === beforeRequest) clockStatus.hidden = false;
        } finally {
            polling = false;
        }
    }

    content.addEventListener('input', event => {
        const form = event.target.closest('form[data-work-form]');
        if (form) remember(form);
    });
    content.addEventListener('click', event => {
        const button = event.target.closest('[data-work-new-code]');
        if (!button) return;
        const code = button.form.elements.namedItem('joint_id');
        if (code.value) return;
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        bytes[6] = (bytes[6] & 15) | 64;
        bytes[8] = (bytes[8] & 63) | 128;
        const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
        code.value = [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
        remember(button.form);
        code.select();
    });
    content.addEventListener('submit', submit);
    refresh.addEventListener('click', refreshWorkspace);
    document.addEventListener('visibilitychange', updateClock);
    refresh.hidden = false;
    enhanceForms();
    setInterval(updateClock, 5000);
})();
