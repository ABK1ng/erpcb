const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../static/equipment/detail.js'), 'utf8');

class Element {
    constructor() {
        this.dataset = {};
        this.childrenBySelector = {};
        this.listeners = {};
        this.classes = new Set();
        this.classList = {
            contains: (name) => this.classes.has(name),
            toggle: (name, force) => force ? this.classes.add(name) : this.classes.delete(name),
            remove: (name) => this.classes.delete(name),
        };
        this.isConnected = true;
    }

    addEventListener(name, callback) { this.listeners[name] = callback; }
    dispatchEvent(event) { this.listeners[event.type]?.(event); }
    querySelector(selector) { return this.childrenBySelector[selector] ?? null; }
    replaceChildren() { this.innerHTML = ''; }
    setAttribute() {}
    removeAttribute() {}
    focus() {}
}

function fixture() {
    const root = new Element();
    const workspace = new Element();
    const overview = new Element();
    const name = new Element();
    name.textContent = 'Модель';
    overview.childrenBySelector['[data-equipment-name]'] = name;
    const breadcrumb = new Element();
    const versionFeedback = new Element();
    const designerModal = new Element();
    const modalTitle = new Element();
    const elements = {
        'equipment-detail': root, 'equipment-workspace': workspace, 'equipment-overview': overview,
        'equipment-workspace-title': modalTitle, 'equipment-detail-feedback': new Element(),
        'equipment-photo-modal': new Element(),
    };
    const document = {
        getElementById: (id) => elements[id],
        querySelector: () => breadcrumb,
    };
    const workspaceSelectors = [
        '.modal-dialog', '[data-workspace-body]', '[data-unit-content]', '[data-editor-content]',
        '[data-workspace-footer]', '[data-editor-submit]', '[data-workspace-refresh]',
        '[data-workspace-fullscreen]', '[data-workspace-error]', '[data-version-retry]',
    ];
    for (const selector of workspaceSelectors) workspace.childrenBySelector[selector] = new Element();
    const editor = workspace.querySelector('[data-editor-content]');
    const submit = workspace.querySelector('[data-editor-submit]');
    const retry = workspace.querySelector('[data-version-retry]');
    root.childrenBySelector['[data-designer-modal]'] = designerModal;
    root.childrenBySelector['[data-version-feedback]'] = versionFeedback;
    root.dataset.structureUrl = '/equipment/1/versions/1/structure/';
    const calls = [];
    const responses = [];
    const pushes = [];
    const navigations = [];
    const modal = {
        show: () => workspace.classes.add('show'),
        hide: () => {
            workspace.classes.delete('show');
            workspace.dispatchEvent({ type: 'hidden.bs.modal' });
        },
    };
    const window = new Element();
    vm.runInNewContext(source, {
        document, window, URL, clearTimeout, Event, CustomEvent,
        FormData: class {
            constructor(form) { this.reason = form.elements.reason?.value; }
        },
        bootstrap: { Modal: { getOrCreateInstance: () => modal } },
        fetch: async (url, options) => {
            calls.push({ path: new URL(url, 'https://erp.example').pathname, options });
            const response = responses.shift();
            assert.ok(response, 'Unexpected fetch');
            return response;
        },
        location: { origin: 'https://erp.example', assign: (url) => navigations.push(url) },
        history: { replaceState() {}, pushState: (...args) => pushes.push(args) },
    });

    function preview(action, actionUrl) {
        const form = Object.assign(new Element(), {
            id: 'equipment-editor-form',
            action: actionUrl,
            dataset: { editorAction: action, editorTitle: 'Подтверждение' },
            hasAttribute: () => false,
            matches: () => true,
            elements: { reason: action === 'return' ? { value: '', focus() {} } : undefined },
        });
        responses.push({
            status: 200, ok: true, text: async () => {
                editor.childrenBySelector['form[data-editor-action]'] = form;
                editor.childrenBySelector['[data-version-action]'] = form;
                return 'Подтверждение';
            },
        });
        return form;
    }

    function fragment(version) {
        const url = `/equipment/1/versions/${version}/`;
        responses.push({ status: 200, ok: true, json: async () => ({
            overview: `Карточка версии ${version}`, designer: 'Форма назначения', unit: '', unit_id: null,
            structure_url: `${url}structure/`, nomenclature_url: `${url}nomenclature/`, url,
        }) });
    }

    function clickButton(button) {
        root.dispatchEvent({ type: 'click', target: { closest: (selector) => selector === 'button' ? button : null } });
    }

    function save(form) {
        editor.dispatchEvent({ type: 'submit', target: form, preventDefault() {} });
    }

    return {
        root, window, workspace, overview, versionFeedback, calls, responses, pushes, navigations,
        submit, retry, preview, fragment, clickButton, save,
    };
}

const flushEvents = () => new Promise(setImmediate);

test('creating a version replaces the card and switches its endpoints without navigation', async () => {
    const ui = fixture();
    const url = '/equipment/1/versions/1/actions/new-version/';
    const form = ui.preview('new-version', url);
    ui.clickButton({ dataset: { editorUrl: url } });
    await flushEvents();
    assert.ok(ui.workspace.classes.has('show'));

    ui.fragment(2);
    ui.save(form);
    await flushEvents();
    assert.equal(ui.calls[1].options.method, 'POST');
    assert.equal(ui.overview.innerHTML, 'Карточка версии 2');
    assert.equal(ui.root.dataset.structureUrl, '/equipment/1/versions/2/structure/');
    assert.equal(ui.root.dataset.nomenclatureUrl, '/equipment/1/versions/2/nomenclature/');
    assert.equal(ui.pushes[0][2], '/equipment/1/versions/2/');
    assert.equal(ui.versionFeedback.textContent, 'Создан черновик новой версии.');
    assert.deepEqual(ui.navigations, []);
});

test('refreshing a conflicting return confirmation keeps the typed reason', async () => {
    const ui = fixture();
    const url = '/equipment/1/versions/1/actions/return/';
    const form = ui.preview('return', url);
    ui.clickButton({ dataset: { editorUrl: url } });
    await flushEvents();
    form.elements.reason.value = 'Уточнить раскрой';

    ui.responses.push({ status: 409, ok: false, json: async () => ({ errors: ['Ревизия изменилась.'] }) });
    ui.save(form);
    await flushEvents();
    assert.equal(ui.calls[1].options.body.reason, 'Уточнить раскрой');
    assert.equal(form.elements.reason.value, 'Уточнить раскрой');
    assert.equal(ui.retry.hidden, false);
    assert.equal(ui.submit.disabled, true);

    ui.fragment(1);
    const freshForm = ui.preview('return', url);
    ui.retry.dispatchEvent({ type: 'click' });
    await flushEvents();
    assert.deepEqual(ui.calls.slice(2).map((call) => call.path), [ui.root.dataset.structureUrl, url]);
    assert.equal(freshForm.elements.reason.value, 'Уточнить раскрой');
    assert.equal(ui.retry.hidden, true);
    assert.equal(ui.submit.disabled, false);
});

test('switching a version and going back reload the version fragments', async () => {
    const ui = fixture();
    const original = ui.root.dataset.structureUrl;
    const link = {
        dataset: { versionUrl: '/equipment/1/versions/2/structure/' },
        href: '/equipment/1/versions/2/',
        getAttribute: () => null,
    };
    let intercepted = false;
    ui.fragment(2);
    ui.root.dispatchEvent({
        type: 'click', button: 0, target: { closest: () => link },
        preventDefault: () => { intercepted = true; },
    });
    await flushEvents();
    assert.ok(intercepted);
    assert.equal(ui.overview.innerHTML, 'Карточка версии 2');
    assert.equal(ui.pushes[0][2], link.href);

    ui.fragment(1);
    ui.window.dispatchEvent({ type: 'popstate', state: { equipmentStructure: original } });
    await flushEvents();
    assert.equal(ui.overview.innerHTML, 'Карточка версии 1');
    assert.equal(ui.root.dataset.structureUrl, original);
    assert.deepEqual(ui.navigations, []);
});
