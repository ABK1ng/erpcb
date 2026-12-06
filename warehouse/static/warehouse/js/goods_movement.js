(function () {
    'use strict';

    const modal = document.getElementById('goodsMovementModal');
    const form = document.getElementById('goodsMovementForm');
    const fields = form.elements;
    const kindsStep = modal.querySelector('[data-goods-kinds]');
    const detailsStep = modal.querySelector('[data-goods-details]');
    const catalogStatus = modal.querySelector('[data-goods-catalog-status]');
    const kindList = modal.querySelector('[data-goods-kind-list]');
    const kindSwitch = form.querySelector('[data-goods-kind-switch]');
    const locationRow = form.querySelector('[data-goods-location]');
    const stockList = form.querySelector('[data-goods-stock-list]');
    const stockStatus = form.querySelector('[data-goods-stock-status]');
    const notifications = window.warehouseNotifications;
    const summary = form.querySelector('[data-goods-summary]');
    const submit = form.querySelector('[type="submit"]');
    const back = form.querySelector('[data-goods-back]');
    const modalBody = detailsStep.querySelector('.modal-body');
    const amountFormat = new Intl.NumberFormat('ru-RU', {maximumFractionDigits: 3});

    let isReceipt;
    let kind;
    let catalog;
    let piece;
    let pending;
    let saving = false;

    function setOptions(select, items, placeholder) {
        select.replaceChildren(new Option(placeholder, ''));
        for (const item of items) select.add(new Option(item.name, item.id));
    }

    async function get(url, signal, parameters) {
        const endpoint = new URL(url, document.baseURI);
        endpoint.search = new URLSearchParams(parameters);
        const response = await fetch(endpoint, {signal});
        if (!response.ok) throw new Error('Не удалось загрузить данные склада. Повторите выбор.');
        const data = await response.json();
        signal.throwIfAborted();
        return data;
    }

    async function lookup(action, onError) {
        pending?.abort();
        pending = new AbortController();
        const signal = pending.signal;
        try {
            await action(signal);
        } catch (error) {
            if (!signal.aborted) {
                onError();
                notifications.show('danger', error.message);
            }
        }
    }

    function element(tag, className, text = '') {
        const node = document.createElement(tag);
        node.className = className;
        node.textContent = text;
        return node;
    }

    function amountText(value) {
        const unit = kind.unit === 'm' ? 'мм' : kind.unit_label;
        return amountFormat.format(Number(value)) + ' ' + unit;
    }

    function updateSummary() {
        const warehouse = fields.warehouse.selectedOptions[0];
        const shelf = fields.storage_location.selectedOptions[0];
        const ready = Boolean(fields.nomenclature.value && (isReceipt ? fields.warehouse.value : piece));
        submit.disabled = saving || !ready;
        const value = fields.amount.value ? fields.amount.valueAsNumber : (isReceipt ? null : piece?.available);
        const canPreview = ready && value != null && fields.amount.validity.valid;
        summary.classList.toggle('show', canPreview);
        if (!canPreview) return;
        form.querySelector('[data-goods-summary-amount]').textContent = amountText(value);
        form.querySelector('[data-goods-summary-destination]').textContent = isReceipt
            ? [warehouse.text, locationRow.hidden ? null : (shelf?.value ? shelf.text : 'без полки')].filter(Boolean).join(' / ')
            : amountText(piece.available - value);
    }

    function setPiece(selected) {
        piece = selected;
        fields.amount.value = '';
        fields.amount.disabled = !isReceipt && !piece;
        fields.amount.max = piece?.available ?? '';
        form.querySelector('#goodsAmountHint').textContent = isReceipt
            ? ''
            : 'Пустое поле списывает весь выбранный остаток.';
        updateSummary();
    }

    function setStock(items, message) {
        setPiece(null);
        stockList.replaceChildren();
        stockList.hidden = !items.length;
        stockStatus.textContent = message;
        stockStatus.hidden = !message;
        for (const item of items) {
            const available = Number(item.length_mm ?? item.quantity);
            const card = element('label', 'piece-item');
            const radio = element('input', 'visually-hidden');
            radio.type = 'radio';
            radio.name = 'piece_id';
            radio.value = item.id;
            radio.addEventListener('change', () => setPiece({id: item.id, available}));
            const details = element('span', 'piece-left');
            details.append(
                element('span', 'piece-title', 'Остаток #' + item.id),
                element('span', 'piece-meta', item.warehouse + ' / ' + (item.location || 'без полки')),
            );
            card.append(radio, details, element('span', 'piece-dim', amountText(available)));
            stockList.append(card);
        }
    }

    function showKinds() {
        pending?.abort();
        detailsStep.classList.remove('active');
        kindsStep.classList.add('active');
    }

    function selectKind(selected) {
        kind = selected;
        for (const button of kindSwitch.children) {
            const active = button.dataset.kindId === String(kind.id);
            button.classList.toggle('active', active);
            button.setAttribute('aria-pressed', String(active));
        }
        setOptions(fields.nomenclature, kind.items, '— выберите товар —');
        if (kind.items.length === 1) fields.nomenclature.value = kind.items[0].id;
        form.querySelector('[data-goods-kind-title]').textContent = kind.name;
        form.querySelector('[data-goods-amount-label]').textContent = kind.unit === 'm'
            ? 'Длина, мм' : 'Количество, ' + kind.unit_label;
        fields.amount.step = fields.amount.min = kind.unit === 'kg' ? '0.001' : '1';
        fields.amount.required = isReceipt;
        setPiece(null);
        kindsStep.classList.remove('active');
        detailsStep.classList.add('active');
        changeNomenclature();
    }

    function changeNomenclature() {
        if (isReceipt) {
            updateSummary();
            return;
        }
        const id = fields.nomenclature.value;
        setStock([], id ? 'Загружаем остатки…' : 'Выберите товар.');
        lookup(async signal => {
            if (!id) return;
            const data = await get(form.dataset.stockUrl, signal, {nomenclature: id});
            setStock(data.items, data.items.length ? '' : 'Доступного остатка по этому товару нет.');
        }, () => setStock([], 'Остатки недоступны.'));
    }

    function changeWarehouse() {
        const warehouse = catalog.warehouses.find(item => String(item.id) === fields.warehouse.value);
        const hasLocations = Boolean(warehouse?.has_locations);
        locationRow.hidden = !hasLocations;
        fields.storage_location.disabled = true;
        setOptions(fields.storage_location, [], '— без полки —');
        updateSummary();
        lookup(async signal => {
            if (!hasLocations) return;
            const {tree} = await get(form.dataset.locationsUrl, signal, {warehouse: warehouse.id});
            const shelves = tree.flatMap(rack => rack.sections.flatMap(section =>
                section.shelves.map(shelf => ({id: shelf.id, name: [rack.name, section.name, shelf.name].join(' / ')})),
            ));
            setOptions(fields.storage_location, shelves, shelves.length ? '— без полки —' : '— доступных полок нет —');
            fields.storage_location.disabled = !shelves.length;
        }, () => setOptions(fields.storage_location, [], '— полки недоступны, можно принять без адреса —'));
    }

    function open(trigger) {
        isReceipt = trigger?.dataset.goodsMode === 'receipt';
        const title = isReceipt ? 'Приём товара' : 'Списание товара';
        modal.querySelector('#goodsMovementTitle').textContent = title;
        form.querySelector('[data-goods-action-title]').textContent = title;
        form.querySelector('[data-goods-operator-label]').textContent = isReceipt ? 'Кто принял' : 'Кто списал';
        form.querySelector('[data-goods-summary-title]').textContent = isReceipt ? 'Итого к приёму' : 'Итого к списанию';
        form.querySelector('[data-goods-summary-destination-label]').textContent = isReceipt ? 'Место хранения' : 'Останется';
        submit.textContent = isReceipt ? 'Принять товар' : 'Подтвердить списание';
        form.action = isReceipt ? form.dataset.receiptUrl : form.dataset.writeOffUrl;
        form.querySelector('[data-goods-receipt]').hidden = form.querySelector('[data-goods-receipt]').disabled = !isReceipt;
        form.querySelector('[data-goods-write-off]').hidden = isReceipt;
        form.reset();
        locationRow.hidden = true;
        fields.storage_location.disabled = true;
        setOptions(fields.order, [], '— без заказа —');
        kindList.replaceChildren();
        kindSwitch.replaceChildren();
        catalogStatus.textContent = 'Загружаем виды товаров…';
        lookup(async signal => {
            const [goods, orders] = await Promise.all([
                get(form.dataset.catalogUrl, signal), get(form.dataset.ordersUrl, signal),
            ]);
            catalog = goods;
            setOptions(fields.warehouse, catalog.warehouses, '— выберите склад —');
            setOptions(fields.order, orders.items, '— без заказа —');
            catalogStatus.textContent = catalog.kinds.length ? '' : 'В справочнике пока нет товаров.';
            for (const item of catalog.kinds) {
                const button = element('button', 'kind-btn');
                button.type = 'button';
                const icon = element('span', 'kind-icon');
                icon.append(element('i', item.unit === 'm' ? 'ti ti-ruler-measure' : 'ti ti-package'));
                button.append(icon, element('span', 'kind-label', item.name));
                button.addEventListener('click', () => selectKind(item));
                kindList.append(button);

                const compact = button.cloneNode(true);
                compact.className = 'kind-btn-compact';
                compact.dataset.kindId = String(item.id);
                compact.setAttribute('aria-pressed', 'false');
                compact.addEventListener('click', () => {
                    if (kind.id !== item.id) selectKind(item);
                });
                kindSwitch.append(compact);
            }
        }, () => { catalogStatus.textContent = 'Справочник товаров недоступен.'; });
    }

    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (saving || submit.disabled) return;
        if (!notifications.validate(form)) return;
        const user = fields.user_ref.value.trim();
        if (!user) {
            notifications.show('danger', 'Укажите ФИО сотрудника.');
            fields.user_ref.focus();
            return;
        }
        const payload = {user_ref: user, order: fields.order.value, comment: fields.comment.value};
        if (fields.amount.value) payload[kind.unit === 'm' ? 'length_mm' : 'quantity'] = fields.amount.value;
        if (isReceipt) {
            payload.nomenclature = fields.nomenclature.value;
            payload.warehouse = fields.warehouse.value;
            if (!locationRow.hidden && fields.storage_location.value) payload.storage_location = fields.storage_location.value;
        } else {
            payload.piece_id = piece.id;
        }

        saving = back.disabled = modalBody.inert = true;
        updateSummary();
        let failure;
        try {
            const response = await fetch(form.action, {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': fields.csrfmiddlewaretoken.value},
                body: JSON.stringify(payload),
            });
            const data = await response.json().catch(() => null);
            if (!response.ok || !data?.ok) throw new Error(data?.error || 'Не удалось сохранить движение товара.');
            notifications.show('success', isReceipt ? 'Товар принят на склад.' : 'Списание товара проведено.');
            document.dispatchEvent(new Event('warehouse:goods-movements-changed'));
        } catch (error) {
            failure = error.message;
        } finally {
            saving = back.disabled = modalBody.inert = false;
            updateSummary();
        }
        if (failure) notifications.show('danger', failure);
        else bootstrap.Modal.getInstance(modal).hide();
    });

    fields.nomenclature.addEventListener('change', changeNomenclature);
    fields.warehouse.addEventListener('change', changeWarehouse);
    fields.storage_location.addEventListener('change', updateSummary);
    fields.amount.addEventListener('input', updateSummary);
    back.addEventListener('click', showKinds);
    modal.addEventListener('show.bs.modal', event => open(event.relatedTarget));
    modal.addEventListener('hide.bs.modal', event => {
        if (saving) event.preventDefault();
    });
    modal.addEventListener('hidden.bs.modal', showKinds);
})();
