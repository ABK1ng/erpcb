const normalizeIconSearch = (text) => text.toLocaleLowerCase('ru').replaceAll('ё', 'е').trim();

function setupIconPickers(root) {
    for (const picker of root.querySelectorAll('[data-icon-picker]')) {
        const select = picker.querySelector('[data-icon-value]');
        const controls = picker.querySelector('[data-icon-controls]');
        const preview = picker.querySelector('[data-icon-preview]');
        const toggle = picker.querySelector('[data-icon-toggle]');
        const reset = picker.querySelector('[data-icon-reset]');
        const panel = picker.querySelector('[data-icon-options]');
        const search = picker.querySelector('[data-icon-search]');
        const group = picker.querySelector('[data-icon-group]');
        const scroll = picker.querySelector('[data-icon-scroll]');
        const grid = picker.querySelector('[data-icon-grid]');
        const empty = picker.querySelector('[data-icon-empty]');
        const source = picker.dataset.source ? document.querySelector(picker.dataset.source) : null;
        const choices = [...select.options].filter((option) => option.dataset.group);
        const buttons = new Map();

        function updatePreview() {
            const selected = select.selectedOptions[0];
            const inherited = source?.selectedOptions[0]?.dataset.icon;
            const icon = selected?.value || (buttons.has(inherited) && inherited) ||
                picker.dataset.fallback;
            preview.querySelector('i').className = `ti ti-${icon} fs-5`;
            preview.querySelector('span').textContent = selected?.textContent.trim() || '';
            reset.disabled = !select.value;
            for (const [value, button] of buttons) {
                const active = value === select.value;
                button.setAttribute('aria-pressed', String(active));
                button.classList.toggle('btn-primary', active);
                button.classList.toggle('btn-outline-secondary', !active);
            }
        }

        function choose(value) {
            select.value = value;
            select.dispatchEvent(new Event('change', { bubbles: true }));
        }

        function openPanel(open) {
            panel.hidden = !open;
            toggle.setAttribute('aria-expanded', String(open));
            if (open) search.focus();
        }

        function setTabStop(button) {
            for (const candidate of buttons.values()) candidate.tabIndex = candidate === button ? 0 : -1;
        }

        function filterIcons() {
            const terms = normalizeIconSearch(search.value).split(/\s+/).filter(Boolean);
            let first = null;
            for (const button of buttons.values()) {
                button.hidden = (group.value !== '' && button.dataset.group !== group.value) ||
                    !terms.every((term) => button.dataset.search.includes(term));
                if (!button.hidden && !first) first = button;
            }
            const selected = buttons.get(select.value);
            setTabStop(selected && !selected.hidden ? selected : first);
            scroll.hidden = !first;
            empty.hidden = Boolean(first);
            scroll.scrollTop = 0;
        }

        for (const option of choices) {
            const button = document.createElement('button');
            const label = option.textContent.trim();
            button.type = 'button';
            button.className = 'btn btn-sm';
            button.title = label;
            button.setAttribute('aria-label', label);
            button.dataset.value = option.value;
            button.dataset.group = option.dataset.group;
            button.dataset.search = normalizeIconSearch(`${label} ${option.value} ${option.dataset.keywords}`);
            const icon = document.createElement('i');
            icon.className = `ti ti-${option.value}`;
            icon.setAttribute('aria-hidden', 'true');
            button.append(icon);
            grid.append(button);
            buttons.set(option.value, button);
        }

        grid.addEventListener('click', (event) => {
            const button = event.target.closest('button[data-value]');
            if (button) choose(button.dataset.value);
        });
        grid.addEventListener('focusin', (event) => setTabStop(event.target));
        grid.addEventListener('keydown', (event) => {
            const visible = [...buttons.values()].filter((button) => !button.hidden);
            const index = visible.indexOf(event.target);
            const columns = getComputedStyle(grid).gridTemplateColumns.split(' ').length;
            const nextIndexes = {
                ArrowLeft: index - 1, ArrowRight: index + 1, ArrowUp: index - columns, ArrowDown: index + columns,
                Home: 0, End: visible.length - 1,
            };
            if (!Object.hasOwn(nextIndexes, event.key)) return;
            event.preventDefault();
            visible[Math.min(Math.max(nextIndexes[event.key], 0), visible.length - 1)]?.focus();
        });
        search.addEventListener('input', filterIcons);
        group.addEventListener('change', filterIcons);
        search.addEventListener('keydown', (event) => {
            if (event.key === 'Enter') event.preventDefault();
        });
        panel.addEventListener('keydown', (event) => {
            if (event.key === 'Escape') {
                event.stopPropagation();
                openPanel(false);
                toggle.focus();
            }
        });
        toggle.addEventListener('click', () => openPanel(panel.hidden));
        reset.addEventListener('click', () => choose(''));
        select.addEventListener('change', updatePreview);
        source?.addEventListener('change', updatePreview);
        select.form?.addEventListener('reset', () => {
            requestAnimationFrame(() => {
                search.value = '';
                group.value = '';
                filterIcons();
                openPanel(false);
                updatePreview();
            });
        });
        filterIcons();
        updatePreview();
        select.hidden = true;
        controls.hidden = false;
    }
}

setupIconPickers(document);
document.addEventListener('equipment:editor', (event) => setupIconPickers(event.target));
