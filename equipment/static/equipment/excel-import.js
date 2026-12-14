(() => {
    'use strict';

    const root = document.querySelector('#excel-import');
    const find = (selector) => root.querySelector(selector);
    const all = (selector) => [...root.querySelectorAll(selector)];
    const upload = find('[data-upload]');
    const fileInput = upload.elements.workbook;
    const csrf = upload.elements.csrfmiddlewaretoken.value;
    const editor = find('[data-editor]');
    const correction = find('[data-correction]');
    const edit = correction.elements;
    const search = find('#import-search');
    const filter = find('#import-filter');
    const branch = editor.querySelector('[data-branch]');
    const summary = find('[data-summary]');
    const replaceConfirmed = find('[data-replace-confirmed]');
    const gradeMatches = setupImportGradeMatches(find('[data-unknown-grades]'), (data, errorTarget, done) => {
        action('save_grade_match', data, done, {errorTarget});
    });
    const pageSize = 60;
    const sourceLabels = {
        row: 'Строка', number: 'Позиция', name: 'Наименование', drawing: 'Обозначение',
        quantity: 'Количество', unit: 'Единица', material: 'Материал',
        length: 'Длина заготовки, мм', work: 'Характер работ', notes: 'Примечания',
    };
    const formatter = new Intl.NumberFormat('ru-RU');
    const sizeFormatter = new Intl.NumberFormat('ru-RU', { style: 'unit', unit: 'kilobyte', maximumFractionDigits: 1 });
    let state = JSON.parse(document.querySelector('#import-initial-state').textContent);
    let workbook = null;
    let step = 1;
    let page = 0;
    let busy = false;
    let rows = new Map();
    let parents = new Set();
    let collapsed = new Set();
    let issues = {};
    let selected = null;
    let jumpTarget = null;
    let summaryRequest;
    let matchRequest;
    let summaryRevision = null;
    let reviewedComparison = '';

    function element(tag, value = '', className = '') {
        const node = document.createElement(tag);
        node.textContent = value;
        if (className) node.className = className;
        return node;
    }

    function button(label, className = 'btn btn-link btn-sm p-0') {
        const control = element('button', label, className);
        control.type = 'button';
        return control;
    }

    function message(target, text = '') {
        target.textContent = text;
        target.hidden = !text;
    }

    function fileLabel() {
        const name = workbook?.name || state?.filename;
        const size = workbook?.size ?? state?.size;
        message(find('[data-filename]'), name ? name + ' · ' + sizeFormatter.format(size / 1000) : '');
        find('[data-file-action]').textContent = name ? 'Выберите другой файл или перетащите его сюда'
            : 'Выберите файл или перетащите его сюда';
    }

    function preferences(save = false) {
        if (!state) return;
        try {
            const key = 'equipment-import:' + state.url;
            if (save) {
                sessionStorage.setItem(key, JSON.stringify({ step, q: search.value, filter: filter.value }));
                return;
            }
            const stored = JSON.parse(sessionStorage.getItem(key) || '{}');
            step = [1, 2, 3, 4].includes(stored.step) ? stored.step : 2;
            search.value = stored.q || '';
            filter.value = stored.filter || '';
        } catch {
            // Состояние анализа восстанавливается независимо от браузерного хранилища.
        }
    }

    function update(newState) {
        const first = !state;
        state = newState;
        summaryRevision = null;
        reviewedComparison = '';
        if (replaceConfirmed) replaceConfirmed.checked = false;
        rows = new Map(state.rows.map((row) => [row.source.row, row]));
        parents = new Set(state.rows.map((row) => row.parent).filter((parent) => parent !== null));
        issues = { errors: grouped(state.errors), warnings: grouped(state.warnings) };
        if (first) history.replaceState(null, '', state.url);
        fileLabel();
        renderStats();
        renderDiagnosis();
        gradeMatches.render(state.unknownGrades);
        renderTree();
        message(find('[data-unresolved]'), 'Нерешённых позиций: ' + formatter.format(state.stats.unresolved[1]));
    }

    function grouped(items) {
        const result = new Map();
        for (const item of items) {
            if (!result.has(item.row)) result.set(item.row, []);
            result.get(item.row).push(item.message);
        }
        return result;
    }

    function renderStats() {
        const cards = Object.entries(state.stats).map(([key, [label, value]]) => {
            const card = element('div', '', 'card card-body py-2');
            const emphasis = key === 'errors' && value ? ' text-danger' : '';
            card.append(element('dt', label, 'small text-body-secondary'), element('dd', formatter.format(value),
                'h5 mb-0' + emphasis));
            return card;
        });
        find('[data-stats]').replaceChildren(...cards);
    }

    function renderDiagnosis() {
        for (const container of all('[data-diagnostics]')) {
            const cards = [
                diagnosticCard('Критические ошибки', state.errors, 'danger'),
                diagnosticCard('Предупреждения', state.warnings, 'warning'),
            ];
            container.replaceChildren(...cards);
        }
    }

    function diagnosticCard(title, items, level) {
        const column = element('div', '', 'col-lg-6');
        const card = element('details', '', 'card card-body border-' + level);
        card.open = level === 'danger' && items.length > 0;
        card.append(element('summary', title + ' (' + formatter.format(items.length) + ')', 'fw-semibold'));
        if (level === 'warning' && items.length) {
            const groups = new Map();
            for (const item of items) {
                if (!groups.has(item.code)) groups.set(item.code, []);
                groups.get(item.code).push(item);
            }
            const labels = {
                unlinked_material: 'Материалы без складской привязки',
                unlinked_component: 'Покупки без складской привязки',
                ambiguous_material: 'Несколько складских материалов',
                ambiguous_component: 'Несколько складских комплектующих',
                unknown_operation: 'Неизвестные производственные операции',
                cached_formula: 'Сохранённые результаты формул',
                extra_cell: 'Ячейки вне полей импорта',
            };
            for (const [code, group] of groups) {
                const details = element('details', '', 'mt-2');
                details.append(element('summary', (labels[code] || group[0].message)
                    + ' (' + formatter.format(group.length) + ')', 'small fw-semibold'));
                details.addEventListener('toggle', () => appendDiagnosticList(details, group), { once: true });
                card.append(details);
            }
        } else {
            appendDiagnosticList(card, items);
        }
        column.append(card);
        return column;
    }

    function appendDiagnosticList(card, items) {
        const list = element('ul', '', 'small import-diagnostics mt-2 mb-0');
        const more = button('Показать ещё', 'btn btn-outline-secondary btn-sm align-self-start mt-2');
        let shown = 0;
        function appendBatch() {
            for (const item of items.slice(shown, shown + 35)) {
                const line = element('li', '', 'mb-1');
                if (rows.has(item.row)) {
                    const jump = button('Строка ' + item.row + (item.number ? ' · ' + item.number : ''));
                    jump.dataset.jump = item.row;
                    line.append(jump, document.createTextNode(' — '));
                } else if (item.row) {
                    line.append(document.createTextNode('Строка ' + item.row + ' — '));
                }
                line.append(document.createTextNode(item.message));
                list.append(line);
            }
            shown += 35;
            more.hidden = shown >= items.length;
        }
        more.addEventListener('click', appendBatch);
        if (!items.length) list.append(element('li', 'Нет сообщений'));
        card.append(list, more);
        appendBatch();
    }

    function matchingRows() {
        const terms = search.value.toLocaleLowerCase('ru').trim().split(/\s+/).filter(Boolean);
        const hidden = new Set();
        const selectedFilter = filter.value;
        return state.rows.filter((row) => {
            const pk = row.source.row;
            if (!selectedFilter && !terms.length && (hidden.has(row.parent) || collapsed.has(row.parent))) {
                hidden.add(pk);
                return false;
            }
            const check = {
                assembly: row.assembly,
                purchased: row.kind === 'purchased',
                manual: row.kind === 'manual' || issues.errors.has(pk),
                errors: issues.errors.has(pk), warnings: issues.warnings.has(pk), unlinked: row.unlinked,
                recognized_material: Boolean(row.material), auto_link: ['direct', 'alias'].includes(row.matchMethod),
                grade_link: row.matchMethod === 'alias', unlinked_material: row.kind === 'part' && row.unlinked,
                unknown_mark: row.unknownMark, ambiguous_match: row.matchMethod === 'ambiguous',
                purchased_internal: row.purchasedInternal,
            };
            const matches = !selectedFilter || (check[selectedFilter] ?? row.kind === selectedFilter);
            const content = [pk, row.source.number, row.source.name, row.source.drawing,
                row.materialName, row.source.material, row.link?.name].join(' ').toLocaleLowerCase('ru');
            return matches && terms.every((term) => content.includes(term));
        });
    }

    function renderTree() {
        const matches = matchingRows();
        const last = Math.max(0, Math.ceil(matches.length / pageSize) - 1);
        page = Math.min(page, last);
        const rendered = matches.slice(page * pageSize, (page + 1) * pageSize).map(renderRow);
        if (!rendered.length) {
            const empty = element('td', 'Нет позиций по заданным условиям.', 'text-body-secondary');
            empty.colSpan = 7;
            const tr = element('tr');
            tr.append(empty);
            rendered.push(tr);
        }
        find('[data-tree]').replaceChildren(...rendered);
        find('[data-page-label]').textContent = matches.length
            ? formatter.format(page * pageSize + 1) + '–' + formatter.format(Math.min((page + 1) * pageSize, matches.length))
                + ' из ' + formatter.format(matches.length) : '0 позиций';
        find('[data-page="-1"]').disabled = page === 0;
        find('[data-page="1"]').disabled = page === last;
    }

    function renderRow(row) {
        const source = row.source;
        const pk = source.row;
        const tr = element('tr');
        tr.id = 'import-row-' + pk;
        if (pk === jumpTarget) tr.classList.add('table-active');
        const number = element('td');
        const indent = element('div', '', 'd-flex align-items-center gap-1');
        indent.style.paddingInlineStart = Math.min(row.depth, 12) * .55 + 'rem';
        indent.title = row.parent === null ? 'Верхний уровень' : 'Родитель: строка ' + row.parent;
        if (parents.has(pk)) {
            const toggle = button(collapsed.has(pk) ? '▸' : '▾', 'btn btn-outline-secondary btn-sm py-0 px-1');
            toggle.dataset.branchToggle = pk;
            toggle.setAttribute('aria-expanded', String(!collapsed.has(pk)));
            toggle.setAttribute('aria-label', (collapsed.has(pk) ? 'Раскрыть' : 'Свернуть') + ' ветвь ' + source.number);
            toggle.disabled = Boolean(filter.value || search.value.trim());
            indent.append(toggle);
        }
        indent.append(element('strong', source.number || '—'));
        number.append(indent, element('small', 'Строка ' + pk, 'text-body-secondary'));

        const name = element('td', '', 'import-row-name');
        const label = source.name || 'Без наименования';
        if (row.kind !== 'service') {
            const open = button(label, 'btn btn-link btn-sm text-start p-0');
            open.dataset.edit = pk;
            open.setAttribute('aria-label', 'Исправить строку ' + pk + ' — ' + label);
            name.append(open);
        } else {
            name.append(element('span', label));
        }
        if (source.drawing) name.append(element('small', source.drawing, 'd-block text-body-secondary'));
        const material = element('td', row.materialName || '—');
        if (row.confirmedGrade) material.append(element('small', 'Марка по справочнику', 'd-block text-success'));
        if (row.unknownMark) material.append(element('small', 'Неизвестная марка', 'd-block text-warning-emphasis'));
        if (row.kind === 'part' && row.unlinked) {
            material.append(element('small', 'Без складской привязки', 'd-block text-body-secondary'));
        }
        if (row.consumption) material.append(element('small', row.consumption + ' ' + row.consumptionUnit + ' / деталь', 'd-block'));
        const status = element('td');
        if (issues.errors.has(pk)) status.append(element('span', 'Ошибка', 'badge text-bg-danger'));
        if (issues.warnings.has(pk)) status.append(element('span', 'Предупреждение', 'badge text-bg-warning ms-1'));
        if (Object.keys(row.edit).length) status.append(element('small', 'Исправлено вручную', 'd-block'));
        if (row.reasons.length) status.append(element('small', row.reasons.join(' · '), 'd-block'));
        if (!status.childNodes.length) status.textContent = row.kind === 'service' ? '—' : 'Готова';
        tr.append(number, name, element('td', row.label),
            element('td', [row.quantity || source.quantity, row.unit || source.unit].filter(Boolean).join(' ') || '—'),
            material, element('td', row.operations.map(([area, work]) => area + (work ? ' — ' + work : '')).join(', ') || '—'),
            status);
        return tr;
    }

    function refreshControls() {
        gradeMatches.setBusy(busy);
        const values = new FormData(upload);
        const unsaved = state && (workbook || Object.entries(state.details).some(
            ([key, value]) => values.get(key) !== String(value ?? ''),
        ));
        find('[data-unsaved]').hidden = !unsaved;
        if (replaceConfirmed) replaceConfirmed.disabled = busy || unsaved || !reviewedComparison;
        for (const tab of all('[data-go]')) {
            const next = Number(tab.dataset.go);
            tab.disabled = busy || (next !== 1 && !state);
            if (tab.closest('.import-steps')) {
                if (next === step) tab.setAttribute('aria-current', 'step');
                else tab.removeAttribute('aria-current');
            }
            if (tab.closest('[data-upload]')) tab.hidden = !state;
        }
        for (const control of all('[data-action], [data-upload] button[type="submit"], [data-correction] button[type="submit"]')) {
            control.disabled = busy || (control.dataset.action === 'confirm'
                && (unsaved || !state?.canImport || summaryRevision !== state.revision
                    || (state.target && !reviewedComparison) || (replaceConfirmed && !replaceConfirmed.checked)));
        }
        find('[data-action="cancel"]').hidden = !state;
        find('[data-reset-edit]').disabled = busy || !Object.keys(selected?.edit || {}).length;
    }

    function go(next, scroll = true) {
        if (next !== 1 && !state) return;
        step = next;
        for (const section of all('[data-step]')) section.hidden = Number(section.dataset.step) !== step;
        if (step === 4) loadSummary();
        else summaryRequest?.abort();
        preferences(true);
        refreshControls();
        if (scroll && root.getBoundingClientRect().top < 76) root.scrollIntoView({ block: 'start' });
    }

    async function read(response) {
        if (response.redirected) throw new Error('Войдите в ERP снова, чтобы продолжить импорт.');
        if (response.status === 403) throw new Error('Проверьте доступ и обновите страницу перед повторной попыткой.');
        if (response.status === 404) throw new Error('Сессия недоступна или срок её хранения истёк.');
        if (!response.headers.get('Content-Type')?.includes('application/json')) {
            throw new Error('Не удалось получить ответ сервера. Повторите попытку.');
        }
        return response.json();
    }

    async function mutate(url, body, loading, done, {inEditor = false, errorTarget} = {}) {
        if (busy) return;
        busy = true;
        errorTarget ??= find(inEditor ? '[data-editor-error]' : '[data-error]');
        message(errorTarget);
        message(find('[data-changes]'));
        for (const target of all('[data-field-error]')) message(target);
        message(find('[data-loading-text]'), loading);
        find('[data-loading]').hidden = false;
        if (inEditor) find('[data-editor-loading]').hidden = false;
        correction.setAttribute('aria-busy', 'true');
        refreshControls();
        try {
            const response = await fetch(url, { method: 'POST', body, headers: { 'X-CSRFToken': csrf } });
            const data = await read(response);
            if (!response.ok) {
                if (data.state) {
                    update(data.state);
                    message(find('[data-changes]'), [data.message, ...(data.changes || [])].join(' · '));
                    go(4, false);
                    return;
                }
                if (state?.target && response.status === 409) {
                    summaryRevision = null;
                    reviewedComparison = '';
                    if (replaceConfirmed) replaceConfirmed.checked = false;
                }
                const errors = [];
                for (const [field, values] of Object.entries(data.fields || {})) {
                    const target = all('[data-field-error]').find((node) => node.dataset.fieldError === field);
                    if (target && !inEditor) message(target, values.join(' '));
                    errors.push(...values);
                }
                if (data.fields && !inEditor) go(1, false);
                message(errorTarget, [data.message, ...errors].join(' '));
                return;
            }
            if (data.redirect) {
                window.location.assign(data.redirect);
                return;
            }
            update(data);
            done?.();
        } catch (error) {
            message(errorTarget, error instanceof TypeError
                ? 'Связь с сервером прервалась. Введённые данные сохранены на этой странице. Повторите попытку.'
                : error.message);
        } finally {
            busy = false;
            find('[data-loading]').hidden = true;
            find('[data-editor-loading]').hidden = true;
            correction.removeAttribute('aria-busy');
            refreshControls();
        }
    }

    function action(name, data = new FormData(), done, options) {
        data.set('action', name);
        data.set('revision', state.revision);
        if (name === 'confirm' && state.target) {
            data.set('comparison', reviewedComparison);
            if (replaceConfirmed?.checked) data.set('replace_confirmed', 'yes');
        }
        const loading = {
            confirm: state.target?.mode === 'replace' ? 'Заменяем состав черновика…' : 'Создаём черновик…',
            cancel: 'Отменяем импорт…', details: 'Анализируем отчёт…',
            save_grade_match: 'Сохраняем соответствие и проверяем материалы…',
        };
        return mutate(state.url + 'action/', data, loading[name] || 'Повторно проверяем состав…', done, options);
    }

    async function loadSummary() {
        summaryRequest?.abort();
        summaryRequest = new AbortController();
        const signal = summaryRequest.signal;
        const revision = state.revision;
        if (summaryRevision === revision) return;
        find('[data-confirm-details]').replaceChildren(
            element('strong', state.target?.name || state.details.name),
            element('span', state.target
                ? [state.target.label, 'Версия ' + state.target.number, state.target.status].join(' · ')
                : state.category + ' · ' + state.designer, 'text-body-secondary'),
            element('div', ['assemblies', 'subassemblies', 'parts', 'purchased', 'operations', 'excluded']
                .map((key) => state.stats[key].join(' — ')).join(' · '), 'small mt-2'),
        );
        summary.textContent = 'Рассчитываем предварительные ведомости…';
        try {
            const response = await fetch(state.url + 'summary/?revision=' + revision, { signal });
            const data = await read(response);
            if (signal.aborted || revision !== state.revision) return;
            if (!response.ok) throw new Error(data.message);
            summary.innerHTML = data.html;
            setupCompositionComparison(summary);
            summaryRevision = revision;
            reviewedComparison = data.comparison || '';
        } catch (error) {
            if (signal.aborted) return;
            summary.replaceChildren(element('p', error.message, 'text-danger'));
            const retry = button('Загрузить ведомости повторно');
            retry.addEventListener('click', loadSummary);
            summary.append(retry);
        } finally {
            refreshControls();
        }
    }

    function branchInfo(show) {
        const descendants = new Set([selected.source.row]);
        const entries = [];
        for (const row of state.rows) {
            if (descendants.has(row.parent) && !descendants.has(row.source.row)) {
                descendants.add(row.source.row);
                if (entries.length < 20) entries.push(element('li', row.source.number + ' · ' + row.source.name));
            }
        }
        branch.querySelector('summary').textContent = 'Дочерняя ветвь: ' + (descendants.size - 1) + ' позиций'
            + (descendants.size > 21 ? ' (первые 20)' : '');
        branch.querySelector('ul').replaceChildren(...entries);
        branch.hidden = !entries.length;
        branch.open = show && entries.length > 0;
    }

    function openEditor(pk) {
        selected = rows.get(pk);
        if (!selected || selected.kind === 'service') return;
        const changes = selected.edit;
        correction.reset();
        edit.row.value = pk;
        edit.classification.value = changes.requires_rework === true ? 'rework'
            : changes.requires_rework === false ? 'whole' : changes.kind || '';
        for (const field of ['excluded', 'quantity', 'unit']) edit[field].value = changes[field] ?? '';
        edit.area_id.replaceChildren(new Option('По исходным работам', ''),
            ...state.areas.map(([id, name]) => new Option(name, id)));
        if (changes.area_id && !state.areas.some(([id]) => id === changes.area_id)) {
            edit.area_id.add(new Option('Недоступный участок №' + changes.area_id, changes.area_id));
        }
        edit.area_id.value = changes.area_id ?? '';
        const possibleParents = state.rows.filter((row) => row.source.row !== pk && row.kind !== 'service');
        edit.parent_row.replaceChildren(new Option('Определить по номеру Excel', ''), new Option('Верхний уровень', 0),
            ...possibleParents.map((row) => new Option(row.source.number + ' · ' + row.source.name
                + ' (строка ' + row.source.row + ')', row.source.row)));
        edit.parent_row.value = changes.parent_row ?? '';
        edit.match.replaceChildren(new Option('Автоматическое сопоставление', ''),
            new Option('Оставить без складской привязки', 'unlinked'));
        for (const kind of ['metal', 'goods']) {
            const key = changes[kind + '_nomenclature_id'];
            if (key) edit.match.add(new Option(selected.link?.name || 'Выбранная позиция №' + key, kind + ':' + key));
            if (key) edit.match.value = kind + ':' + key;
        }
        if (changes.unlinked) edit.match.value = 'unlinked';
        showRememberGrade();
        find('[data-editor-title]').textContent = 'Строка ' + pk + ' · ' + (selected.source.name || 'Без наименования');
        const reasons = [
            ...(issues.errors.get(pk) || []).map((value) => element('p', value, 'mb-1 text-danger')),
            ...(issues.warnings.get(pk) || []).map((value) => element('p', value, 'mb-1')),
            ...selected.reasons.map((value) => element('p', value, 'mb-1')),
        ];
        if (selected.link) reasons.push(element('p', 'Сопоставлено: ' + selected.link.name, 'mb-1 text-success'));
        if (selected.material) {
            const material = selected.material;
            reasons.push(element('p', 'Распознано: ' + selected.materialName, 'mb-1'));
            const specifications = [
                material.material_type,
                material.mark && 'Исходная марка ' + material.mark,
                material.warehouse_mark && 'Складская марка ' + material.warehouse_mark,
                material.technical_designation,
                material.standards.join(', '),
            ];
            if (specifications.some(Boolean)) reasons.push(element('p', specifications.filter(Boolean).join(' · '), 'mb-1'));
        }
        find('[data-editor-issues]').replaceChildren(...reasons);
        find('[data-original]').replaceChildren(...Object.entries(sourceLabels).flatMap(([key, label]) => [
            element('dt', label, 'col-5 col-sm-4'), element('dd', selected.source[key] || '—', 'col-7 col-sm-8 text-break'),
        ]));
        find('[data-match-search]').value = '';
        message(find('[data-editor-error]'));
        branchInfo(false);
        if (!editor.open) editor.showModal();
        refreshControls();
        loadMatches();
    }

    async function loadMatches(query = '') {
        matchRequest?.abort();
        matchRequest = new AbortController();
        const signal = matchRequest.signal;
        const classification = edit.classification.value;
        const goodsOnly = ['purchased', 'whole', 'rework'].includes(classification)
            || (!classification && selected.kind === 'purchased');
        const params = new URLSearchParams({
            revision: state.revision, row: selected.source.row, q: query, goods: goodsOnly ? '1' : '0',
        });
        const results = find('[data-match-results]');
        const status = find('[data-match-status]');
        results.replaceChildren();
        message(status, 'Ищем складскую номенклатуру…');
        try {
            const response = await fetch(state.url + 'nomenclature/?' + params, { signal });
            const data = await read(response);
            if (signal.aborted) return;
            if (!response.ok) throw new Error(data.message);
            message(status, data.items.length ? (query ? 'Результаты поиска' : 'Предложенные совпадения')
                : 'Совпадений нет. Уточните поиск или оставьте позицию без привязки.');
            for (const [kind, pk, label] of data.items) {
                const option = button(label, 'list-group-item list-group-item-action py-2');
                option.addEventListener('click', () => {
                    const value = kind + ':' + pk;
                    if (![...edit.match.options].some((item) => item.value === value)) {
                        edit.match.add(new Option(label, value));
                    }
                    edit.match.value = value;
                    showRememberGrade();
                    edit.match.focus();
                });
                results.append(option);
            }
        } catch (error) {
            if (!signal.aborted) message(status, error.message);
        }
    }

    function showRememberGrade() {
        const option = find('[data-remember-grade]');
        if (!option) return;
        const visible = Boolean(selected?.source.material) && edit.match.value.startsWith('metal:')
            && !['purchased', 'whole', 'rework', 'assembly'].includes(edit.classification.value);
        option.hidden = !visible;
        edit.remember_grade.disabled = !visible;
        edit.remember_grade.checked = false;
    }

    function jump(pk) {
        jumpTarget = pk;
        const row = rows.get(pk);
        if (!row) return;
        let parent = row.parent;
        while (parent !== null) {
            collapsed.delete(parent);
            parent = rows.get(parent)?.parent ?? null;
        }
        const visibleIndex = matchingRows().indexOf(row);
        if (visibleIndex < 0) {
            filter.value = '';
            search.value = '';
        }
        page = Math.floor(matchingRows().indexOf(row) / pageSize);
        renderTree();
        go(3, false);
        const target = document.getElementById('import-row-' + pk);
        target?.scrollIntoView({ block: 'center' });
        target?.querySelector('[data-edit]')?.focus({ preventScroll: true });
    }

    function filterTree() {
        page = 0;
        renderTree();
        preferences(true);
    }

    fileInput.addEventListener('change', () => { workbook = fileInput.files[0] || null; fileLabel(); });
    upload.addEventListener('input', refreshControls);
    upload.addEventListener('change', refreshControls);
    const drop = find('[data-drop]');
    for (const name of ['dragenter', 'dragover']) drop.addEventListener(name, (event) => {
        event.preventDefault();
        drop.classList.add('is-dragging');
    });
    drop.addEventListener('dragleave', () => drop.classList.remove('is-dragging'));
    drop.addEventListener('drop', (event) => {
        event.preventDefault();
        drop.classList.remove('is-dragging');
        if (!event.dataTransfer.files.length) return;
        workbook = event.dataTransfer.files[0];
        fileInput.value = '';
        fileLabel();
        refreshControls();
    });

    upload.addEventListener('submit', (event) => {
        event.preventDefault();
        if (!state && !workbook) {
            message(find('[data-error]'), 'Выберите отчёт Excel.');
            fileInput.focus();
            return;
        }
        if (state && workbook && !window.confirm('Заменить файл и сбросить исправления к предыдущему отчёту?')) return;
        const data = new FormData(upload);
        if (workbook) data.set('workbook', workbook);
        else data.delete('workbook');
        const done = () => {
            if (workbook) {
                page = 0;
                collapsed.clear();
                renderTree();
            }
            workbook = null;
            fileInput.value = '';
            fileLabel();
            go(2, false);
        };
        if (state) action('details', data, done);
        else mutate(root.dataset.startUrl, data, 'Загружаем и анализируем отчёт…', done);
    });

    correction.addEventListener('submit', (event) => {
        event.preventDefault();
        const data = new FormData(correction);
        const classification = edit.classification.value;
        if (classification === 'whole' || classification === 'rework') {
            data.set('kind', 'purchased');
            data.set('requires_rework', String(classification === 'rework'));
        } else {
            data.set('kind', classification);
        }
        const match = edit.match.value;
        if (match === 'unlinked') data.set('unlinked', 'true');
        else if (match) {
            const [kind, pk] = match.split(':');
            data.set(kind + '_nomenclature_id', pk);
        }
        action('correct', data, () => editor.close(), {inEditor: true});
    });

    find('[data-reset-edit]').addEventListener('click', () => {
        const data = new FormData();
        data.set('row', selected.source.row);
        action('reset', data, () => editor.close(), {inEditor: true});
    });
    find('[data-match-find]').addEventListener('click', () => loadMatches(find('[data-match-search]').value.trim()));
    find('[data-match-search]').addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
            event.preventDefault();
            loadMatches(event.target.value.trim());
        }
    });
    edit.classification.addEventListener('change', () => {
        showRememberGrade();
        loadMatches(find('[data-match-search]').value.trim());
    });
    edit.match.addEventListener('change', showRememberGrade);
    edit.parent_row.addEventListener('change', () => branchInfo(true));
    editor.addEventListener('close', () => matchRequest?.abort());
    search.addEventListener('input', filterTree);
    filter.addEventListener('change', filterTree);
    replaceConfirmed?.addEventListener('change', refreshControls);

    root.addEventListener('click', (event) => {
        const control = event.target.closest('button');
        if (!control || control.disabled) return;
        const data = control.dataset;
        if (data.go) go(Number(data.go));
        if (data.edit) openEditor(Number(data.edit));
        if (data.jump) jump(Number(data.jump));
        if (data.page) { page += Number(data.page); renderTree(); }
        if ('closeEditor' in data) editor.close();
        if ('expand' in data) { collapsed.clear(); filterTree(); }
        if ('collapse' in data) { collapsed = new Set(parents); filterTree(); }
        if (data.branchToggle) {
            const pk = Number(data.branchToggle);
            if (collapsed.has(pk)) collapsed.delete(pk);
            else collapsed.add(pk);
            renderTree();
            find('[data-branch-toggle="' + pk + '"]')?.focus();
        }
        if (data.action && (data.action !== 'cancel' || window.confirm('Отменить импорт и удалить сохранённый файл?'))) {
            action(data.action, undefined, data.action === 'reanalyze' && step === 4 ? () => loadSummary() : undefined);
        }
    });
    if (state) {
        preferences();
        update(state);
    }
    go(step, false);
})();
