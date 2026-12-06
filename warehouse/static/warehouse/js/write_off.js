(function () {
    'use strict';

    const modal = document.getElementById('writeoffModal');
    const form = document.getElementById('writeoffForm');
    const kinds = modal.querySelector('[data-writeoff-kinds]');
    const details = modal.querySelector('[data-writeoff-details]');
    const notifications = window.warehouseNotifications;
    const piecesStatus = form.querySelector('[data-writeoff-pieces-status]');
    const piecesPanel = form.querySelector('[data-writeoff-pieces-panel]');
    const piecesList = form.querySelector('[data-writeoff-pieces]');
    const warehouseFilter = form.querySelector('[data-writeoff-warehouse]');
    const sortPieces = form.querySelector('[data-writeoff-sort]');
    const kindSwitch = form.querySelector('[data-writeoff-kind-switch]');
    const summary = form.querySelector('[data-writeoff-summary]');
    const cutFields = form.querySelector('[data-writeoff-cut]');
    const modalBody = form.querySelector('.modal-body');
    const back = form.querySelector('[data-writeoff-back]');
    const submit = form.querySelector('[type="submit"]');
    const fields = form.elements;
    const type = fields.material_type;
    const mark = fields.material_mark;
    const nomenclature = fields.nomenclature;
    const cutLength = fields.cut_length_mm;
    const remainingWidth = fields.remaining_width_mm;
    const remainingHeight = fields.remaining_height_mm;
    const sizeInputs = [cutLength, remainingWidth, remainingHeight];
    const dateFormat = new Intl.DateTimeFormat('ru-RU', {dateStyle: 'short'});

    let kind;
    let pieces = [];
    let selectedPiece = null;
    let lookup;
    let saving = false;

    function setOptions(select, items, placeholder) {
        select.replaceChildren(new Option(placeholder, ''));
        for (const item of items) {
            select.add(new Option(item.name, item.id));
        }
        select.disabled = items.length === 0 && select.required;
    }

    async function get(url, parameters, signal) {
        const endpoint = new URL(url, document.baseURI);
        endpoint.search = new URLSearchParams(parameters);
        const response = await fetch(endpoint, {signal});
        if (!response.ok) throw new Error('Не удалось загрузить данные склада. Повторите выбор.');
        const data = await response.json();
        signal.throwIfAborted();
        return data;
    }

    async function load(action) {
        lookup?.abort();
        lookup = new AbortController();
        const signal = lookup.signal;
        try {
            await action(signal);
        } catch (error) {
            if (!signal.aborted) notifications.show('danger', error.message);
        }
    }

    function selectPiece(piece) {
        selectedPiece = piece;
        for (const [field, limit] of [
            [cutLength, piece?.length_mm], [remainingWidth, piece?.width_mm], [remainingHeight, piece?.height_mm],
        ]) {
            field.value = '';
            field.max = limit ?? '';
        }
        cutFields.disabled = !piece;
        submit.disabled = !piece;
        updateSummary();
    }

    function node(tag, className, text = '') {
        const element = document.createElement(tag);
        element.className = className;
        element.textContent = text;
        return element;
    }

    function sizeText(dimensions) {
        return dimensions.length_mm != null
            ? dimensions.length_mm + ' мм'
            : dimensions.width_mm + ' × ' + dimensions.height_mm + ' мм';
    }

    function belowThreshold(dimensions, piece) {
        if (dimensions.length_mm != null) {
            const threshold = piece.min_keep_length_mm;
            return threshold != null && dimensions.length_mm < threshold;
        }
        const threshold = piece.min_keep_side_mm;
        return threshold != null && Math.min(dimensions.width_mm, dimensions.height_mm) < threshold;
    }

    function pieceCard(piece) {
        const scrap = belowThreshold(piece, piece);
        const card = node('label', scrap ? 'piece-item scrap' : 'piece-item');
        const choice = node('input', 'visually-hidden');
        choice.type = 'radio';
        choice.name = 'piece_id';
        choice.value = piece.id;
        choice.checked = piece.id === selectedPiece?.id;
        const title = node('span', 'piece-title', 'Кусок #' + piece.id);
        title.append(node('span', scrap ? 'badge-mini scrap' : 'badge-mini', scrap ? 'Ниже порога' : 'Пригоден'));

        const location = piece.location_path || piece.warehouse_name + ' / без полки';
        const received = piece.created_at ? ' · принят ' + dateFormat.format(new Date(piece.created_at)) : '';
        const meta = node('span', 'piece-meta');
        meta.append(node('i', 'ti ti-map-pin me-1'), location + received);
        const left = node('span', 'piece-left');
        left.append(title, meta);
        card.append(choice, left, node('span', 'piece-dim', sizeText(piece)));
        return card;
    }

    function renderPieces() {
        const warehouse = warehouseFilter.value;
        const visible = pieces.filter(piece => !warehouse || String(piece.warehouse) === warehouse);
        const size = piece => piece.length_mm ?? piece.width_mm * piece.height_mm;
        const sort = sortPieces.value;
        visible.sort((a, b) => {
            if (sort === 'long') return size(b) - size(a) || a.id - b.id;
            if (sort === 'short') {
                return Number(belowThreshold(b, b)) - Number(belowThreshold(a, a)) || size(a) - size(b) || a.id - b.id;
            }
            return a.id - b.id;
        });
        if (selectedPiece && !visible.includes(selectedPiece)) selectPiece(null);

        const sizes = new Map();
        for (const piece of visible) {
            const key = sizeText(piece);
            if (!sizes.has(key)) sizes.set(key, {piece, count: 0});
            sizes.get(key).count++;
        }
        form.querySelector('[data-writeoff-sizes]').replaceChildren(...Array.from(sizes, ([key, {piece, count}]) =>
            node('span', belowThreshold(piece, piece) ? 'size-chip scrap' : 'size-chip', key + ' — ' + count + ' шт'),
        ));
        piecesList.replaceChildren(...visible.map(pieceCard));
        form.querySelector('[data-writeoff-shown]').textContent = 'Показано кусков: ' + visible.length;
    }

    function displayPieces(items, message = '') {
        pieces = items;
        piecesStatus.querySelector('span').textContent = message;
        piecesStatus.hidden = !message;
        piecesPanel.hidden = !items.length;
        const count = form.querySelector('[data-writeoff-count]');
        count.hidden = Boolean(message && !items.length);
        count.textContent = items.length + ' шт в БД';
        const warehouses = new Map(items.map(piece => [piece.warehouse, piece.warehouse_name]));
        setOptions(warehouseFilter, Array.from(warehouses, ([id, name]) => ({id, name})), 'Все склады');
        selectPiece(null);
        renderPieces();
    }

    function cutPreview(piece) {
        if (sizeInputs.some(field => !field.disabled && !field.validity.valid)) return null;
        if (piece.length_mm != null) {
            const length = cutLength.value ? cutLength.valueAsNumber : piece.length_mm;
            return {cuts: [{length_mm: length}], remainders: [{length_mm: piece.length_mm - length}]
                .filter(rest => rest.length_mm > 0)};
        }

        if (Boolean(remainingWidth.value) !== Boolean(remainingHeight.value)) return null;
        if (!remainingWidth.value) return {cuts: [piece], remainders: []};
        const width = remainingWidth.valueAsNumber;
        const height = remainingHeight.valueAsNumber;
        const cuts = [
            {width_mm: piece.width_mm - width, height_mm: piece.height_mm},
            {width_mm: width, height_mm: piece.height_mm - height},
        ].filter(cut => cut.width_mm > 0 && cut.height_mm > 0);
        return cuts.length ? {cuts, remainders: [{width_mm: width, height_mm: height}]} : null;
    }

    function updateSummary() {
        const piece = selectedPiece;
        summary.hidden = !piece;
        if (!piece) return;

        const preview = cutPreview(piece);
        const remaining = [];
        const waste = [];
        for (const rest of preview?.remainders ?? []) {
            (belowThreshold(rest, piece) ? waste : remaining).push(sizeText(rest));
        }
        const movement = preview && [
            preview.cuts.length === 1 ? 'Списание' : 'Списание ×' + preview.cuts.length,
            ...waste.map(size => 'Отходы ' + size),
        ].join(' + ');
        const values = {
            nomenclature: piece.nomenclature_name,
            piece: '#' + piece.id + ' · ' + sizeText(piece),
            cut: preview && preview.cuts.map(sizeText).join(' + '),
            remainder: preview && (remaining.join(' + ') || 'Остатка на складе нет'),
            operator: fields.user_ref.value.trim(),
            movements: movement,
        };
        if (!preview) values.cut = piece.length_mm == null ? 'Проверьте размеры остатка' : 'Проверьте размеры отреза';
        else if (!preview.remainders.length) {
            values.cut = (piece.length_mm == null ? 'Весь лист' : 'Весь кусок') + ' · ' + values.cut;
        }
        for (const [key, value] of Object.entries(values)) {
            summary.querySelector('[data-summary="' + key + '"]').textContent = value || '—';
        }
    }

    function clearCascade() {
        setOptions(mark, [], '— сначала выберите тип —');
        setOptions(nomenclature, [], '— сначала выберите марку —');
        displayPieces([], 'Выберите номенклатуру.');
    }

    function showKinds() {
        lookup?.abort();
        details.classList.remove('active');
        kinds.classList.add('active');
    }

    function selectKind(button) {
        kind = button.dataset.kind;
        const isSheet = kind === 'Лист';
        details.querySelector('[data-writeoff-kind]').textContent = kind;
        details.querySelector('[data-writeoff-icon]').className = 'ti ' + button.dataset.icon;
        form.querySelector('[data-writeoff-length]').hidden = isSheet;
        form.querySelector('[data-writeoff-sheet]').hidden = !isSheet;
        cutLength.disabled = isSheet;
        remainingWidth.disabled = remainingHeight.disabled = !isSheet;
        for (const option of kindSwitch.children) {
            const active = option.dataset.kind === kind;
            option.classList.toggle('active', active);
            option.setAttribute('aria-pressed', String(active));
        }
        kinds.classList.remove('active');
        details.classList.add('active');
        clearCascade();
        setOptions(type, [], '— загрузка —');
        load(async signal => {
            const [types, orders] = await Promise.allSettled([
                get(form.dataset.typesUrl, {}, signal),
                get(form.dataset.ordersUrl, {}, signal),
            ]);
            signal.throwIfAborted();
            if (orders.status === 'fulfilled') {
                const selectedOrder = fields.order_id.value;
                setOptions(fields.order_id, orders.value.items, '— без заказа —');
                if (selectedOrder) fields.order_id.value = selectedOrder;
            }
            if (types.status === 'rejected') throw types.reason;
            setOptions(type, types.value.items, '— выберите тип —');
            if (orders.status === 'rejected') notifications.show('danger', 'Не удалось загрузить заказы.');
        });
    }

    for (const button of kinds.querySelectorAll('[data-kind]')) {
        button.addEventListener('click', () => selectKind(button));
        const compact = button.cloneNode(true);
        compact.className = 'kind-btn-compact';
        compact.addEventListener('click', () => {
            if (kind !== compact.dataset.kind) selectKind(compact);
        });
        kindSwitch.append(compact);
    }

    type.addEventListener('change', () => {
        clearCascade();
        load(async signal => {
            if (!type.value) return;
            const data = await get(form.dataset.marksUrl, {kind, type: type.value}, signal);
            setOptions(mark, data.items, data.items.length ? '— выберите марку —' : '— марки отсутствуют —');
        });
    });

    mark.addEventListener('change', () => {
        setOptions(nomenclature, [], '— сначала выберите марку —');
        displayPieces([], 'Выберите номенклатуру.');
        load(async signal => {
            if (!mark.value) return;
            const data = await get(form.dataset.nomenclaturesUrl, {kind, type: type.value, mark: mark.value}, signal);
            setOptions(nomenclature, data.items, data.items.length ? '— выберите номенклатуру —' : '— позиции отсутствуют —');
        });
    });

    nomenclature.addEventListener('change', () => {
        displayPieces([], nomenclature.value ? 'Загружаем остатки…' : 'Выберите номенклатуру.');
        load(async signal => {
            if (!nomenclature.value) return;
            try {
                const items = await get(form.dataset.piecesUrl, {nomenclature: nomenclature.value}, signal);
                displayPieces(items, items.length ? '' : 'Кусков этой номенклатуры на складе нет.');
            } catch (error) {
                if (!signal.aborted) displayPieces([], 'Список кусков недоступен.');
                throw error;
            }
        });
    });

    warehouseFilter.addEventListener('change', renderPieces);
    sortPieces.addEventListener('change', renderPieces);
    piecesList.addEventListener('change', event => {
        selectPiece(pieces.find(piece => String(piece.id) === event.target.value) ?? null);
    });
    for (const input of [...sizeInputs, fields.user_ref]) input.addEventListener('input', updateSummary);

    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (saving || !selectedPiece) return;
        if (!notifications.validate(form)) return;
        const user = fields.user_ref.value.trim();
        if (!user) {
            notifications.show('danger', 'Укажите ФИО сотрудника.');
            fields.user_ref.focus();
            return;
        }
        if (kind === 'Лист') {
            if (Boolean(remainingWidth.value) !== Boolean(remainingHeight.value)) {
                notifications.show('danger', 'Укажите ширину и высоту остатка или оставьте оба поля пустыми.');
                (remainingWidth.value ? remainingHeight : remainingWidth).focus();
                return;
            }
            if (remainingWidth.valueAsNumber === selectedPiece.width_mm && remainingHeight.valueAsNumber === selectedPiece.height_mm) {
                notifications.show('danger', 'Размеры остатка совпадают с размерами листа. Списывать нечего.');
                return;
            }
        }

        const payload = {
            piece_id: selectedPiece.id,
            user_ref: user,
            order_id: fields.order_id.value ? Number(fields.order_id.value) : null,
            comment: fields.comment.value,
        };
        for (const field of sizeInputs) {
            if (!field.disabled && field.value) payload[field.name] = field.valueAsNumber;
        }

        saving = submit.disabled = back.disabled = true;
        modalBody.inert = true;
        let failure;
        try {
            const response = await fetch(form.action, {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': fields.csrfmiddlewaretoken.value},
                body: JSON.stringify(payload),
            });
            const data = await response.json().catch(() => null);
            if (!response.ok || !data?.ok) {
                const message = data && Object.values(data).flat().join(' ');
                throw new Error(message || 'Не удалось списать металл. Проверьте остаток перед повторной отправкой.');
            }
            notifications.show('success', 'Списание куска #' + data.piece_id + ' проведено.');
            document.dispatchEvent(new Event('warehouse:metal-movements-changed'));
        } catch (error) {
            failure = error.message;
        } finally {
            modalBody.inert = false;
            saving = back.disabled = submit.disabled = false;
        }
        if (failure) notifications.show('danger', failure);
        else bootstrap.Modal.getInstance(modal).hide();
    });

    back.addEventListener('click', showKinds);
    modal.addEventListener('hide.bs.modal', event => {
        if (saving) event.preventDefault();
    });
    modal.addEventListener('hidden.bs.modal', () => {
        form.reset();
        clearCascade();
        showKinds();
    });
})();
