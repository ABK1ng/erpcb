(() => {
    const catalog = document.getElementById('order-catalog');
    const dashboard = document.getElementById('production-dashboard');
    const calendar = document.getElementById('production-calendar');
    const detail = document.getElementById('order-detail');
    const feedback = document.getElementById('order-feedback');
    const dialog = document.getElementById('order-command-modal');
    const body = document.getElementById('order-command-content');
    const title = document.getElementById('order-command-title');
    const modal = dialog && bootstrap.Modal.getOrCreateInstance(dialog);
    let navigation;
    let loadingTarget;
    let commandRequest;
    let commandLink;
    let commandUrl;
    let submitting = false;
    const unconfirmedForms = new WeakSet();

    function announce(message, tone = 'body-secondary', orderUrl) {
        feedback.textContent = message;
        if (orderUrl) {
            const link = document.createElement('a');
            link.href = orderUrl;
            link.textContent = 'Открыть заказ';
            feedback.append(' ', link);
        }
        feedback.className = `small mb-2 text-${tone}`;
        feedback.hidden = !message;
    }

    async function loadPage(url, { push = true, replaceHeader = false, message = '', orderUrl } = {}) {
        navigation?.abort();
        loadingTarget?.removeAttribute('aria-busy');
        const controller = new AbortController();
        navigation = controller;
        const target = catalog || dashboard || calendar || (replaceHeader ? detail : document.getElementById('order-sections'));
        loadingTarget = target;
        const fragment = catalog ? 'catalog' : dashboard ? 'dashboard' : calendar ? 'calendar' : replaceHeader ? 'detail' : 'section';
        target.setAttribute('aria-busy', 'true');
        announce('Загрузка…');
        try {
            const response = await fetch(url, {
                signal: controller.signal,
                headers: { 'X-Orders-Fragment': fragment },
            });
            if (!response.ok || response.redirected) throw new Error();
            const html = await response.text();
            if (navigation !== controller) return;
            target.innerHTML = html;
            if (push && url.href !== location.href) history.pushState(null, '', url);
            if (url.hash) {
                const anchor = document.getElementById(url.hash.slice(1));
                anchor?.scrollIntoView();
                anchor?.focus({ preventScroll: true });
            }
            announce(message, 'success', orderUrl);
            if (message) feedback.focus();
        } catch {
            if (navigation === controller) {
                announce(message ? `${message} Не удалось обновить данные. Обновите страницу.` :
                    'Не удалось загрузить данные. Повторите действие или обновите страницу.', 'danger', orderUrl);
            }
        } finally {
            if (navigation === controller) {
                target.removeAttribute('aria-busy');
                loadingTarget = null;
                navigation = null;
            }
        }
    }

    function configureCreateForm(container) {
        const versions = container.querySelector('#order-approved-versions');
        if (!versions) return;
        const form = versions.closest('form');
        const options = JSON.parse(versions.textContent);
        function update() {
            const approved = options[form.elements.equipment.value];
            form.elements.version.replaceChildren(approved ? new Option(approved.number, approved.id, true, true) :
                new Option('Сначала выберите оборудование', ''));
        }
        form.elements.equipment.addEventListener('change', update);
        update();
    }

    function showForm(html) {
        body.innerHTML = html;
        const form = body.querySelector('[data-order-form]');
        title.textContent = form.dataset.title;
        configureCreateForm(body);
    }

    async function loadCommand(link, url = new URL(link.href)) {
        if (submitting) return;
        commandRequest?.abort();
        const controller = new AbortController();
        commandRequest = controller;
        commandLink = link;
        commandUrl = url;
        title.textContent = link.textContent.trim();
        body.textContent = 'Загрузка…';
        modal.show();
        try {
            const response = await fetch(url, {
                signal: controller.signal,
                headers: { 'X-Orders-Fragment': 'command' },
            });
            if (!response.ok || response.redirected) throw new Error();
            const html = await response.text();
            if (commandRequest === controller) showForm(html);
        } catch {
            if (commandRequest === controller) body.textContent = 'Не удалось открыть форму. Обновите страницу и повторите действие.';
        }
    }

    async function submitCommand(form) {
        if (submitting || unconfirmedForms.has(form)) return;
        submitting = true;
        const button = form.querySelector('[type="submit"]');
        const status = form.querySelector('[data-order-form-feedback]');
        button.disabled = true;
        status.hidden = false;
        status.textContent = 'Сохраняем…';
        try {
            const response = await fetch(form.action, {
                method: 'POST', body: new FormData(form), headers: { 'X-Orders-Fragment': 'command' },
            });
            if (response.status === 409 || response.status === 422) {
                showForm(await response.text());
                if (response.status === 409 && (detail || calendar)) {
                    const retry = document.createElement('button');
                    retry.type = 'button';
                    retry.className = 'btn btn-sm btn-outline-secondary mt-2';
                    retry.textContent = 'Загрузить актуальную форму';
                    retry.addEventListener('click', () => loadCommand(commandLink, commandUrl));
                    body.append(retry);
                }
                return;
            }
            if (!response.ok || response.redirected) throw new Error();
            const { url, message } = await response.json();
            submitting = false;
            modal.hide();
            loadPage(new URL(location.href), {
                push: false, replaceHeader: Boolean(detail), message,
                orderUrl: catalog?.dataset.showCreatedLink ? url : undefined,
            });
        } catch {
            unconfirmedForms.add(form);
            status.classList.add('text-danger');
            status.textContent = 'Не удалось подтвердить сохранение. Закройте форму и проверьте данные перед повтором.';
        } finally {
            submitting = false;
            button.disabled = unconfirmedForms.has(form);
        }
    }

    async function exportOrder(form) {
        const button = form.querySelector('button[type="submit"]');
        if (button.disabled) return;
        const error = form.querySelector('[data-order-export-error]');
        const genericError = 'Не удалось скачать отчёт. Повторите попытку.';
        button.disabled = true;
        error.hidden = true;
        try {
            const response = await fetch(form.action);
            if (!response.ok) {
                if (response.status === 403) throw new Error('Нет доступа к отчёту.');
                if (response.headers.get('Content-Type')?.includes('application/json')) {
                    throw new Error((await response.json()).error || genericError);
                }
            }
            const disposition = response.headers.get('Content-Disposition');
            if (!response.ok || !disposition?.startsWith('attachment')) throw new Error(genericError);
            const encoded = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
            const filename = encoded ? decodeURIComponent(encoded) : 'Производственный заказ.xlsx';
            const url = URL.createObjectURL(await response.blob());
            const link = document.createElement('a');
            link.href = url;
            link.download = filename;
            document.body.append(link);
            link.click();
            link.remove();
            setTimeout(() => URL.revokeObjectURL(url), 30000);
        } catch (failure) {
            error.textContent = failure instanceof TypeError ? genericError : failure.message;
            error.hidden = false;
        } finally {
            button.disabled = false;
        }
    }

    configureCreateForm(document);
    document.addEventListener('submit', (event) => {
        const form = event.target;
        if (form.matches('[data-order-export]')) {
            event.preventDefault();
            exportOrder(form);
        } else if (form.id === 'order-filters' || form.matches('[data-order-filters]')) {
            event.preventDefault();
            const url = new URL(form.action);
            for (const [name, value] of new FormData(form)) {
                if (value.trim()) url.searchParams.set(name, value.trim());
            }
            loadPage(url);
        } else if (dialog?.contains(form) && form.matches('[data-order-form]')) {
            event.preventDefault();
            submitCommand(form);
        } else if (form.matches('[data-order-form]')) {
            form.querySelector('[type="submit"]').disabled = true;
        }
    });

    document.addEventListener('change', (event) => {
        const field = event.target;
        const group = field.closest('[data-order-selection]');
        if (!group) return;
        const all = group.querySelector('[data-order-select-all]');
        const inputs = [...group.querySelectorAll('[data-order-select]')];
        if (field === all) inputs.forEach((input) => { input.checked = all.checked; });
        if (!all) return;
        const count = inputs.filter((input) => input.checked).length;
        all.checked = count > 0 && count === inputs.length;
        all.indeterminate = count > 0 && count < inputs.length;
    });

    if (modal) {
        dialog.addEventListener('hide.bs.modal', (event) => {
            if (submitting) event.preventDefault();
        });
        dialog.addEventListener('hidden.bs.modal', () => {
            commandRequest?.abort();
            commandLink?.focus();
        });
    }
    if (catalog || detail || dashboard || calendar || modal) {
        document.addEventListener('click', (event) => {
            if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            const link = event.target.closest('a');
            if (!link) return;
            if (modal && link.matches('[data-order-command]')) {
                event.preventDefault();
                const url = new URL(link.href);
                const group = link.closest('[data-order-selection]');
                if (group && link.matches('[data-order-use-selection]')) {
                    group.querySelectorAll('[data-order-select]:checked').forEach((input) => {
                        url.searchParams.append(input.name, input.value);
                    });
                }
                loadCommand(link, url);
            } else if (modal && link.matches('[data-order-cancel]') && dialog.contains(link)) {
                event.preventDefault();
                modal.hide();
            } else if (link.matches('[data-order-link]')) {
                event.preventDefault();
                loadPage(new URL(link.href));
            }
        });
        window.addEventListener('popstate', () => loadPage(new URL(location.href), { push: false }));
    }
    window.addEventListener('pageshow', (event) => {
        if (event.persisted) document.querySelectorAll('[data-order-form] button[type="submit"]').forEach((button) => {
            button.disabled = false;
        });
    });
})();
