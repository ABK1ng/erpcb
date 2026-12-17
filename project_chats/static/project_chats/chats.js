(() => {
    const badge = document.querySelector("#profile-menu-unread-count");
    if (!badge) return;

    const indicator = document.querySelector("#profile-unread-indicator");
    const notificationBadge = document.querySelector("[data-notification-count]");
    const status = document.querySelector("#profile-unread-status");
    const chatBadges = document.querySelectorAll("[data-chat-unread]");
    const history = document.querySelector("#chat-history");
    const composer = document.querySelector(".chat-composer");
    const readOnlyNotice = document.querySelector("#chat-read-only");
    let acknowledgedId;
    let refreshTimer;
    let refreshInProgress = false;
    let sending = false;

    const scrollToLatest = () => {
        history.scrollTop = history.scrollHeight;
    };
    const isNearLatest = () => history.scrollHeight - history.scrollTop - history.clientHeight < 80;
    const canReplaceHistory = () => isNearLatest()
        && (document.activeElement === history || !history.contains(document.activeElement));

    if (history && !history.hasAttribute("data-archive")) scrollToLatest();

    if (composer) {
        const body = composer.elements.namedItem("body");
        const files = composer.elements.namedItem("files");
        const sendButton = composer.querySelector('[type="submit"]');
        const sendErrors = composer.querySelector(".chat-send-errors");

        body.addEventListener("keydown", (event) => {
            if (event.key !== "Enter" || event.shiftKey || event.ctrlKey || event.altKey
                || event.metaKey || event.isComposing || event.defaultPrevented) return;
            event.preventDefault();
            if (!event.repeat && (body.value.trim() || files.files.length)) composer.requestSubmit();
        });

        composer.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (sending) return;

            const payload = new FormData(composer);
            sending = true;
            sendButton.disabled = true;
            body.readOnly = true;
            files.disabled = true;
            sendErrors.textContent = "";

            try {
                const response = await fetch(composer.action, {
                    method: "POST",
                    headers: { Accept: "application/json" },
                    body: payload,
                });
                if (response.redirected) throw new Error();
                const result = await response.json();
                if (response.status === 400 && result.errors) {
                    sendErrors.textContent = result.errors.join("\n");
                    return;
                }
                if (!response.ok || !replaceFeed(result.feed, true)) throw new Error();

                body.value = "";
                files.value = "";
                if (history.hasAttribute("data-archive")) {
                    history.removeAttribute("data-archive");
                    window.history.replaceState(null, "", composer.action);
                }
            } catch {
                sendErrors.textContent = "Не удалось подтвердить отправку. Проверьте переписку перед повторной отправкой.";
            } finally {
                sending = false;
                sendButton.disabled = false;
                body.readOnly = false;
                files.disabled = false;
                if (composer.contains(document.activeElement) || document.activeElement === document.body) {
                    body.focus({ preventScroll: true });
                }
                refresh(false);
            }
        });
    }

    function replaceFeed(html, fromSend = false) {
        const fragment = new DOMParser().parseFromString(html, "text/html");
        const next = fragment.querySelector(".chat-feed");
        const current = history.querySelector(".chat-feed");
        if (!next) return false;
        const becameReadOnly = next.hasAttribute("data-read-only") && !current.hasAttribute("data-read-only");
        if (becameReadOnly) {
            composer?.remove();
            if (readOnlyNotice) readOnlyNotice.hidden = false;
        }
        if (!fromSend && !becameReadOnly && BigInt(next.dataset.latestId) <= BigInt(current.dataset.latestId)) return false;

        current.replaceWith(next);
        scrollToLatest();
        return true;
    }

    function renderCount(element, count) {
        const value = String(count);
        if (element.textContent !== value) element.textContent = value;
        element.hidden = count === 0;
    }

    async function refreshUnread() {
        const response = await fetch(badge.dataset.unreadUrl, { cache: "no-store" });
        if (!response.ok || response.redirected) return;

        const { total, chats } = await response.json();
        const previous = badge.textContent;
        renderCount(badge, total);
        indicator.hidden = total === 0 && notificationBadge.hidden;
        if (String(total) !== previous) {
            status.textContent = total ? `Непрочитанных сообщений: ${total}` : "Непрочитанных сообщений нет";
        }
        for (const chatBadge of chatBadges) {
            const count = chats[chatBadge.dataset.chatUnread] ?? 0;
            const value = chatBadge.querySelector("[data-chat-count]");
            if (value.textContent !== String(count)) value.textContent = count;
            chatBadge.hidden = count === 0;
        }
    }

    async function refreshHistory(loadFeed) {
        if (!history || history.hasAttribute("data-archive") || sending || !isNearLatest()) return;

        if (loadFeed && canReplaceHistory()) {
            const response = await fetch(history.dataset.feedUrl, { cache: "no-store" });
            if (response.ok && !response.redirected) {
                const html = await response.text();
                if (!sending && !document.hidden && canReplaceHistory()) replaceFeed(html);
            }
        }

        const messageId = history.querySelector(".chat-feed").dataset.latestId;
        if (document.hidden || !isNearLatest() || messageId === "0" || messageId === acknowledgedId) return;

        const response = await fetch(history.dataset.readUrl, {
            method: "POST",
            headers: { "X-CSRFToken": history.dataset.csrfToken },
            body: new URLSearchParams({ message_id: messageId }),
        });
        if (response.status === 204) acknowledgedId = messageId;
    }

    async function refresh(loadFeed = true) {
        if (refreshInProgress) return;
        refreshInProgress = true;
        window.clearTimeout(refreshTimer);
        try {
            if (document.hidden) return;
            try {
                await refreshHistory(loadFeed);
            } finally {
                await refreshUnread();
            }
        } catch {
            // Keep the current history and counts visible during connection loss.
        } finally {
            refreshInProgress = false;
            refreshTimer = window.setTimeout(refresh, 5000);
        }
    }

    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) refresh();
    });
    indicator.closest(".topbar-user").addEventListener("shown.bs.dropdown", () => refresh(false));
    if (history) refresh(false);
    else refreshTimer = window.setTimeout(refresh, 5000);
})();
