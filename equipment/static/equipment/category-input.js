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
            const option = new Option(data.name, data.id);
            option.dataset.icon = data.icon;
            category.add(option);
            category.value = String(data.id);
            category.dispatchEvent(new Event('change', { bubbles: true }));
            document.getElementById('id_category')?.add(new Option(data.name, data.id));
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

function setupCategoryInput(root) {
    const selectedCategory = root.querySelector('#create_category');
    if (selectedCategory) {
        const categoryIcon = document.getElementById('equipment-category-icon');
        const showCategoryIcon = () => {
            const icon = selectedCategory.selectedOptions[0]?.dataset.icon || 'category';
            categoryIcon.className = `ti ti-${icon}`;
        };
        selectedCategory.addEventListener('change', showCategoryIcon);
        showCategoryIcon();
    }
    const form = root.querySelector('#equipment-inline-category');
    if (form) setupInlineCategory(form);
}

setupCategoryInput(document);
document.addEventListener('equipment:editor', (event) => setupCategoryInput(event.target));
