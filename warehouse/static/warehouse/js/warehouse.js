/* =========================================================
   Главная склада: демо-данные, рендер строк, фильтры.
   Тема / сайдбар / поиск «/» — в app.js (base.html).
   ========================================================= */
(function () {
    'use strict';

    const METAL_MOVEMENTS = [
        { date: '29.11.2026', time: '10:42', op: 'in',  nomenclature: 'Лист г/к',         article: 'ЛГК-2.0',        grade: 'Ст3',      profile: '2×1250×2500',  qty: 1250, unit: 'кг', warehouse: 'Склад №1 / A-12', order: 'ЗК-001245', user: 'Иванов Иван' },
        { date: '29.11.2026', time: '09:15', op: 'out', nomenclature: 'Лист 10.00 мм',    article: '',               grade: 'AISI 304', profile: '10×1500×3000', qty: 86,   unit: 'кг', warehouse: 'Склад №1 / A-05', order: 'ЗК-001246', user: 'Петров Пётр' },
        { date: '29.11.2026', time: '08:50', op: 'in',  nomenclature: 'Труба профильная',  article: 'ТП-40',          grade: 'Ст20',     profile: '40×40×2',      qty: 420,  unit: 'м',  warehouse: 'Склад №1 / B-03', order: 'ЗК-001247', user: 'Сидоров Сергей' },
        { date: '28.11.2026', time: '17:22', op: 'out', nomenclature: 'Уголок 50×50×5',    article: '',               grade: 'Ст3сп',    profile: '50×50×5',      qty: 35,   unit: 'кг', warehouse: 'Склад №1 / C-01', order: 'ЗК-001248', user: 'Петров Пётр' },
        { date: '28.11.2026', time: '15:10', op: 'in',  nomenclature: 'Лист н/ж',          article: 'ЛН-1.0',         grade: 'AISI 304', profile: '1.0×1250×2500',qty: 640,  unit: 'кг', warehouse: 'Склад №1 / A-08', order: 'ЗК-001249', user: 'Иванов Иван' },
        { date: '28.11.2026', time: '13:45', op: 'out', nomenclature: 'Швеллер 12',        article: '',               grade: 'Ст3',      profile: '120×52×4.8',   qty: 120,  unit: 'кг', warehouse: 'Склад №1 / D-02', order: 'ЗК-001250', user: 'Кузнецов Антон' },
    ];

    const GOODS_MOVEMENTS = [
        { date: '29.11.2026', time: '10:15', op: 'in',  nomenclature: 'Круг отрезной 125×1.0', sku: 'SKU-00125', qty: 12,  unit: 'шт', warehouse: 'Склад №2 / B-04', order: 'ЗК-001245', user: 'Иванов Иван' },
        { date: '29.11.2026', time: '09:30', op: 'out', nomenclature: 'Диск зачистной 125',    sku: 'SKU-00142', qty: 30,  unit: 'шт', warehouse: 'Склад №2 / B-05', order: 'ЗК-001246', user: 'Петров Пётр' },
        { date: '29.11.2026', time: '08:40', op: 'in',  nomenclature: 'Сверло по металлу 6 мм', sku: 'SKU-00087', qty: 50,  unit: 'шт', warehouse: 'Склад №2 / C-02', order: 'ЗК-001247', user: 'Сидоров Сергей' },
        { date: '28.11.2026', time: '16:05', op: 'out', nomenclature: 'Электроды МР-3 Ø3',    sku: 'SKU-00201', qty: 8,   unit: 'кг', warehouse: 'Склад №2 / C-08', order: 'ЗК-001248', user: 'Кузнецов Антон' },
        { date: '28.11.2026', time: '14:20', op: 'in',  nomenclature: 'Перчатки нитриловые',   sku: 'SKU-00312', qty: 200, unit: 'пар',warehouse: 'Склад №2 / A-01', order: 'ЗК-001249', user: 'Иванов Иван' },
    ];

    function opBadge(op) {
        return op === 'in'
            ? '<span class="wh-badge wh-badge--in"><i class="ti ti-arrow-down-left"></i><span>Принятие</span></span>'
            : '<span class="wh-badge wh-badge--out"><i class="ti ti-arrow-up-right"></i><span>Списание</span></span>';
    }

    function qtyCell(op, qty, unit) {
        const cls  = op === 'in' ? 'in' : 'out';
        const sign = op === 'in' ? '+' : '−';
        return `<span class="wh-qty wh-qty--${cls}">${sign}${qty}</span><span class="wh-unit">${unit}</span>`;
    }

    function avatar(name) {
        const first = (name || '').trim().split(/\s+/)[0] || '?';
        return first[0].toUpperCase();
    }

    function metalRow(m) {
        return `
            <tr data-type="${m.op}">
                <td class="col-date"><span class="wh-cell-main">${m.date}</span><span class="wh-cell-sub">${m.time}</span></td>
                <td class="col-op">${opBadge(m.op)}</td>
                <td class="col-nom">
                    <span class="wh-cell-main">${m.nomenclature}</span>
                    ${m.article ? `<span class="wh-cell-sub">${m.article}</span>` : ''}
                </td>
                <td class="col-mark">
                    <span class="wh-cell-main">${m.grade || '—'}</span>
                    ${m.profile ? `<span class="wh-cell-sub">${m.profile}</span>` : ''}
                </td>
                <td class="col-qty num">${qtyCell(m.op, m.qty, m.unit)}</td>
                <td class="col-warehouse">${m.warehouse || '—'}</td>
                <td class="col-order"><span class="wh-doc">${m.order || '—'}</span></td>
                <td class="col-user">
                    <span class="wh-user">
                        <span class="wh-user-avatar">${avatar(m.user)}</span>
                        ${m.user || '—'}
                    </span>
                </td>
            </tr>`;
    }

    function goodsRow(g) {
        return `
            <tr data-type="${g.op}">
                <td class="col-date"><span class="wh-cell-main">${g.date}</span><span class="wh-cell-sub">${g.time}</span></td>
                <td class="col-op">${opBadge(g.op)}</td>
                <td class="col-nom">
                    <span class="wh-cell-main">${g.nomenclature}</span>
                    ${g.sku ? `<span class="wh-cell-sub">Арт. ${g.sku}</span>` : ''}
                </td>
                <td class="col-qty num">${qtyCell(g.op, g.qty, g.unit)}</td>
                <td class="col-warehouse">${g.warehouse || '—'}</td>
                <td class="col-order"><span class="wh-doc">${g.order || '—'}</span></td>
                <td class="col-user">
                    <span class="wh-user">
                        <span class="wh-user-avatar">${avatar(g.user)}</span>
                        ${g.user || '—'}
                    </span>
                </td>
            </tr>`;
    }

    const metalBody = document.getElementById('metalBody');
    if (metalBody) metalBody.innerHTML = METAL_MOVEMENTS.map(metalRow).join('');

    const goodsBody = document.getElementById('goodsBody');
    if (goodsBody) goodsBody.innerHTML = GOODS_MOVEMENTS.map(goodsRow).join('');

    /* Фильтры по карточкам */
    document.querySelectorAll('[data-wh-table]').forEach((card) => {
        const rowsBody  = card.querySelector('tbody[data-rows]');
        const rows      = Array.from(rowsBody.querySelectorAll('tr'));
        const filters   = Array.from(card.querySelectorAll('[data-filter]'));
        const counter   = card.querySelector('[data-count]');
        const emptyBody = card.querySelector('tbody[data-empty]');
        let activeFilter = 'all';

        const apply = () => {
            let shown = 0;
            rows.forEach((row) => {
                const visible = activeFilter === 'all' || row.dataset.type === activeFilter;
                row.hidden = !visible;
                if (visible) shown++;
            });
            if (counter) counter.textContent = shown;
            if (emptyBody) emptyBody.hidden = shown > 0;
        };

        filters.forEach((btn) => btn.addEventListener('click', () => {
            filters.forEach((b) => b.classList.toggle('is-active', b === btn));
            activeFilter = btn.dataset.filter;
            apply();
        }));

        apply();
    });
})();