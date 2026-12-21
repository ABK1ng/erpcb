/* =========================================================
   Главная склада: загрузка движений из БД, фильтры.
   Тема / сайдбар / поиск «/» — в app.js (base.html).
   ========================================================= */
(function () {
    'use strict';

    for (const card of document.querySelectorAll('[data-refresh-url]')) {
        const body = card.querySelector('tbody[data-rows]');
        const filters   = Array.from(card.querySelectorAll('[data-filter]'));
        const counter   = card.querySelector('[data-count]');
        const emptyBody = card.querySelector('tbody[data-empty]');
        let activeFilter = 'all';

        const apply = () => {
            let shown = 0;
            const rows = Array.from(body.querySelectorAll('tr'));
            rows.forEach((row) => {
                const visible = activeFilter === 'all' || row.dataset.type === activeFilter;
                row.hidden = !visible;
                if (visible) shown++;
            });
            if (counter) counter.textContent = shown;
            if (emptyBody) emptyBody.hidden = shown > 0;
        };

        async function loadMovements() {
            try {
                const resp = await fetch(card.dataset.refreshUrl);
                if (!resp.ok) throw new Error("Ошибка загрузки движений склада");
                const data = await resp.json();
                const temp = document.createElement("div");
                temp.innerHTML = data.html;
                const newBody = temp.querySelector('tbody[data-rows]');
                if (!newBody) throw new Error('В ответе отсутствуют строки движений');
                body.innerHTML = newBody.innerHTML;
                apply();
            } catch (err) {
                console.error("Не удалось загрузить движения склада:", err);
                window.warehouseNotifications.show('danger', 'Не удалось обновить карточку движений.');
            }
        }

        filters.forEach((btn) => btn.addEventListener("click", () => {
            filters.forEach((b) => b.classList.toggle("is-active", b === btn));
            activeFilter = btn.dataset.filter;
            apply();
        }));

        apply();
        document.addEventListener(card.dataset.refreshEvent, loadMovements);
    }
})();
