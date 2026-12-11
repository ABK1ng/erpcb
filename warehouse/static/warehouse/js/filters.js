(function () {
    'use strict';

    const form = document.querySelector('form[data-results-url][data-results-id]');
    if (!form) return;

    const results = document.getElementById(form.dataset.resultsId);
    const errorBox = document.getElementById(form.dataset.errorId);
    let request;
    let inputDelay;

    async function updateResults(pageNumber) {
        clearTimeout(inputDelay);
        request?.abort();
        const controller = new AbortController();
        request = controller;
        const params = new URLSearchParams();
        for (const [name, value] of new FormData(form)) {
            if (value.trim()) params.set(name, value.trim());
        }
        if (pageNumber) params.set('page', pageNumber);

        const endpoint = new URL(form.dataset.resultsUrl, document.baseURI);
        const page = new URL(form.action);
        endpoint.search = page.search = params.toString();
        results.setAttribute('aria-busy', 'true');
        errorBox.hidden = true;

        try {
            const response = await fetch(endpoint, {signal: controller.signal, cache: 'no-store'});
            if (!response.ok) throw new Error('Ошибка загрузки результатов');
            const html = await response.text();
            if (controller.signal.aborted) return;
            results.innerHTML = html;
            for (const field of form.elements) {
                if (field.hasAttribute('aria-invalid')) {
                    field.removeAttribute('aria-invalid');
                    field.removeAttribute('aria-describedby');
                }
            }
            for (const error of results.querySelectorAll('[data-filter-error-for]')) {
                const field = form.elements.namedItem(error.dataset.filterErrorFor);
                field.setAttribute('aria-invalid', 'true');
                field.setAttribute('aria-describedby', error.id);
            }
            window.history.replaceState(window.history.state, '', page);
        } catch (error) {
            if (!controller.signal.aborted) {
                errorBox.hidden = false;
            }
        } finally {
            if (request === controller) results.removeAttribute('aria-busy');
        }
    }

    form.addEventListener('submit', event => {
        event.preventDefault();
        updateResults();
    });

    if (form.dataset.refreshEvent) {
        document.addEventListener(form.dataset.refreshEvent, () => updateResults());
    }

    form.addEventListener('change', event => {
        if (event.target.tagName === 'SELECT' || event.target.type === 'date') updateResults();
    });

    form.addEventListener('input', event => {
        if (!event.target.matches('input[type="search"], input[type="text"], input[type="number"]')) return;
        request?.abort();
        clearTimeout(inputDelay);
        if (!event.isComposing && !event.target.validity.badInput) {
            inputDelay = setTimeout(updateResults, 250);
        }
    });

    form.querySelector('[data-filter-reset]').addEventListener('click', event => {
        event.preventDefault();
        for (const field of form.elements) {
            if (field.name) field.value = '';
        }
        updateResults();
    });

    results.addEventListener('click', event => {
        const link = event.target.closest('[data-filter-page], [data-stock-sort]');
        if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        if (link.hasAttribute('data-stock-sort')) {
            const sort = form.elements.namedItem('sort');
            const direction = form.elements.namedItem('direction');
            if (!sort || !direction) return;
            const params = new URL(link.href).searchParams;
            sort.value = params.get('sort') || '';
            direction.value = params.get('direction') || '';
        }
        event.preventDefault();
        updateResults(link.dataset.filterPage);
    });
})();
