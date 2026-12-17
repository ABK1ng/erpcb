const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const script = readFileSync(join(__dirname, "static/project_chats/chats.js"), "utf8");

test("отгрузка скрывает форму без нового сообщения, чтение работает и после перезагрузки", async () => {
    for (const alreadyReadOnly of [false, true]) {
        const requests = [];
        let refresh;
        let removed = false;
        const notice = { hidden: !alreadyReadOnly };
        const composer = alreadyReadOnly ? null : {
            elements: { namedItem: () => ({ addEventListener() {} }) },
            querySelector() {},
            addEventListener() {},
            remove() { removed = true; },
        };
        const next = { dataset: { latestId: "7" }, hasAttribute: () => true };
        let feed = {
            dataset: { latestId: "7" },
            hasAttribute: () => alreadyReadOnly,
            replaceWith(value) { feed = value; },
        };
        const history = {
            dataset: { feedUrl: "/feed/", readUrl: "/read/", csrfToken: "csrf" },
            scrollHeight: 100,
            clientHeight: 100,
            hasAttribute: () => false,
            querySelector: () => feed,
        };
        const badge = {
            dataset: { unreadUrl: "/unread/" },
            textContent: "0",
        };
        const elements = {
            "#chat-history": history,
            ".chat-composer": composer,
            "#chat-read-only": notice,
            "#profile-menu-unread-count": badge,
            "#profile-unread-indicator": { closest: () => ({ addEventListener() {} }) },
            "[data-notification-count]": { hidden: true },
            "#profile-unread-status": {},
        };
        runInNewContext(script, {
            document: {
                activeElement: history,
                querySelector: (selector) => elements[selector],
                querySelectorAll: () => [],
                addEventListener() {},
            },
            window: {
                setTimeout(callback) { refresh = callback; },
                clearTimeout() {},
            },
            DOMParser: class {
                parseFromString() { return { querySelector: () => next }; }
            },
            URLSearchParams,
            async fetch(url, options) {
                requests.push([url, options]);
                if (url === "/read/") return { status: 204 };
                return { ok: true, json: async () => ({ total: 0, chats: {} }), text: async () => "" };
            },
        });
        await new Promise(setImmediate);
        const [, readOptions] = requests.find(([url]) => url === "/read/");
        assert.equal(readOptions.headers["X-CSRFToken"], "csrf");
        assert.equal(readOptions.body.get("message_id"), "7");
        if (!alreadyReadOnly) {
            await refresh();
            assert.equal(removed, true);
            assert.equal(notice.hidden, false);
            assert.equal(feed, next);
        }
    }
});

test("счётчик сообщений обновляется по таймеру и учитывает уведомления на аватаре", async () => {
    let poll;
    let total = 4;
    const messages = { dataset: { unreadUrl: "/unread/" }, textContent: "0", hidden: true };
    const notifications = { hidden: true };
    const indicator = { hidden: true, closest: () => ({ addEventListener() {} }) };
    const status = { textContent: "" };
    const elements = {
        "#profile-menu-unread-count": messages,
        "#profile-unread-indicator": indicator,
        "[data-notification-count]": notifications,
        "#profile-unread-status": status,
    };
    runInNewContext(script, {
        document: {
            querySelector: (selector) => elements[selector],
            querySelectorAll: () => [],
            addEventListener() {},
        },
        window: {
            setTimeout(callback, delay) { assert.equal(delay, 5000); poll = callback; },
            clearTimeout() {},
        },
        async fetch(url) {
            assert.equal(url, "/unread/");
            return { ok: true, json: async () => ({ total, chats: {} }) };
        },
    });
    await poll();
    assert.equal(messages.textContent, "4");
    assert.equal(messages.hidden, false);
    assert.equal(indicator.hidden, false);
    assert.equal(status.textContent, "Непрочитанных сообщений: 4");
    total = 0;
    notifications.hidden = false;
    await poll();
    assert.equal(messages.hidden, true);
    assert.equal(indicator.hidden, false);
    notifications.hidden = true;
    await poll();
    assert.equal(indicator.hidden, true);
});
