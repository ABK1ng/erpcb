const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/equipment/import-grade-matches.js'), 'utf8');

class Element {
    children = [];
    nodes = new Map();
    listeners = new Map();
    elements = {};

    querySelector(selector) { return this.nodes.get(selector); }
    querySelectorAll() { return this.nodes.get('controls'); }
    setAttribute() {}
    replaceChildren(...nodes) { this.children = nodes; }
    append(...nodes) { this.children.push(...nodes); }
    addEventListener(event, callback) { this.listeners.set(event, callback); }
    emit(event) { this.listeners.get(event)({preventDefault() {}}); }
    focus() { this.focused = true; }
    reset() {
        for (const field of Object.values(this.elements)) {
            field.value = '';
            field.checked = false;
        }
    }
}

function fixture(canManage, submit) {
    const root = new Element();
    for (const node of ['panel', 'list', 'feedback', 'error']) root.nodes.set('[data-grade-' + node + ']', new Element());
    if (canManage) {
        const form = new Element();
        form.elements = {source_key: new Element(), target_mark: new Element(), confirmed: new Element()};
        form.nodes.set('[data-grade-source]', new Element());
        form.nodes.set('[data-grade-scope]', new Element());
        root.nodes.set('[data-grade-form]', form);
    }
    root.nodes.set('controls', [new Element()]);
    const document = {createElement: () => new Element()};
    class FormData {
        constructor(form) {
            this.key = form.elements.source_key.value;
            this.target = form.elements.target_mark.value;
            this.confirmed = form.elements.confirmed.checked;
        }
    }
    const context = vm.createContext({document, FormData});
    vm.runInContext(source, context);
    return {root, controller: context.setupImportGradeMatches(root, submit)};
}

const unknown = [{key: '08X18H10', grade: '08Х18Н10', count: 3, types: ['нержавейка']}];

test('shows grouped counts and submits a confirmation for the selected grade', () => {
    let update;
    const {root, controller} = fixture(true, (data, error, done) => {
        assert.deepEqual([data.key, data.target, data.confirmed], ['08X18H10', '7', true]);
        assert.equal(error, root.querySelector('[data-grade-error]'));
        update = done;
    });
    controller.render(unknown);
    const panel = root.querySelector('[data-grade-panel]');
    const row = root.querySelector('[data-grade-list]').children[0];
    const form = root.querySelector('[data-grade-form]');
    assert.equal(panel.hidden, false);
    assert.match(row.children[0].textContent, /08Х18Н10 · Позиций: 3/);
    row.children[1].emit('click');
    assert.equal(form.hidden, false);
    assert.equal(form.elements.target_mark.focused, true);
    assert.match(form.querySelector('[data-grade-scope]').textContent, /нержавейка/);
    form.elements.target_mark.value = '7';
    form.elements.confirmed.checked = true;
    form.emit('submit');
    controller.setBusy(true);
    assert.equal(root.querySelectorAll()[0].disabled, true);
    controller.render([]);
    update();
    assert.equal(panel.hidden, true);
    assert.equal(form.hidden, true);
    assert.match(root.querySelector('[data-grade-feedback]').textContent, /Анализ обновлён/);
});

test('shows unknown grades to a read-only user without offering to save rules', () => {
    const {root, controller} = fixture(false, () => assert.fail('Read-only form must not submit'));
    controller.render(unknown);
    assert.equal(root.querySelector('[data-grade-list]').children[0].children.length, 1);
    assert.equal(root.querySelector('[data-grade-panel]').hidden, false);
});
