const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/equipment/composition-comparison.js'), 'utf8');

class Element {
    constructor(tag = '') {
        this.tag = tag;
        this.textContent = '';
        this.value = '';
        this.style = {};
        this.children = [];
        this.nodes = new Map();
        this.listeners = new Map();
    }

    addEventListener(name, callback) { this.listeners.set(name, callback); }
    querySelector(selector) { return this.nodes.get(selector); }
    append(...nodes) { this.children.push(...nodes); }
    prepend(node) { this.children.unshift(node); }
    replaceChildren(...nodes) { this.children = nodes; }
    emit(name) { this.listeners.get(name)(); }

    get text() {
        return [this.textContent, ...this.children.map((node) => node.text)].join(' ');
    }
}

function fixture(positions) {
    const root = new Element();
    const document = new Element();
    document.createElement = (tag) => new Element(tag);
    document.nodes.set('[data-composition-comparison]', root);
    for (const selector of ['search', 'filter', 'prev', 'next', 'rows', 'page', 'controls', 'pagination']) {
        root.nodes.set(`[data-comparison-${selector}]`, new Element());
    }
    for (const [name, data] of Object.entries({
        positions, fields: { name: 'Наименование', quantity: 'Количество' },
        statuses: { added: 'Добавленные', changed: 'Изменённые', unchanged: 'Без изменений' },
    })) {
        const script = new Element();
        script.textContent = JSON.stringify(data);
        root.nodes.set(`#comparison-${name}`, script);
    }
    vm.runInNewContext(source, { document });
    document.emit('DOMContentLoaded');
    return (selector) => root.querySelector(`[data-comparison-${selector}]`);
}

function entry(name, status = 'unchanged', extra = {}) {
    return { name, status, drawing: 'А-01', kind: 'Деталь', branch: 'Рама',
        before: {}, after: {}, changed: [], ...extra };
}

test('comparison filters and paginates without replacing the page', () => {
    const get = fixture([
        ...Array.from({ length: 44 }, (_, index) => entry(`Деталь ${index + 1}`)),
        entry('Втулка', 'added', { after: { name: 'Втулка' } }),
    ]);
    assert.equal(get('rows').children.length, 40);
    get('next').emit('click');
    assert.equal(get('page').textContent, 'Страница 2 из 2 · Позиций: 45');
    get('filter').value = 'added';
    get('filter').emit('change');
    assert.equal(get('rows').children.length, 1);
    assert.match(get('rows').text, /Втулка/);
    get('search').value = 'НЕСУЩЕСТВУЮЩАЯ';
    get('search').emit('input');
    assert.equal(get('page').textContent, 'Позиции не найдены');
    assert.equal(get('next').disabled, true);
});

test('position details show old and new values and confirmed ERP changes', () => {
    const get = fixture([
        entry('Кронштейн', 'changed', {
            manual: true, before: { name: 'Старый', quantity: '3' },
            after: { name: 'Новый', quantity: '7' }, changed: ['name', 'quantity'],
        }),
        entry('Ось'),
    ]);
    get('filter').value = 'manual';
    get('filter').emit('change');
    assert.equal(get('rows').children.length, 1);
    const details = get('rows').children[0].children[0];
    assert.equal(details.tag, 'details');
    assert.match(details.text, /Есть правки в ERP/);
    assert.match(details.text, /Наименование Старый Новый/);
    assert.match(details.text, /Количество 3 7/);
    get('search').value = 'СТАРЫЙ';
    get('search').emit('input');
    assert.equal(get('rows').children.length, 1);
});
