function setupCompositionComparison(container) {
    const root = container.querySelector('[data-composition-comparison]');
    if (!root) return;
    const find = (selector) => root.querySelector(selector);
    const parse = (selector) => JSON.parse(find(selector).textContent);
    const positions = parse('#comparison-positions');
    const fields = parse('#comparison-fields');
    const statuses = parse('#comparison-statuses');
    const search = find('[data-comparison-search]');
    const filter = find('[data-comparison-filter]');
    const previous = find('[data-comparison-prev]');
    const next = find('[data-comparison-next]');
    const rows = find('[data-comparison-rows]');
    const pageSize = 40;
    let page = 0;

    function element(tag, value = '', className = '') {
        const node = document.createElement(tag);
        node.textContent = value;
        if (className) node.className = className;
        return node;
    }

    function positionRow(position) {
        const row = element('li', '', 'list-group-item');
        const title = [statuses[position.status], position.name, position.drawing, position.kind, position.branch]
            .filter(Boolean).join(' · ');
        if (position.status === 'unchanged') {
            row.textContent = title;
            return row;
        }
        const details = element('details');
        details.append(element('summary', title, 'fw-semibold text-break'));
        if (position.reason) details.append(element('p', position.reason, 'small mb-1'));
        if (position.manual) details.append(element('p', 'Есть правки в ERP.', 'small text-warning-emphasis mb-1'));
        const wrapper = element('div', '', 'table-responsive mt-2');
        const table = element('table', '', 'table table-sm mb-0');
        const head = element('thead');
        const headings = element('tr');
        for (const label of ['Поле', 'До', 'После']) {
            const heading = element('th', label);
            heading.scope = 'col';
            headings.append(heading);
        }
        head.append(headings);
        const body = element('tbody');
        function appendField(title, before, after) {
            if (!before && !after) return;
            const line = element('tr');
            const label = element('th', title);
            label.scope = 'row';
            for (const value of [before, after]) {
                const cell = element('td', value || '—', 'text-break');
                cell.style.whiteSpace = 'pre-line';
                line.append(cell);
            }
            line.prepend(label);
            body.append(line);
        }
        const keys = position.changed.length ? position.changed : Object.keys(fields);
        for (const key of keys) appendField(fields[key], position.before[key], position.after[key]);
        if (position.material_source?.length) appendField('Исходный материал из Excel', ...position.material_source);
        table.append(head, body);
        wrapper.append(table);
        details.append(wrapper);
        row.append(details);
        return row;
    }

    function render() {
        const terms = search.value.toLocaleLowerCase('ru').trim().split(/s+/);
        const selected = filter.value;
        const matched = positions.filter((position) => {
            if (selected === 'manual' ? !position.manual : selected && position.status !== selected) return false;
            const text = [position.name, position.drawing, position.kind, position.branch, position.reason,
                ...Object.values(position.before), ...Object.values(position.after)].join(' ').toLocaleLowerCase('ru');
            return terms.every((term) => text.includes(term));
        });
        const last = Math.max(0, Math.ceil(matched.length / pageSize) - 1);
        page = Math.min(page, last);
        rows.replaceChildren(...matched.slice(page * pageSize, (page + 1) * pageSize).map(positionRow));
        find('[data-comparison-page]').textContent = matched.length
            ? `Страница ${page + 1} из ${last + 1} · Позиций: ${matched.length}` : 'Позиции не найдены';
        previous.disabled = page === 0;
        next.disabled = page >= last;
    }

    const reset = () => { page = 0; render(); };
    search.addEventListener('input', reset);
    filter.addEventListener('change', reset);
    previous.addEventListener('click', () => { page--; render(); });
    next.addEventListener('click', () => { page++; render(); });
    find('[data-comparison-controls]').hidden = false;
    find('[data-comparison-pagination]').hidden = false;
    render();
}

document.addEventListener('DOMContentLoaded', () => setupCompositionComparison(document));
