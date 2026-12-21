document.querySelectorAll('[data-inventory-count]').forEach((form) => {
    const nomenclature = form.querySelector('select[name$="-nomenclature"]');
    const category = form.dataset.inventoryCount;

    function showField(name, visible) {
        const container = form.querySelector(`[data-inventory-field="${name}"]`);
        const input = container.querySelector('input');
        container.hidden = !visible;
        input.disabled = !visible;
        input.required = visible;
    }

    function updateFields() {
        const unit = nomenclature.selectedOptions[0]?.dataset.unit;
        showField('length_mm', unit === 'm');
        if (category === 'metal') {
            showField('width_mm', unit === 'sheet');
            showField('height_mm', unit === 'sheet');
        } else {
            showField('quantity', unit === 'pcs' || unit === 'kg');
            const label = form.querySelector('[data-inventory-field="quantity"] label');
            label.textContent = unit === 'kg' ? 'Масса, кг' : 'Количество, шт.';
        }
    }

    nomenclature.addEventListener('change', updateFields);
    updateFields();
});
