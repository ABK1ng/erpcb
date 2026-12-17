const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '../static/orders/orders.js'), 'utf8');

function fixture(fetch, selected = []) {
    const handlers = new Map();
    const button = {disabled: false};
    const feedback = {classList: {add() {}}};
    const form = {
        action: 'https://erp.test/orders/1/manage/assign/',
        dataset: {title: 'Назначить исполнителей'},
        matches: (selector) => selector === '[data-order-form]',
        querySelector: (selector) => selector === '[type="submit"]' ? button : feedback,
    };
    const modal = {contains: () => true, addEventListener() {}};
    const modalBody = {querySelector: (selector) => selector === '[data-order-form]' ? form : null};
    const elements = {'order-command-modal': modal, 'order-command-content': modalBody, 'order-command-title': {}};
    const group = {querySelectorAll: () => selected};
    const link = {
        href: 'https://erp.test/orders/1/manage/assign/',
        textContent: 'Назначить исполнителей',
        matches: () => true,
        closest: (selector) => selector === 'a' ? link : group,
    };
    vm.runInNewContext(script, {
        document: {
            getElementById: (id) => elements[id],
            querySelector: () => null,
            addEventListener: (type, callback) => handlers.set(type, callback),
        },
        window: {addEventListener() {}},
        bootstrap: {Modal: {getOrCreateInstance: () => ({show() {}})}},
        fetch, URL, AbortController, FormData: class {},
    });
    return {
        button, feedback,
        click: () => handlers.get('click')({target: link, button: 0, preventDefault() {}}),
        submit: () => handlers.get('submit')({target: form, preventDefault() {}}),
    };
}

test('bulk command opens the server form with all checked rows', () => {
    const calls = [];
    const ui = fixture((url, options) => {
        calls.push([url, options]);
        return Promise.resolve({ok: true, text: async () => '<form></form>'});
    }, [{name: 'task_ids', value: 3}, {name: 'task_ids', value: 8}]);
    ui.click();
    assert.deepEqual(calls[0][0].searchParams.getAll('task_ids'), ['3', '8']);
    assert.equal(calls[0][1].headers['X-Orders-Fragment'], 'command');
});

test('pending and unconfirmed submissions block duplicate requests', async () => {
    let reject;
    let calls = 0;
    const ui = fixture(() => {
        calls += 1;
        return new Promise((resolve, rejectRequest) => { reject = rejectRequest; });
    });
    ui.submit();
    assert.equal(ui.button.disabled, true);
    ui.submit();
    assert.equal(calls, 1);
    reject(new Error('offline'));
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(ui.button.disabled, true);
    assert.match(ui.feedback.textContent, /Не удалось подтвердить сохранение/);
    ui.submit();
    assert.equal(calls, 1);
});


function dashboardFixture(fetch) {
    const listeners = new Map();
    const attributes = new Map();
    const feedback = {};
    const target = {
        innerHTML: 'Текущая сводка',
        setAttribute: (key, value) => attributes.set(key, value),
        removeAttribute: (key) => attributes.delete(key),
    };
    const location = {href: 'https://erp.test/orders/production/'};
    const visits = [];
    let focused = false;
    const anchor = {scrollIntoView() {}, focus() { focused = true; }};
    const elements = {
        'production-dashboard': target, 'order-feedback': feedback, 'dashboard-occupancy': anchor,
    };
    vm.runInNewContext(script, {
        document: {
            getElementById: (id) => elements[id],
            querySelector: () => null,
            addEventListener: (type, callback) => listeners.set(type, callback),
        },
        window: {addEventListener: (type, callback) => listeners.set(type, callback)},
        location, history: {pushState: (_, _title, url) => visits.push(location.href = url.href)},
        fetch, URL, AbortController,
        FormData: class { constructor(form) { return form.values; } },
    });
    return {
        target, feedback, visits, attributes, focused: () => focused,
        submit(values) {
            listeners.get('submit')({target: {
                action: location.href.split('?')[0], values, matches: (selector) => selector === '[data-order-filters]',
            }, preventDefault() {}});
        },
        click(href) {
            const link = {href, matches: (selector) => selector === '[data-order-link]', closest: () => link};
            listeners.get('click')({target: link, button: 0, preventDefault() {}});
        },
        back(href) {
            location.href = href;
            listeners.get('popstate')();
        },
    };
}

test('dashboard requests filtered fragments, aborts obsolete loads and restores history', async () => {
    const requests = [];
    const ui = dashboardFixture((url, options) => new Promise((resolve) => requests.push({url, options, resolve})));
    ui.submit([['period', 'custom'], ['first', '2026-12-01'], ['last', '2026-12-16'], ['equipment', '']]);
    assert.equal(requests[0].options.headers['X-Orders-Fragment'], 'dashboard');
    assert.equal(ui.attributes.get('aria-busy'), 'true');
    assert.equal(requests[0].url.searchParams.get('first'), '2026-12-01');
    assert.equal(requests[0].url.searchParams.has('equipment'), false);
    ui.click('https://erp.test/orders/production/?metric=busy#dashboard-occupancy');
    assert.equal(requests[0].options.signal.aborted, true);
    requests[1].resolve({ok: true, text: async () => 'Занятость'});
    requests[0].resolve({ok: true, text: async () => 'Устаревшая сводка'});
    await new Promise(setImmediate);
    assert.equal(ui.target.innerHTML, 'Занятость');
    assert.equal(ui.attributes.has('aria-busy'), false);
    assert.deepEqual(ui.visits, ['https://erp.test/orders/production/?metric=busy#dashboard-occupancy']);
    assert.equal(ui.focused(), true);
    ui.back('https://erp.test/orders/production/');
    requests[2].resolve({ok: true, text: async () => 'Сводка'});
    await new Promise(setImmediate);
    assert.equal(ui.target.innerHTML, 'Сводка');
    assert.equal(ui.visits.length, 1);
});

test('dashboard preserves results and clears loading on a failed fragment response', async () => {
    const ui = dashboardFixture(async () => ({ok: false}));
    ui.submit([['period', 'month']]);
    await new Promise(setImmediate);
    assert.equal(ui.target.innerHTML, 'Текущая сводка');
    assert.equal(ui.attributes.has('aria-busy'), false);
    assert.equal(ui.visits.length, 0);
    assert.match(ui.feedback.textContent, /Не удалось загрузить данные/);
});
