const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '../static/orders/workspace.js'), 'utf8');

function json(data, status = 200) {
    return {ok: status < 400, status, headers: new Headers({'content-type': 'application/json'}), json: async () => data};
}

function fixture(fetch) {
    const events = new Map();
    const quantity = {name: 'quantity', value: '2'};
    const submitter = {name: 'remaining', value: '3', disabled: false};
    const clock = {dataset: {workClock: 'current_time'}, textContent: '00:01:00'};
    const clockStatus = {hidden: true};
    const snapshot = {day: '2035-01-01', active_task: 1, active_revision: 3, shift_kind: 'regular'};
    const form = {
        action: '/orders/workspace/actions/result/', dataset: {workForm: 'result-4'},
        closest: () => form, querySelector: () => form.error,
        querySelectorAll: () => [quantity], append: element => { form.error = element; },
    };
    const content = {
        dataset: {timeUrl: '/orders/workspace/time/'},
        querySelector: selector => selector === '[data-work-clock-status]' ? clockStatus : {textContent: JSON.stringify(snapshot)},
        querySelectorAll: selector => ({button: [submitter], '[data-work-clock]': [clock]}[selector] || []),
        addEventListener: (type, handler) => events.set(type, handler),
    };
    const refresh = {addEventListener() {}};
    const feedback = {};
    vm.runInNewContext(script, {
        document: {
            hidden: false,
            querySelector: selector => ({'#workspace-content': content, '#workspace-refresh': refresh,
                '#workspace-feedback': feedback}[selector]),
            addEventListener() {},
            createElement: () => ({dataset: {}, setAttribute() {}}),
        },
        fetch, AbortController, setTimeout, clearTimeout, setInterval: callback => events.set('clock', callback),
        FormData: class {
            constructor(form, button) {
                this.form = form;
                this.button = button;
            }
        },
    });
    return {form, quantity, submitter, clock, clockStatus,
        submit: () => events.get('submit')({target: form, submitter, preventDefault() {}}),
        tick: () => events.get('clock')()};
}

test('a second tap does not send another request, and a network failure keeps the draft', async () => {
    const requests = [];
    let rejectRequest;
    const ui = fixture((url, options) => {
        requests.push([url, options]);
        return new Promise((resolve, reject) => { rejectRequest = reject; });
    });
    const sending = ui.submit();
    assert.equal(ui.submitter.disabled, true);
    await ui.submit();
    assert.equal(requests.length, 1);
    assert.equal(requests[0][1].body.button, ui.submitter);
    rejectRequest(new Error('offline'));
    await sending;
    assert.equal(ui.quantity.value, '2');
    assert.equal(ui.submitter.disabled, false);
    assert.match(ui.form.error.textContent, /Введённые данные сохранены/);
    await ui.submit();
    assert.equal(requests.length, 1);
    assert.match(ui.form.error.textContent, /проверьте состояние/);
});

test('a stale revision preserves the entered quantity and requires review before a new attempt', async () => {
    let requests = 0;
    const ui = fixture(async () => {
        requests += 1;
        return json({message: 'Заказ изменён. Обновите данные.'}, 409);
    });
    await ui.submit();
    assert.match(ui.form.error.textContent, /Заказ изменён/);
    assert.equal(ui.quantity.value, '2');
    await ui.submit();
    assert.equal(requests, 1);
});

test('clock refresh uses server time and preserves the last reading when offline', async () => {
    let reading = '01:20:00';
    const ui = fixture(async url => {
        assert.match(url, /\/time\/$/);
        if (!reading) throw new Error('offline');
        return json({day: '2035-01-01', active_task: 1, active_revision: 3, shift_kind: 'regular',
            current_time: reading, times: {regular: reading}});
    });
    await ui.tick();
    assert.equal(ui.clock.textContent, '01:20:00');
    reading = null;
    await ui.tick();
    assert.equal(ui.clock.textContent, '01:20:00');
    assert.equal(ui.clockStatus.hidden, false);
});
