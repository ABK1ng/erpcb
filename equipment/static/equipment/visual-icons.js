for (const form of document.querySelectorAll('form[data-visual-target]')) {
    const modal = form.closest('.modal');
    const target = document.getElementById(form.dataset.visualTarget);
    const error = form.querySelector('[data-visual-error]');
    const submit = form.querySelector('button[type="submit"]');
    if (!target || !window.bootstrap) continue;
    if (!modal.dataset.returnUrl) modal.addEventListener('hidden.bs.modal', () => form.reset());

    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        error.hidden = true;
        submit.disabled = true;
        try {
            const response = await fetch(form.action, {
                method: 'POST', body: new FormData(form), headers: { 'X-Requested-With': 'XMLHttpRequest' },
            });
            if (response.status === 403) {
                error.textContent = 'Недостаточно прав для сохранения изменений. Обновите страницу.';
                error.hidden = false;
                return;
            }
            if (response.redirected || ![200, 400].includes(response.status)) throw new Error('Save failed');
            const data = await response.json();
            if (data.errors) {
                error.textContent = Object.values(data.errors).flat().map((item) => item.message).join(' ');
                error.hidden = false;
                return;
            }
            target.innerHTML = data.html;
            const select = form.querySelector('[data-icon-value]');
            const selection = select.value;
            for (const option of select.options) {
                option.defaultSelected = option.value === selection;
            }
            select.value = selection;
            if (data.url) {
                modal.setAttribute('data-visual-saved', '');
                history.replaceState(null, '', data.url);
                modal.addEventListener('hidden.bs.modal', () => {
                    modal.remove();
                    target.querySelector('.card-header a')?.focus();
                }, { once: true });
            }
            bootstrap.Modal.getOrCreateInstance(modal).hide();
        } catch {
            error.textContent = 'Не удалось сохранить изменения. Повторите попытку.';
            error.hidden = false;
        } finally {
            submit.disabled = false;
        }
    });
}
