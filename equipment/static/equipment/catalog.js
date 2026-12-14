function setupEquipmentFilters() {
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
            const response = await fetch(endpoint, {
                headers: { 'X-Requested-With': 'XMLHttpRequest' }, signal: currentRequest.signal,
            });
            if (!response.ok || response.redirected) throw new Error('Results request failed');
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
        if (event.target.matches('select, input[type="date"]')) refresh(collectFilters());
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
    results.addEventListener('click', (event) => followFilterLink(event, '[data-catalog-pagination] a, [data-filter-pagination] a'));
    filters.addEventListener('click', (event) => followFilterLink(event, '[data-catalog-reset], [data-filter-reset]'));
    window.addEventListener('popstate', () => {
        const url = new URL(location.href);
        restoreFilters(url);
        refresh(url, false);
    });
}

setupEquipmentFilters();
