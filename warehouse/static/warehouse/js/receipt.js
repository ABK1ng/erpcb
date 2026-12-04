/* =========================================================
   Приём металла — двухшаговый мастер в модалке.
   Демо-данные: MARKS_BY_TYPE, NOMENCLATURE_DATA, LOCATION_TREE.
   TODO: заменить на данные из Django-контекста, когда появится
   реальная форма (mark choices / nomenclature / warehouse / locations)
   и POST-эндпоинт.
   ========================================================= */
(function () {
    'use strict';

    const modalEl = document.getElementById('receiptModal');
    if (!modalEl) return;

    const DEFAULT_LENGTH_MM = 6000;
    const WEIGHT_PER_M_KG  = 2.5;

    // --- DOM ---
    const step1 = document.getElementById('step1');
    const step2 = document.getElementById('step2');
    const form  = document.getElementById('receiptForm');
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

    // --- Демо-данные ---
    const MARKS_BY_TYPE = {
        '1': ['Ст3', '09Г2С', '20'],
        '2': ['AISI 304', 'AISI 316', 'AISI 430'],
        '3': ['АМг5', 'АМг6', 'Д16'],
        '4': ['М1', 'М2', 'Л63'],
    };

    const NOMENCLATURE_DATA = {
        'Лист': {
            'Ст3': ['2 мм','3 мм','4 мм','5 мм','8 мм','10 мм','12 мм'],
            '09Г2С': ['4 мм','6 мм','8 мм','10 мм','12 мм'],
            '20': ['2 мм','4 мм'],
            'AISI 304': ['1 мм','1.5 мм','2 мм','3 мм'],
            'AISI 316': ['2 мм'],
            'AISI 430': ['1.5 мм'],
            'АМг5': ['2 мм','3 мм'],
            'АМг6': ['4 мм'],
            'Д16':  ['2 мм'],
        },
        'Труба': {
            'Ст3': ['Ø20×2','Ø32×2.5','Ø57×3'],
            '09Г2С': ['Ø45×3','Ø76×4'],
            'AISI 304': ['Ø25×2','Ø40×2'],
        },
        'Профиль': {
            'Ст3': ['20×20×2','40×40×2','40×20×2','60×40×3'],
            '09Г2С': ['60×40×3','80×60×4'],
            'АМг5': ['30×30×2','40×40×2'],
        },
        'Круг': {
            'Ст3': ['12','20','32','35'],
            '09Г2С': ['25','40'],
            'AISI 304': ['16','30'],
        },
        'Квадрат': {
            'Ст3': ['10','20','50'],
            '09Г2С': ['25','40'],
        },
        'Шестигранник': {
            'Ст3': ['17','24','32'],
            'AISI 304': ['17','27'],
        },
        'Уголок': {
            'Ст3': ['25×25×3','32×32×3','40×40×4','50×50×5'],
            '09Г2С': ['40×40×4','50×50×5','63×63×5'],
            'AISI 304': ['25×25×3','40×40×4'],
            'АМг5': ['30×30×3','40×40×4'],
        },
    };

    const LOCATION_TREE = {
        rack1: { sections: { s1: ['п1','п2','п3'], s2: ['п1','п2'] } },
        rack2: { sections: { s1: ['п1','п2','п3','п4'] } },
        rack3: { sections: { s1: ['п1'], s2: ['п1','п2'], s3: ['п1','п2','п3'] } },
    };

    let currentKind = 'Лист';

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
            document.querySelectorAll('#step2 .kind-btn-compact')
                .forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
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
        updateNomenclature();
        updateSummary();
    }

    // --- Каскадные селекты ---
    materialType.addEventListener('change', () => {
        const typeId = materialType.value;
        materialMark.innerHTML = '<option value="">— выберите —</option>';
        if (typeId && MARKS_BY_TYPE[typeId]) {
            MARKS_BY_TYPE[typeId].forEach(mark => {
                materialMark.innerHTML += `<option value="${mark}">${mark}</option>`;
            });
            materialMark.disabled = false;
        } else {
            materialMark.disabled = true;
            nomenclature.disabled = true;
            nomenclature.innerHTML = '<option value="">— сначала выберите марку —</option>';
        }
        updateNomenclature();
    });

    materialMark.addEventListener('change', updateNomenclature);

    function updateNomenclature() {
        const mark = materialMark.value;
        nomenclature.innerHTML = '<option value="">— выберите —</option>';
        if (!mark) {
            nomenclature.disabled = true;
            nomenclatureHint.textContent = 'Показываются позиции выбранного вида и марки';
            return;
        }
        const items = (NOMENCLATURE_DATA[currentKind] || {})[mark] || [];
        if (items.length === 0) {
            nomenclature.disabled = true;
            nomenclature.innerHTML = '<option value="">— нет позиций для этого вида и марки —</option>';
            nomenclatureHint.textContent = `Для вида «${currentKind}» и марки «${mark}» номенклатура не найдена`;
            return;
        }
        items.forEach(item => {
            nomenclature.innerHTML += `<option value="${item}">${item}</option>`;
        });
        nomenclature.disabled = false;
        nomenclatureHint.textContent = `Найдено позиций: ${items.length} (вид «${currentKind}», марка «${mark}»`;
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

    // --- Склад и дерево локаций ---
    warehouse.addEventListener('change', () => {
        const selected = warehouse.options[warehouse.selectedIndex];
        const hasLocations = selected.dataset.hasLocations === 'true';

        if (selected.value === '') {
            locationTree.classList.remove('show');
            warehouseHint.style.display = 'none';
        } else if (hasLocations) {
            locationTree.classList.add('show');
            warehouseHintText.textContent = 'Выберите стеллаж → секцию → полку';
            warehouseHint.style.display = 'flex';
        } else {
            locationTree.classList.remove('show');
            warehouseHintText.textContent = 'На этом складе адресное хранение не применяется';
            warehouseHint.style.display = 'flex';
            resetLocationTree();
        }
    });

    function resetLocationTree() {
        document.querySelectorAll('.tree-option').forEach(o => o.classList.remove('selected'));
        document.getElementById('sectionLevel').style.display = 'none';
        document.getElementById('shelfLevel').style.display = 'none';
        locationSummary.classList.remove('show');
    }

    document.querySelectorAll('#rackOptions .tree-option').forEach(rack => {
        rack.addEventListener('click', () => {
            document.querySelectorAll('#rackOptions .tree-option')
                .forEach(r => r.classList.remove('selected'));
            rack.classList.add('selected');

            const rackId = rack.dataset.value;
            const sections = (LOCATION_TREE[rackId] || {}).sections || {};
            const sectionOptions = document.getElementById('sectionOptions');
            sectionOptions.innerHTML = '';
            Object.keys(sections).forEach(sId => {
                sectionOptions.innerHTML +=
                    `<div class="tree-option" data-value="${sId}" data-rack="${rackId}">Секция ${sId.toUpperCase()}</div>`;
            });
            document.getElementById('sectionLevel').style.display = 'block';
            document.getElementById('shelfLevel').style.display = 'none';
            locationSummary.classList.remove('show');
            bindSections();
        });
    });

    function bindSections() {
        const sectionOptions = document.getElementById('sectionOptions');
        sectionOptions.querySelectorAll('.tree-option').forEach(section => {
            section.addEventListener('click', () => {
                sectionOptions.querySelectorAll('.tree-option')
                    .forEach(s => s.classList.remove('selected'));
                section.classList.add('selected');

                const rackId = section.dataset.rack;
                const sectionId = section.dataset.value;
                const shelves = ((LOCATION_TREE[rackId] || {}).sections || {})[sectionId] || [];
                const shelfOptions = document.getElementById('shelfOptions');
                shelfOptions.innerHTML = '';
                shelves.forEach(sh => {
                    shelfOptions.innerHTML +=
                        `<div class="tree-option" data-value="${sh}" data-rack="${rackId}" data-section="${sectionId}">Полка ${sh.toUpperCase()}</div>`;
                });
                document.getElementById('shelfLevel').style.display = 'block';
                locationSummary.classList.remove('show');

                shelfOptions.querySelectorAll('.tree-option').forEach(shelf => {
                    shelf.addEventListener('click', () => {
                        shelfOptions.querySelectorAll('.tree-option')
                            .forEach(s => s.classList.remove('selected'));
                        shelf.classList.add('selected');
                        updateLocationSummary();
                    });
                });
            });
        });
    }

    function updateLocationSummary() {
        const rack    = document.querySelector('#rackOptions .tree-option.selected');
        const section = document.querySelector('#sectionOptions .tree-option.selected');
        const shelf   = document.querySelector('#shelfOptions .tree-option.selected');
        if (rack && section && shelf) {
            locationSummaryText.textContent =
                `${rack.textContent} → ${section.textContent} → ${shelf.textContent}`;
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
        const len = parseFloat(pieceLength.value);
        if (!len) { weightHint.style.display = 'none'; return; }
        const weight = (len / 1000 * WEIGHT_PER_M_KG).toFixed(3);
        weightInput.value = weight;
        weightHintText.textContent = `≈ ${weight} кг/шт (при ${WEIGHT_PER_M_KG} кг/м)`;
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

    // --- Submit ---
    form.addEventListener('submit', (e) => {
        e.preventDefault();

        const data = Object.fromEntries(new FormData(form));
        data.kind = form.dataset.kind || currentKind;

        const selectedShelf = document.querySelector('#shelfOptions .tree-option.selected');
        if (selectedShelf) {
            data.location = `${selectedShelf.dataset.rack}/${selectedShelf.dataset.section}/${selectedShelf.dataset.value}`;
        }

        // TODO: заменить на fetch POST к реальному эндпоинту (или HTMX)
        console.log('📦 Отправка на бэк:', data);
        alert(`✅ Принято: ${data.kind} ${data.nomenclature} × ${data.quantity} шт`);
        bootstrap.Modal.getInstance(modalEl).hide();
    });

    // --- Сброс при закрытии ---
    modalEl.addEventListener('hidden.bs.modal', () => {
        form.reset();
        step2.classList.remove('active');
        step1.classList.add('active');

        document.querySelectorAll('#step2 .kind-btn-compact').forEach((btn, i) => {
            btn.classList.toggle('active', i === 0);
        });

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