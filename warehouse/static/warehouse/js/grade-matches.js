(() => {
    const form = document.querySelector('[data-grade-filters]');
    const results = document.querySelector('[data-grade-results]');
    const status = document.querySelector('[data-grade-status]');
    let active;
    let timer;

    async function refresh() {
        clearTimeout(timer);
        active?.abort();
        active = new AbortController();
        const signal = active.signal;
        const url = new URL(form.action);
        url.search = new URLSearchParams(new FormData(form));
        const request = new URL(url);
        request.searchParams.set('fragment', '1');
        status.hidden = false;
        status.textContent = 'Обновляем список…';
        try {
            const response = await fetch(request, { signal });
            if (!response.ok || response.redirected) throw new Error();
            const html = await response.text();
            if (signal.aborted) return;
            results.innerHTML = html;
            history.replaceState(null, '', url);
            status.hidden = true;
        } catch {
            if (!signal.aborted) status.textContent = 'Не удалось обновить список. Повторите поиск.';
        }
    }

    form.addEventListener('submit', (event) => {
        event.preventDefault();
        refresh();
    });
    form.elements.q.addEventListener('input', () => {
        active?.abort();
        clearTimeout(timer);
        timer = setTimeout(refresh, 300);
    });
    form.elements.activity.addEventListener('change', refresh);
})();
