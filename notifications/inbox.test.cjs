const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "static/notifications/inbox.js"), "utf8");

function setup(fetch, { hasInbox = true } = {}) {
    const listeners = {};
    const results = { innerHTML: "" };
    const status = { textContent: "" };
    const badge = { textContent: "0", hidden: true, dataset: { notificationCount: "/unread/" } };
    const unreadStatus = { textContent: "" };
    const indicator = { hidden: true };
    const messages = { hidden: true };
    const elements = {
        "notification-unread-status": unreadStatus,
        "profile-unread-indicator": indicator,
        "profile-menu-unread-count": messages,
    };
    const inbox = {
        querySelector: (selector) => selector.includes("status") ? status : results,
        addEventListener: (type, callback) => { listeners[type] = callback; },
    };
    const document = {
        hidden: false,
        querySelector: (selector) => selector.includes("count") ? badge : hasInbox ? inbox : null,
        getElementById: (id) => elements[id],
        addEventListener: (type, callback) => { listeners[type] = callback; },
    };
    const location = { href: "https://erp.test/notifications/" };
    vm.runInNewContext(source, {
        document,
        location,
        fetch,
        URL,
        URLSearchParams,
        FormData: class { constructor(form) { return form.data; } },
        history: { pushState: (_state, _title, url) => { location.href = url; } },
        window: {
            setInterval: (fn, delay) => { assert.equal(delay, 30000); listeners.poll = fn; },
            addEventListener: () => {},
        },
    });
    return { listeners, badge, unreadStatus, indicator, messages, document, results, location };
}

test("счётчик уведомлений обновляется в меню профиля и учитывает сообщения на аватаре", async () => {
    let calls = 0;
    const { listeners, document, badge, unreadStatus, indicator, messages } = setup(async (url) => {
        assert.equal(url, "/unread/");
        calls++;
        return { ok: true, json: async () => ({ count: calls === 1 ? 3 : 0 }) };
    }, { hasInbox: false });
    document.hidden = true;
    await listeners.poll();
    assert.equal(calls, 0);
    document.hidden = false;
    await listeners.visibilitychange();
    assert.equal(badge.textContent, "3");
    assert.equal(badge.hidden, false);
    assert.equal(indicator.hidden, false);
    assert.equal(unreadStatus.textContent, "Непрочитанных уведомлений: 3");
    messages.hidden = false;
    await listeners.poll();
    assert.equal(badge.hidden, true);
    assert.equal(indicator.hidden, false);
    assert.equal(unreadStatus.textContent, "");
    messages.hidden = true;
    await listeners.poll();
    assert.equal(indicator.hidden, true);
});

test("фильтр обновляет фрагмент, а отметка передаёт CSRF и сохраняет фильтр", async () => {
    const requests = [];
    const { listeners, results, badge, indicator, location } = setup(async (url, options) => {
        requests.push({ url, options });
        return { ok: true, text: async () => "<ul></ul>", json: async () => ({ count: 0 }) };
    });
    const form = { action: location.href, matches: () => true, data: { mode: "unread", category: "work" } };
    await listeners.submit({ target: form, preventDefault() {} });
    assert.equal(results.innerHTML, "<ul></ul>");
    assert.equal(location.href, "https://erp.test/notifications/?mode=unread&category=work");
    badge.hidden = false;
    badge.textContent = "1";
    indicator.hidden = false;
    const mark = { action: "/notifications/1/read/", matches: () => false, data: { csrfmiddlewaretoken: "test" } };
    await listeners.submit({ target: mark, preventDefault() {} });
    assert.equal(requests[1].options.method, "POST");
    assert.equal(requests[1].options.body.csrfmiddlewaretoken, "test");
    assert.equal(requests[2].url, location.href);
    assert.equal(badge.textContent, "0");
    assert.equal(badge.hidden, true);
    assert.equal(indicator.hidden, true);
});
