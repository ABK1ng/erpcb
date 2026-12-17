/* =========================================================
   Приём металла — двухшаговый мастер в модалке.
   Все справочники (типы, марки, номенклатура, склады,
   локации, заказы) подгружаются из БД через JSON-API:
     /warehouse/api/...
   Отправка приёмки — POST /warehouse/api/receipt/ (JSON + CSRF).
   ========================================================= */
(function () {
    'use strict';

    const modalEl = document.getElementById('receiptModal');
    if (!modalEl) return;
    const notifications = window.warehouseNotifications;

    const form = document.getElementById('receiptForm');
    const API_BASE = (form && form.getAttribute('action'))
        ? form.getAttribute('action').replace(/receipt\/$/, '')
        : '/warehouse/api/';

    const DEFAULT_LENGTH_MM = 6000;

    // --- DOM ---
    const step1 = document.getElementById('step1');
    const step2 = document.getElementById('step2');
    const backBtn = document.getElementById('backBtn');
    const kindTitle = document.getElementById('kindTitle');
    const kindIcon  = document.getElementById('kindIcon');

    const materialType    = document.getElementById('materialType');
    const materialMark    = document.getElementById('materialMark');
    const nomenclature    = document.getElementById('nomenclature');
    const nomenclatureHint = document.getElementById('nomenclatureHint');

    const warehouse        = document.getElementById('warehouse');
    const warehouseHint    = document.getElementById('warehouseHint');
    const warehouseHintText = document.getElementById('warehouseHintText');
    const locationTree     = document.getElementById('locationTree');
    const locationSummary  = document.getElementById('locationSummary');
    const locationSummaryText = document.getElementById('locationSummaryText');

    const arrivalUnit  = document.getElementById('arrivalUnit');
    const weightLabel  = document.getElementById('weightLabel');
    const weightInput  = document.getElementById('weightInput');
    const weightHint   = document.getElementById('weightHint');
    const weightHintText = document.getElementById('weightHintText');
    const pieceLength  = document.getElementById('pieceLength');
    const pieceWidth   = document.getElementById('pieceWidth');
    const pieceHeight  = document.getElementById('pieceHeight');

    const quantityInput = document.getElementById('quantityInput');
    const qtyMinus = document.getElementById('qtyMinus');
    const qtyPlus  = document.getElementById('qtyPlus');

    const receiptSummary = document.getElementById('receiptSummary');

    // --- Данные из БД (заполняются через loadDictionaries) ---
    const DB = {
        loaded: false,
        loading: false,
        types: [],          // [{id, name}]
        marks: [],          // [{id, name, material_type}]
        nomenclatures: [],  // [{id, name, kind, arrival_unit, weight_per_m_kg, geometry}]
        warehouses: [],     // [{id, name, code, has_locations}]
        locationTree: {},   // { warehouseId: [rack...] }
        orders: [],         // [{id, name}]
    };

    function getCsrf() {
        const input = form ? form.querySelector('[name=csrfmiddlewaretoken]') : null;
        if (input) return input.value;
        const m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return m ? m[1] : '';
    }

    async function apiGet(path, params) {
        const qs = params ? '?' + new URLSearchParams(params).toString() : '';
        const resp = await fetch(API_BASE + path + qs, {
            headers: { 'X-Requested-With': 'fetch' },
        });
        if (!resp.ok) throw new Error(`${path}: HTTP ${resp.status}`);
        return resp.json();
    }

    async function loadDictionaries() {
        if (DB.loaded || DB.loading) return;
        DB.loading = true;
        try {
            const [types, marks, noms, warehouses, orders] = await Promise.all([
                apiGet('material-types/'),
                apiGet('marks/'),
                apiGet('nomenclatures/', { kind: currentKind }),
                apiGet('warehouses/'),
                apiGet('orders/', {operation: 'receive_metal'}),
            ]);
            DB.types = types.items;
            DB.marks = marks.items;
            DB.warehouses = warehouses.items;
            DB.orders = orders.items;

            fillSelect(materialType, DB.types, '— выберите —');
            fillSelect(warehouse, DB.warehouses, '— выберите —',
                w => ({ 'data-has-locations': w.has_locations ? 'true' : 'false' }));
            fillSelect(document.getElementById('orderSelect'), DB.orders, '— без заказа —');

            setNoms(noms.items);
            updateNomenclature();

            DB.loaded = true;
        } catch (err) {
            console.error('Не удалось загрузить справочники:', err);
            notifications.show('danger', 'Не удалось загрузить справочники металла.');
        } finally {
            DB.loading = false;
        }
    }

    function fillSelect(sel, items, placeholder, attrsFn) {
        if (!sel) return;
        sel.innerHTML = `<option value="">${placeholder}</option>`;
        items.forEach(it => {
            const opt = document.createElement('option');
            opt.value = it.id;
            opt.textContent = it.name;
            if (attrsFn) Object.entries(attrsFn(it)).forEach(([k, v]) => opt.setAttribute(k, v));
            sel.appendChild(opt);
        });
    }

    function setNoms(items) {
        DB.nomenclatures = items;
    }

    let currentKind = 'Лист';

    // Справочники грузим сразу (модалка может быть открыта с любой страницы)
    loadDictionaries();
    updateCompactButtons(currentKind);

    // --- Шаг 1 ---
    document.querySelectorAll('#step1 .kind-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            selectKind(btn.dataset.kind, btn.dataset.icon);
            step1.classList.remove('active');
            step2.classList.add('active');
        });
    });

    // --- Шаг 2 (переключение вида) ---
    document.querySelectorAll('#step2 .kind-btn-compact').forEach(btn => {
        btn.addEventListener('click', () => {
            selectKind(btn.dataset.kind, btn.dataset.icon);
        });
    });

    backBtn.addEventListener('click', () => {
        step2.classList.remove('active');
        step1.classList.add('active');
    });

    function selectKind(kind, icon) {
        currentKind = kind;
        kindTitle.textContent = kind;
        kindIcon.className = `ti ${icon}`;
        form.dataset.kind = kind;

        document.querySelectorAll('.field-geometry').forEach(f => {
            const kinds = f.dataset.for.split(',');
            f.classList.toggle('show', kinds.includes(kind));
        });

        if (kind !== 'Лист' && pieceLength && !pieceLength.value) {
            pieceLength.value = DEFAULT_LENGTH_MM;
        }
        if (kind === 'Лист') {
            if (pieceWidth  && !pieceWidth.value)  pieceWidth.value  = 1500;
            if (pieceHeight && !pieceHeight.value) pieceHeight.value = 3000;
        }

        updateWeightRequirement();
        refreshNomenclatures();
        updateSummary();
        updateCompactButtons(kind);
    }

    function updateCompactButtons(kind) {
        document.querySelectorAll('#step2 .kind-btn-compact').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.kind === kind);
        });
    }

    // --- Каскадные селекты (данные из БД) ---
    materialType.addEventListener('change', () => {
        const typeId = materialType.value;
        materialMark.innerHTML = '<option value="">— выберите —</option>';
        if (typeId) {
            const marks = DB.marks.filter(m => String(m.material_type) === String(typeId));
            marks.forEach(mark => {
                materialMark.innerHTML += `<option value="${mark.id}">${mark.name}</option>`;
            });
            materialMark.disabled = marks.length === 0;
            if (marks.length === 0) {
                nomenclature.disabled = true;
                nomenclature.innerHTML = '<option value="">— нет марок этого типа —</option>';
            }
        } else {
            materialMark.disabled = true;
            nomenclature.disabled = true;
            nomenclature.innerHTML = '<option value="">— сначала выберите марку —</option>';
        }
        refreshNomenclatures();
    });

    materialMark.addEventListener('change', refreshNomenclatures);

    async function refreshNomenclatures() {
        try {
            const data = await apiGet('nomenclatures/', { kind: currentKind });
            setNoms(data.items);
        } catch (err) {
            console.error('Не удалось загрузить номенклатуру:', err);
            notifications.show('danger', 'Не удалось загрузить номенклатуру металла.');
        }
        updateNomenclature();
    }

    function updateNomenclature() {
        const markId = materialMark.value;
        nomenclature.innerHTML = '<option value="">— выберите —</option>';
        if (!markId) {
            nomenclature.disabled = true;
            nomenclatureHint.textContent = 'Показываются позиции выбранного вида и марки';
            return;
        }
        // Точная фильтрация на сервере: kind + mark
        nomenclature.disabled = true;
        nomenclatureHint.textContent = 'Загрузка…';
        apiGet('nomenclatures/', { kind: currentKind, mark: markId })
            .then(d => applyNomenclatureOptions(d.items, markId))
            .catch(err => {
                console.error('Не удалось загрузить номенклатуру:', err);
                nomenclatureHint.textContent = 'Номенклатура недоступна.';
                notifications.show('danger', 'Не удалось загрузить номенклатуру металла.');
            });
    }

    function applyNomenclatureOptions(items, markId) {
        if (String(materialMark.value) !== String(markId)) return; // устаревший ответ
        nomenclature.innerHTML = '<option value="">— выберите —</option>';
        if (!items || items.length === 0) {
            nomenclature.disabled = true;
            nomenclature.innerHTML = '<option value="">— нет позиций для этого вида и марки —</option>';
            nomenclatureHint.textContent = 'Для выбранного вида и марки номенклатура не найдена';
            return;
        }
        items.forEach(item => {
            const opt = document.createElement('option');
            opt.value = item.id;
            opt.textContent = item.name;
            opt.dataset.unit = item.arrival_unit;
            opt.dataset.wpm = item.weight_per_m_kg || '';
            nomenclature.appendChild(opt);
        });
        nomenclature.disabled = false;
        nomenclatureHint.textContent = `Найдено позиций: ${items.length} (вид «${currentKind}»)`;
        onNomenclatureChange();
    }

    nomenclature.addEventListener('change', onNomenclatureChange);

    function selectedNomOption() {
        return nomenclature.options[nomenclature.selectedIndex];
    }

    function onNomenclatureChange() {
        const opt = selectedNomOption();
        const unit = opt && opt.dataset.unit ? opt.dataset.unit : 'm';
        // Единица прихода определяется номенклатурой из БД
        arrivalUnit.value = unit;
        updateWeightRequirement();
        recalcWeight();
        updateSummary();
    }

    // --- Количество ---
    qtyMinus.addEventListener('click', () => {
        const v = parseInt(quantityInput.value, 10) || 1;
        if (v > 1) quantityInput.value = v - 1;
        updateSummary();
    });
    qtyPlus.addEventListener('click', () => {
        const v = parseInt(quantityInput.value, 10) || 1;
        quantityInput.value = v + 1;
        updateSummary();
    });
    quantityInput.addEventListener('input', () => {
        let v = parseInt(quantityInput.value, 10);
        if (isNaN(v) || v < 1) v = 1;
        quantityInput.value = v;
        updateSummary();
    });

    // --- Склад и дерево локаций (из БД) ---
    async function loadLocationTree(warehouseId) {
        if (DB.locationTree[warehouseId]) return DB.locationTree[warehouseId];
        const data = await apiGet('locations/', { warehouse: warehouseId });
        DB.locationTree[warehouseId] = data.tree;
        return data.tree;
    }

    warehouse.addEventListener('change', async () => {
        const selected = warehouse.options[warehouse.selectedIndex];
        const hasLocations = selected && selected.dataset.hasLocations === 'true';
        resetLocationTree();
        locationTree.classList.remove('show');

        if (!selected || selected.value === '') {
            warehouseHint.style.display = 'none';
            return;
        }
        if (hasLocations) {
            try {
                const tree = await loadLocationTree(selected.value);
                if (warehouse.value !== selected.value) return;
                renderRacks(tree);
                locationTree.classList.toggle('show', tree.length > 0);
                warehouseHintText.textContent = tree.length
                    ? 'По желанию выберите стеллаж → секцию → полку. Можно принять металл без адреса.'
                    : 'На складе нет доступных стеллажей. Можно принять металл без адреса.';
                warehouseHint.style.display = 'flex';
            } catch (err) {
                if (warehouse.value !== selected.value) return;
                console.error('Не удалось загрузить локации:', err);
                warehouseHintText.textContent = 'Можно принять металл без адреса.';
                warehouseHint.style.display = 'flex';
                notifications.show('danger', 'Не удалось загрузить адреса склада.');
            }
        } else {
            warehouseHintText.textContent = 'На этом складе адресное хранение не применяется';
            warehouseHint.style.display = 'flex';
        }
    });

    function resetLocationTree() {
        document.querySelectorAll('.tree-option').forEach(o => o.classList.remove('selected'));
        document.getElementById('rackOptions').innerHTML = '';
        document.getElementById('sectionOptions').innerHTML = '';
        document.getElementById('shelfOptions').innerHTML = '';
        document.getElementById('sectionLevel').style.display = 'none';
        document.getElementById('shelfLevel').style.display = 'none';
        locationSummary.classList.remove('show');
    }

    function renderRacks(tree) {
        const rackOptions = document.getElementById('rackOptions');
        rackOptions.innerHTML = '';
        tree.forEach(rack => {
            const el = document.createElement('div');
            el.className = 'tree-option';
            el.dataset.value = String(rack.id);
            el.textContent = rack.name;
            el._sections = rack.sections;
            rackOptions.appendChild(el);
        });
        bindRacks();
    }

    function bindRacks() {
        document.querySelectorAll('#rackOptions .tree-option').forEach(rack => {
            rack.addEventListener('click', () => {
                document.querySelectorAll('#rackOptions .tree-option')
                    .forEach(r => r.classList.remove('selected'));
                rack.classList.add('selected');

                const sectionOptions = document.getElementById('sectionOptions');
                sectionOptions.innerHTML = '';
                document.getElementById('shelfOptions').innerHTML = '';
                (rack._sections || []).forEach(section => {
                    const el = document.createElement('div');
                    el.className = 'tree-option';
                    el.dataset.value = String(section.id);
                    el.textContent = section.name;
                    el.dataset.rackName = rack.textContent;
                    el._shelves = section.shelves;
                    sectionOptions.appendChild(el);
                });
                document.getElementById('sectionLevel').style.display = 'block';
                document.getElementById('shelfLevel').style.display = 'none';
                locationSummary.classList.remove('show');
                bindSections();
            });
        });
    }

    function bindSections() {
        const sectionOptions = document.getElementById('sectionOptions');
        sectionOptions.querySelectorAll('.tree-option').forEach(section => {
            section.addEventListener('click', () => {
                sectionOptions.querySelectorAll('.tree-option')
                    .forEach(s => s.classList.remove('selected'));
                section.classList.add('selected');

                const shelfOptions = document.getElementById('shelfOptions');
                shelfOptions.innerHTML = '';
                (section._shelves || []).forEach(shelf => {
                    const el = document.createElement('div');
                    el.className = 'tree-option';
                    el.dataset.value = String(shelf.id);
                    el.textContent = shelf.name;
                    el.dataset.rackName = section.dataset.rackName;
                    el.dataset.sectionName = section.textContent;
                    shelfOptions.appendChild(el);
                });
                document.getElementById('shelfLevel').style.display = 'block';
                locationSummary.classList.remove('show');

                shelfOptions.querySelectorAll('.tree-option').forEach(shelf => {
                    shelf.addEventListener('click', () => {
                        const select = !shelf.classList.contains('selected');
                        shelfOptions.querySelectorAll('.tree-option')
                            .forEach(s => s.classList.remove('selected'));
                        shelf.classList.toggle('selected', select);
                        updateLocationSummary();
                    });
                });
            });
        });
    }

    function selectedShelf() {
        return document.querySelector('#shelfOptions .tree-option.selected');
    }

    function updateLocationSummary() {
        const shelf = selectedShelf();
        if (shelf) {
            locationSummaryText.textContent =
                `${shelf.dataset.rackName} → ${shelf.dataset.sectionName} → ${shelf.textContent}`;
            locationSummary.classList.add('show');
        } else {
            locationSummary.classList.remove('show');
        }
    }

    // --- Вес ---
    function updateWeightRequirement() {
        const isKg = arrivalUnit.value === 'kg';
        weightInput.required = isKg;
        weightLabel.innerHTML = isKg
            ? 'Вес 1 шт, кг <span class="text-danger">*</span>'
            : 'Вес 1 шт, кг';
    }
    arrivalUnit.addEventListener('change', () => {
        updateWeightRequirement();
        recalcWeight();
        updateSummary();
    });

    function recalcWeight() {
        if (arrivalUnit.value !== 'kg' || !pieceLength) {
            weightHint.style.display = 'none';
            return;
        }
        const opt = selectedNomOption();
        const wpm = opt && opt.dataset.wpm ? parseFloat(opt.dataset.wpm) : NaN;
        const len = parseFloat(pieceLength.value);
        if (!wpm || !len) { weightHint.style.display = 'none'; return; }
        const weight = (len / 1000 * wpm).toFixed(3);
        weightInput.value = weight;
        weightHintText.textContent = `≈ ${weight} кг/шт (по теор. весу ${wpm} кг/м из БД)`;
        weightHint.style.display = 'flex';
    }

    pieceLength?.addEventListener('input', () => {
        recalcWeight();
        updateSummary();
    });
    weightInput.addEventListener('input', updateSummary);

    // --- Итого ---
    function updateSummary() {
        const qty    = parseInt(quantityInput.value, 10) || 1;
        const len    = parseFloat(pieceLength?.value) || 0;
        const weight = parseFloat(weightInput?.value) || 0;
        const isKg   = arrivalUnit.value === 'kg';
        const isSheet = currentKind === 'Лист';

        document.getElementById('sumQty').textContent = `${qty} шт`;

        if (isSheet) {
            document.getElementById('sumLength').textContent = '—';
            document.getElementById('sumTotalLength').textContent = '—';
        } else {
            document.getElementById('sumLength').textContent = len ? `${len} мм` : '—';
            document.getElementById('sumTotalLength').textContent =
                len ? `${(len * qty).toLocaleString('ru-RU')} мм` : '—';
        }

        const sumWeightBlock = document.getElementById('sumWeightBlock');
        if (isKg && weight > 0) {
            document.getElementById('sumWeight').textContent =
                `${(weight * qty).toFixed(3)} кг`;
            sumWeightBlock.style.display = 'block';
        } else {
            sumWeightBlock.style.display = 'none';
        }

        const hasData = qty > 0 && (!isSheet ? len > 0 : true);
        receiptSummary.classList.toggle('show', hasData);
    }

    function setSubmitting(state) {
        const btn = form.querySelector('button[type=submit]');
        if (btn) {
            btn.disabled = state;
            btn.innerHTML = state
                ? '<span class="spinner-border spinner-border-sm me-1"></span>Сохранение…'
                : '<i class="ti ti-check me-1"></i>Принять';
        }
    }

    // --- Submit: реальная отправка в БД ---
    form.addEventListener('submit', async (e) => {
        e.preventDefault();

        if (!notifications.validate(form)) return;

        const shelf = selectedShelf();

        const payload = {
            nomenclature_id: parseInt(nomenclature.value, 10),
            warehouse_id: parseInt(warehouse.value, 10),
            location_id: shelf ? parseInt(shelf.dataset.value, 10) : null,
            quantity: parseInt(quantityInput.value, 10) || 1,
            length_mm: pieceLength ? (pieceLength.value || null) : null,
            width_mm: pieceWidth ? (pieceWidth.value || null) : null,
            height_mm: pieceHeight ? (pieceHeight.value || null) : null,
            weight_kg: weightInput.value || null,
            order_id: (() => {
                const sel = document.getElementById('orderSelect');
                return sel && sel.value ? parseInt(sel.value, 10) : null;
            })(),
            comment: (form.querySelector('[name=comment]') || {}).value || '',
        };

        setSubmitting(true);
        try {
            const resp = await fetch(form.getAttribute('action'), {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCsrf(),
                },
                body: JSON.stringify(payload),
            });
            const result = await resp.json().catch(() => null);

            if (resp.ok && result?.ok) {
                const p = result.piece;
                const where = p.location ? ` (${p.location})` : '';
                const m = bootstrap.Modal.getInstance(modalEl); if (m) m.hide();
                document.dispatchEvent(new Event('warehouse:metal-movements-changed'));
                notifications.show('success', `Принято на склад «${p.warehouse}»${where}: ` +
                      `${p.nomenclature} — ${result.received} шт`);
            } else {
                notifications.show('danger', result?.error || 'Не удалось принять металл.');
            }
        } catch (err) {
            console.error(err);
            notifications.show('danger', 'Сервер недоступен. Попробуйте ещё раз.');
        } finally {
            setSubmitting(false);
        }
    });

    // --- Сброс при закрытии ---
    modalEl.addEventListener('hidden.bs.modal', () => {
        form.reset();
        step2.classList.remove('active');
        step1.classList.add('active');

        document.querySelectorAll('#step2 .kind-btn-compact').forEach((btn) => {
            btn.classList.remove('active');
        });
        updateCompactButtons('Лист');

        currentKind = 'Лист';
        kindTitle.textContent = 'Лист';
        kindIcon.className = 'ti ti-file';
        form.dataset.kind = 'Лист';

        materialMark.disabled = true;
        materialMark.innerHTML = '<option value="">— сначала выберите тип —</option>';
        nomenclature.disabled = true;
        nomenclature.innerHTML = '<option value="">— сначала выберите марку —</option>';
        nomenclatureHint.textContent = 'Показываются позиции выбранного вида и марки';

        locationTree.classList.remove('show');
        resetLocationTree();
        warehouseHint.style.display = 'none';

        quantityInput.value = 1;
        if (pieceLength) pieceLength.value = DEFAULT_LENGTH_MM;
        if (pieceWidth)  pieceWidth.value  = 1500;
        if (pieceHeight) pieceHeight.value = 3000;

        receiptSummary.classList.remove('show');
        weightHint.style.display = 'none';
    });
})();
