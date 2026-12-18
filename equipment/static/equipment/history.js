(() => {
    const results = document.getElementById('equipment-results');
    const modalElement = document.getElementById('equipment-history-modal');
    const modal = bootstrap.Modal.getOrCreateInstance(modalElement);
    const content = modalElement.querySelector('[data-history-content]');
    let request;
    let opener;

    results.addEventListener('click', async (event) => {
        const link = event.target.closest('[data-history-entry]');
        if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        request?.abort();
        const controller = new AbortController();
        request = controller;
        opener = link;
        content.textContent = 'Загрузка…';
        content.setAttribute('aria-busy', 'true');
        modal.show(link);
        try {
            const response = await fetch(link.href, {
                headers: { 'X-Requested-With': 'XMLHttpRequest' }, signal: controller.signal,
            });
            if (!response.ok || response.redirected) throw new Error('History request failed');
            const html = await response.text();
            if (!controller.signal.aborted) {
                content.innerHTML = html;
                setupCompositionComparison(content);
            }
        } catch {
            if (!controller.signal.aborted) content.textContent = 'Не удалось открыть подробности. Повторите действие.';
        } finally {
            if (request === controller) content.removeAttribute('aria-busy');
        }
    });

    modalElement.addEventListener('hide.bs.modal', () => request?.abort());
    modalElement.addEventListener('hidden.bs.modal', () => {
        content.replaceChildren();
        if (opener?.isConnected) opener.focus();
        else document.querySelector('#equipment-filters [name="q"]')?.focus();
    });
})();
