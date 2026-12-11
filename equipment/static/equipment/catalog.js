function setupCatalogFilters() {
    const filters = document.getElementById('equipment-filters');
    const results = document.getElementById('equipment-results');
    const loading = document.getElementById('equipment-results-loading');
    const error = document.getElementById('equipment-results-error');
    let request;
    let debounce;

    function cancelUpdate() {
        clearTimeout(debounce);
        request?.abort();
        request = null;
    }

    function collectFilters() {
        const url = new URL(filters.action);
        for (const [name, value] of new FormData(filters)) {
            if (value.trim()) url.searchParams.set(name, value);
        }
        return url;
    }

    function restoreFilters(url) {
        for (const field of filters.querySelectorAll('[name]')) {
            field.value = url.searchParams.get(field.name) ?? (field.name === 'sort' ? 'name' : '');
        }
    }

    async function refresh(url, push = true) {
        cancelUpdate();
        const currentRequest = new AbortController();
        request = currentRequest;
        if (push && location.href !== url.href) history.pushState(null, '', url);
        const endpoint = new URL(filters.dataset.resultsUrl, location.origin);
        endpoint.search = url.search;
        loading.hidden = false;
        error.hidden = true;
        results.setAttribute('aria-busy', 'true');
        try {
            const response = await fetch(endpoint, { signal: currentRequest.signal });
            if (!response.ok || response.redirected) throw new Error('Catalog request failed');
            const html = await response.text();
            if (request === currentRequest) results.innerHTML = html;
        } catch {
            if (request === currentRequest) error.hidden = false;
        } finally {
            if (request === currentRequest) {
                loading.hidden = true;
                results.setAttribute('aria-busy', 'false');
                request = null;
            }
        }
    }

    filters.addEventListener('submit', (event) => {
        event.preventDefault();
        refresh(collectFilters());
    });
    filters.addEventListener('change', (event) => {
        if (event.target.matches('select')) refresh(collectFilters());
    });
    filters.elements.q.addEventListener('input', () => {
        cancelUpdate();
        error.hidden = true;
        debounce = setTimeout(() => refresh(collectFilters()), 300);
    });

    function followFilterLink(event, selector) {
        const link = event.target.closest(selector);
        if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        const url = new URL(link.href);
        restoreFilters(url);
        refresh(url);
    }
    results.addEventListener('click', (event) => followFilterLink(event, '[data-catalog-pagination] a'));
    filters.addEventListener('click', (event) => followFilterLink(event, '[data-catalog-reset]'));
    window.addEventListener('popstate', () => {
        const url = new URL(location.href);
        restoreFilters(url);
        refresh(url, false);
    });
}

function setupInlineCategory(form) {
    const toggle = document.getElementById('equipment-category-toggle');
    const panel = document.getElementById('equipment-category-panel');
    const error = document.getElementById('equipment-category-error');
    const category = document.getElementById('create_category');
    const submit = panel.querySelector('button[type="submit"]');

    function showPanel(open) {
        panel.hidden = !open;
        toggle.setAttribute('aria-expanded', String(open));
        if (open) form.elements.namedItem('name').focus();
    }

    toggle.hidden = false;
    toggle.addEventListener('click', () => showPanel(panel.hidden));
    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        submit.disabled = true;
        error.hidden = true;
        try {
            const response = await fetch(form.action, { method: 'POST', body: new FormData(form) });
            if (response.redirected || ![201, 400].includes(response.status)) {
                throw new Error('Category request failed');
            }
            const data = await response.json();
            if (data.errors) {
                error.textContent = Object.values(data.errors).flat().map((item) => item.message).join(' ');
                error.hidden = false;
                return;
            }
            category.add(new Option(data.name, data.id, false, true));
            document.getElementById('id_category').add(new Option(data.name, data.id));
            form.reset();
            showPanel(false);
            category.focus();
        } catch {
            error.textContent = 'Не удалось сохранить категорию. Повторите попытку.';
            error.hidden = false;
        } finally {
            submit.disabled = false;
        }
    });
}

setupCatalogFilters();
const inlineCategory = document.getElementById('equipment-inline-category');
if (inlineCategory) setupInlineCategory(inlineCategory);
