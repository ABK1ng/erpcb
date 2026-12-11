for (const modal of document.querySelectorAll('[data-equipment-modal]')) {
    modal.addEventListener('shown.bs.modal', () => {
        const field = modal.querySelector('[aria-invalid="true"], :invalid') ||
            modal.querySelector('input:not([type="hidden"]), select, textarea') || modal.querySelector('.btn-close');
        field?.focus();
    });

    if (modal.dataset.returnUrl) {
        modal.addEventListener('hidden.bs.modal', () => location.replace(modal.dataset.returnUrl));
    }
    if (modal.hasAttribute('data-reopen') && window.bootstrap) {
        bootstrap.Modal.getOrCreateInstance(modal).show();
    }
}
