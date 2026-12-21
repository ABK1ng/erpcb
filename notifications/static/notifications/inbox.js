(() => {
    const badge = document.querySelector("[data-notification-count]");
    const unreadStatus = document.getElementById("notification-unread-status");
    const indicator = document.getElementById("profile-unread-indicator");
    const messageBadge = document.getElementById("profile-menu-unread-count");
    const inbox = document.querySelector("[data-notification-inbox]");
    const headers = { "X-Notification-Fragment": "1" };
    let countVersion = 0;

    function displayCount(count) {
        if (!badge) return;
        const value = String(count);
        if (badge.textContent !== value) badge.textContent = value;
        badge.hidden = count === 0;
        indicator.hidden = count === 0 && messageBadge.hidden;
        const status = count ? `Непрочитанных уведомлений: ${value}` : "";
        if (unreadStatus && unreadStatus.textContent !== status) unreadStatus.textContent = status;
    }

    async function refreshCount() {
        if (document.hidden || !badge) return;
        const version = ++countVersion;
        try {
            const response = await fetch(badge.dataset.notificationCount, { cache: "no-store" });
            if (!response.ok || response.redirected) return;
            const { count } = await response.json();
            if (version === countVersion) displayCount(count);
        } catch {
            // Сохраняем последний счётчик до следующей проверки.
        }
    }

    if (badge) {
        window.setInterval(refreshCount, 30000);
        document.addEventListener("visibilitychange", refreshCount);
    }
    if (!inbox) return;

    const results = inbox.querySelector("[data-notification-results]");
    const status = inbox.querySelector("[data-notification-status]");
    let busy = false;
    let requestId = 0;

    async function request(url, options = {}) {
        const response = await fetch(url, { ...options, cache: "no-store", headers });
        if (!response.ok || response.redirected) throw new Error();
        return response;
    }

    async function load(url, push = false) {
        const id = ++requestId;
        status.textContent = "";
        try {
            const response = await request(url);
            const html = await response.text();
            if (id !== requestId) return;
            results.innerHTML = html;
            if (push && url !== location.href) history.pushState(null, "", url);
        } catch {
            if (id === requestId) status.textContent = "Не удалось обновить уведомления. Повторите попытку.";
        }
    }

    inbox.addEventListener("click", (event) => {
        const link = event.target.closest("[data-notification-page]");
        if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        load(link.href, true);
    });
    inbox.addEventListener("submit", async (event) => {
        event.preventDefault();
        const form = event.target;
        const body = new FormData(form);
        if (form.matches("[data-notification-filter]")) {
            const url = new URL(form.action);
            url.search = new URLSearchParams(body);
            await load(url.href, true);
            return;
        }
        if (busy) return;
        busy = true;
        const button = event.submitter;
        if (button) button.disabled = true;
        status.textContent = "";
        try {
            const response = await request(form.action, { method: "POST", body });
            const { count } = await response.json();
            countVersion++;
            displayCount(count);
            await load(location.href);
        } catch {
            status.textContent = "Не удалось отметить уведомления. Повторите попытку.";
        } finally {
            if (button) button.disabled = false;
            busy = false;
        }
    });
    window.addEventListener("popstate", () => load(location.href));
})();
