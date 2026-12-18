(function () {
    'use strict';

    const container = document.getElementById('warehouseNotifications');
    const template = document.getElementById('warehouseNotificationTemplate');

    function show(type, message) {
        const notification = template.content.firstElementChild.cloneNode(true);
        notification.classList.add('alert-' + type);
        if (type === 'danger') notification.setAttribute('role', 'alert');
        notification.querySelector('[data-notification-icon]').classList.add(
            type === 'success' ? 'ti-circle-check' : 'ti-alert-circle',
        );
        notification.querySelector('[data-notification-message]').textContent = message;
        container.append(notification);

        const timer = setTimeout(dismiss, 3000);
        notification.querySelector('.btn-close').addEventListener('click', dismiss);

        function dismiss() {
            clearTimeout(timer);
            notification.remove();
        }
    }

    function validate(form) {
        const invalid = Array.from(form.elements).find(field => field.willValidate && !field.validity.valid);
        if (!invalid) return true;

        const label = invalid.labels?.[0]?.textContent.trim().replace(/\s*\*$/, '');
        show('danger', [label, invalid.validationMessage].filter(Boolean).join(' — '));
        invalid.focus();
        return false;
    }

    window.warehouseNotifications = {show, validate};
})();
