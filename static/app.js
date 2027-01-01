'use strict';

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

function make(tag, props = {}, ...children) {
    const element = Object.assign(document.createElement(tag), props);
    element.append(...children);
    return element;
}

// ---------------------------------------------------------------------------
// Requests
// ---------------------------------------------------------------------------

class Refused extends Error {
    constructor(message, field) {
        super(message);
        this.field = field;
    }
}

async function send(url, { method = 'POST', body } = {}) {
    let response;
    try {
        response = await fetch(url, {
            method, body,
            headers: { 'X-Requested-With': 'fetch', 'X-CSRF-Token': $('meta[name="request-token"]').content },
        });
    } catch {
        throw new Refused('The server did not answer. Check your connection and try again.');
    }
    if (response.ok) return response;
    let detail, field;
    try { ({ detail, field } = await response.json()); } catch { /* not from this app */ }
    if (response.status === 401) detail = 'Your session has ended. Reload the page and sign in.';
    if (Array.isArray(detail)) {
        field = detail[0].loc.at(-1);
        detail = 'Check this value.';
    }
    throw new Refused(detail || `The server answered with error ${response.status}.`, field);
}

// ---------------------------------------------------------------------------
// Toasts and refreshing
// ---------------------------------------------------------------------------

function toast(message, bad = false) {
    if (!message) return;
    const item = make('div', { className: bad ? 'toast bad' : 'toast', textContent: message });
    $(bad ? '#alerts' : '#toasts').append(item);
    setTimeout(() => item.remove(), 6000);
}

// Replace the page's content without losing the place or the focus.
async function refresh(focusId) {
    const response = await fetch(location.href, { headers: { 'X-Requested-With': 'fetch' } });
    if (!response.ok) {
        location.reload();
        return;
    }
    const next = new DOMParser().parseFromString(await response.text(), 'text/html');
    const held = focusId || document.activeElement?.id;
    $('#page').replaceWith(document.importNode($('#page', next), true));
    const menu = $('#account-menu'), nextMenu = $('#account-menu', next);
    if (menu && nextMenu) menu.replaceWith(document.importNode(nextMenu, true));
    $('meta[name="request-token"]').content = $('meta[name="request-token"]', next).content;
    prepare();
    if (held && held !== 'page') (document.getElementById(held) || $('#page')).focus({ preventScroll: true });
}

async function finish(result, focusId) {
    if (result.goto) {
        if (result.toast) sessionStorage.setItem('toast', result.toast);
        location.assign(result.goto);
        return;
    }
    await refresh(focusId);
    toast(result.toast);
}

// ---------------------------------------------------------------------------
// Dialogs
// ---------------------------------------------------------------------------

function values(form) {
    return $$('input, select, textarea', form)
        .filter(input => input.name !== 'events_json')
        .map(input => input.type === 'file' ? [...input.files].map(file => file.name + file.size).join()
            : input.type === 'checkbox' ? input.checked : input.value)
        .join('\u0000');
}

const isDirty = dialog => dialog.start !== undefined && values(dialog) !== dialog.start;

function show(content, opener) {
    const dialog = make('dialog');
    dialog.append(content);
    dialog.openerId = opener?.id;
    dialog.setAttribute('aria-labelledby', $('h2', dialog).id);
    document.body.append(dialog);
    document.documentElement.classList.add('dialog-open');
    dialog.showModal();
    const first = $('[autofocus]', dialog) || $$('input, select, textarea', dialog).find(input => input.type !== 'hidden' && !input.hidden);
    first?.focus();
    return dialog;
}

function shut(dialog) {
    dialog.close();
    dialog.remove();
    if (!$('dialog[open]')) document.documentElement.classList.remove('dialog-open');
    document.getElementById(dialog.openerId)?.focus();
}

async function dismiss(dialog) {
    if (dialog.busy) return;
    if (isDirty(dialog) && !await ask('Discard changes?', 'What you entered has not been saved.', 'Discard changes', 'Keep editing')) return;
    dialog.answer?.(false);
    shut(dialog);
}

async function openDialog(url, opener) {
    if (opener) opener.disabled = true;
    try {
        const html = await (await fetchPart(url)).text();
        const content = new DOMParser().parseFromString(html, 'text/html').body.firstElementChild;
        if (opener) opener.disabled = false;
        const dialog = show(document.importNode(content, true), opener);
        const calendar = $('[data-calendar]', dialog);
        if (calendar) setUpCalendar(calendar);
        const crop = $('[data-crop]', dialog);
        if (crop) setUpCrop(crop);
        const confirmation = $('[data-confirm-admin]', dialog);
        if (confirmation) setUpConfirmation(confirmation);
        if ($('[data-provider]', dialog)) setUpProvider(dialog);
        dialog.start = values(dialog);
    } catch (error) {
        toast(error.message, true);
    } finally {
        if (opener) opener.disabled = false;
    }
}

function setUpConfirmation(box) {
    const grants = $$('[data-grants]', box.closest('form'));
    const places = Object.fromEntries($$('[data-password-place]', box.closest('form')).map(place => [place.dataset.passwordPlace, place]));
    const update = () => {
        const given = grants.filter(input => input.type === 'checkbox' ? input.checked && !input.defaultChecked : input.value !== input.defaultValue);
        box.hidden = !given.length && !box.dataset.asked;
        if (!places.on) return;
        // Only turning a provider on: the field sits below the switch, so the switch stays where it was pressed
        const place = given.length && given.every(input => input.type === 'checkbox') ? places.on : places.client;
        if (box.parentElement === place) return;
        place.append(box);
        const hint = $('small', box);
        if (!hint) return;
        hint.dataset.hint = place === places.on ? 'Needed to turn a provider on' : 'Needed to change where people sign in';
        if (!hint.classList.contains('bad')) hint.textContent = hint.dataset.hint;
    };
    grants.forEach(input => input.addEventListener('input', update));
}

function setUpProvider(dialog) {
    const note = $('[data-unlike]', dialog), result = $('.test-result', dialog);
    note.hidden = note.dataset.unlike.toLowerCase() === location.origin;
    // What the last test said was about other values
    $('form', dialog).addEventListener('input', event => {
        if (['issuer', 'client_id', 'client_secret'].includes(event.target.name)) tellTest(result, 'Tries these settings without saving');
    });
    $('.dialog-body', dialog).scrollTop = 0; // step 1 is the start, though its first field is further down
}

function tellTest(result, text, bad = false, good = false) {
    result.textContent = text;
    if (good) {
        const badge = document.createElement('span');
        badge.className = 'badge good';
        badge.textContent = text;
        result.replaceChildren(badge);
    }
    result.classList.toggle('error-text', bad);
    result.classList.toggle('muted', !bad);
}

const fetchPart = url => send(url, { method: 'GET' });

let questions = 0;

const closeButton = () => document.importNode($('#close-button').content, true);

function ask(title, text, action, cancel = 'Cancel', run) {
    return new Promise(resolve => {
        const titleId = `question-${++questions}`;
        const error = make('p', { className: 'form-error', hidden: true });
        error.setAttribute('role', 'alert');
        const yes = make('button', { type: 'button', className: 'danger', textContent: action });
        const no = make('button', { type: 'button', className: 'ghost', textContent: cancel });
        no.dataset.close = '';
        const card = make('article', { className: 'dialog compact' },
            make('header', {}, make('h2', { id: titleId, textContent: title }), closeButton()),
            make('div', { className: 'dialog-body' }, make('p', { textContent: text })),
            make('footer', {}, error, make('div', { className: 'dialog-actions' }, no, yes)));
        const dialog = show(card, document.activeElement);
        dialog.setAttribute('role', 'alertdialog');
        dialog.answer = resolve;
        no.focus();
        yes.addEventListener('click', async () => {
            if (run) {
                error.hidden = true;
                const restore = busy(dialog, yes, 'Working…');
                try {
                    await run();
                } catch (problem) {
                    restore();
                    error.textContent = problem.message;
                    error.hidden = false;
                    return;
                }
                restore();
            }
            resolve(true);
            shut(dialog);
        });
    });
}

function busy(area, button, words) {
    const label = [...button.childNodes];
    const controls = $$('button, input, select, textarea', area).filter(control => !control.disabled);
    controls.forEach(control => { control.disabled = true; });
    button.replaceChildren(words);
    area.busy = true;
    return () => {
        controls.forEach(control => { control.disabled = false; });
        button.replaceChildren(...label);
        area.busy = false;
    };
}

// ---------------------------------------------------------------------------
// Forms
// ---------------------------------------------------------------------------

function clearErrors(form) {
    $$('[aria-invalid]', form).forEach(input => input.removeAttribute('aria-invalid'));
    $$('small.bad', form).forEach(hint => {
        hint.classList.remove('bad');
        hint.textContent = hint.dataset.hint || '';
    });
    $('.form-error', form).hidden = true;
}

function showError(form, message, field) {
    const input = field && form.elements[field];
    // The server wants the password although it did not look needed here: something changed meanwhile
    const confirmation = field === 'current_password' && input && input.closest?.('[data-confirm-admin]');
    if (confirmation) {
        confirmation.dataset.asked = '';
        confirmation.hidden = false;
    }
    const hint = input && document.getElementById(input.getAttribute?.('aria-describedby'));
    if (hint && input.offsetParent) {
        input.setAttribute('aria-invalid', 'true');
        hint.classList.add('bad');
        hint.textContent = message;
        input.focus();
        return;
    }
    const summary = $('.form-error', form);
    summary.textContent = message;
    summary.hidden = false;
}

function firstProblem(form, except) {
    for (const input of form.elements) {
        if (input.name === except || !input.offsetParent || !input.willValidate) continue;
        if (input.validity.valueMissing) return [input, input.tagName === 'SELECT' ? 'Choose one.' : 'Fill this in.'];
        if (!input.validity.valid) return [input, input.validationMessage];
    }
    return null;
}

async function save(form) {
    clearErrors(form);
    const problem = firstProblem(form);
    if (problem) {
        showError(form, problem[1], problem[0].name);
        return;
    }
    const calendar = $('[data-calendar]', form);
    if (calendar) collectEvents(calendar);
    const body = new FormData(form);
    const crop = $('[data-crop]', form);
    if (crop) body.set('picture', await cropped(crop), 'picture.jpg');
    const dialog = form.closest('dialog');
    const area = dialog || form;
    const submit = $('[type="submit"]', form);
    const restore = busy(area, submit, submit.dataset.busy || 'Saving…');
    let result;
    try {
        result = await (await send(form.action, { body })).json();
    } catch (error) {
        restore();
        showError(form, error.message, error.field);
        return;
    }
    area.busy = false;
    if (dialog) {
        dialog.start = undefined;
        shut(dialog);
    }
    await finish(result, dialog?.openerId);
    if (result.link) showLink(result.link, dialog?.openerId);
}

function showLink({ path, title, text }, openerId) {
    const address = new URL(path, location.href).href;
    const close = make('button', { type: 'button', className: 'ghost', textContent: 'Done' });
    close.dataset.close = '';
    const button = make('button', { type: 'button', textContent: 'Copy link' });
    button.dataset.copy = address;
    button.dataset.copied = 'Link copied';
    const card = make('article', { className: 'dialog compact' },
        make('header', {}, make('h2', { id: 'link-title', textContent: title }), closeButton()),
        make('div', { className: 'dialog-body' }, make('p', { textContent: text }), make('code', { id: 'new-link', textContent: address })),
        make('footer', {}, make('div', { className: 'dialog-actions' }, close, button)));
    show(card, document.getElementById(openerId));
    button.focus();
}

// ---------------------------------------------------------------------------
// The calendar dialog
// ---------------------------------------------------------------------------

function setUpCalendar(box) {
    const field = name => $(`[name="${name}"]`, box);
    const results = $('[data-preview-results]', box);
    const status = $('[data-preview-status]', box);

    const showName = () => {
        const year = parseInt(field('year').value, 10);
        const parts = ['kid_name', 'sport', 'season'].map(name => field(name).value.trim());
        if (parts.some(Boolean)) parts.push(year > 0 ? String(year % 100).padStart(2, '0') : '');
        $('[data-name]', box).textContent = parts.filter(Boolean).join(' ') || '—';
    };
    const showSource = () => {
        const kind = field('source_type').value.split('_')[1];
        $$('[data-for]', box).forEach(part => { part.hidden = part.dataset.for !== kind; });
        field('source_url').required = kind === 'url';
    };
    // The events on show came from another schedule, so they must not be saved with this one.
    const forget = () => {
        results.replaceChildren();
        box.dataset.edited = 'false';
    };
    const tell = (message, bad = false) => {
        status.textContent = message;
        status.className = bad ? 'error-text' : 'muted';
    };

    box.addEventListener('input', event => {
        if (['kid_name', 'sport', 'season', 'year'].includes(event.target.name)) showName();
        if (event.target.dataset.field) box.dataset.edited = 'true';
    });
    box.addEventListener('change', event => {
        const name = event.target.name;
        if (name === 'source_type') showSource();
        if (['source_type', 'source_url', 'file'].includes(name)) {
            forget();
            $$('[data-column]', box).forEach(select => { select.value = ''; });
        }
    });
    box.addEventListener('click', async event => {
        const remove = event.target.closest('[data-remove]');
        if (remove) {
            const row = remove.closest('tr');
            const near = row.nextElementSibling || row.previousElementSibling;
            row.remove();
            box.dataset.edited = 'true';
            (near ? $('[data-remove]', near) : $('[data-preview]', box)).focus();
        }
        const button = event.target.closest('[data-preview], [data-ask-ai]');
        if (!button) return;
        const ai = 'askAi' in button.dataset;
        if (!ai && box.dataset.edited === 'true'
            && !await ask('Replace your edits?', 'Preview reads the schedule again and replaces the events you changed.', 'Replace edits', 'Keep edits')) return;
        const body = new FormData(box.closest('form'));
        body.delete('events_json');
        tell('');
        const restore = busy(box, button, ai ? 'Asking…' : 'Reading…');
        try {
            if (ai) {
                const answer = await (await send('/api/ai-suggest', { body })).json();
                if (answer.error) throw new Error(answer.error);
                fillColumns(box, answer.columns, answer.mapping);
                tell('Columns filled in. Check them, then preview.');
            } else {
                const page = new DOMParser().parseFromString(await (await send('/preview', { body })).text(), 'text/html');
                const data = $('[data-preview-data]', page);
                forget();
                results.append(document.importNode(data, true));
                const columns = JSON.parse(data.dataset.columns);
                if (columns.length) fillColumns(box, columns, JSON.parse(data.dataset.mapping));
            }
        } catch (error) {
            tell(error.message, true);
        }
        restore();
        button.focus();
    });
    showName();
    showSource();
}

function fillColumns(box, columns, mapping) {
    $$('[data-column]', box).forEach(select => {
        select.replaceChildren(select.options[0], ...columns.map(column => new Option(column, column)));
        select.value = mapping[select.dataset.column] || '';
    });
    $('[data-mapping]', box).open = true;
}

// Events travel with the form only when someone changed them. Otherwise the server reads the schedule.
function collectEvents(box) {
    const rows = box.dataset.edited === 'true' ? $$('.preview tbody tr', box) : [];
    const events = rows.map(row => Object.fromEntries(
        $$('[data-field]', row).map(input => [input.dataset.field, input.value.trim() || null])));
    $('[name="events_json"]', box).value = box.dataset.edited === 'true' ? JSON.stringify(events) : '';
}

// ---------------------------------------------------------------------------
// Settings, Admin and lists
// ---------------------------------------------------------------------------

async function saveOption(control) {
    const isSwitch = control.type === 'checkbox';
    const body = new FormData();
    body.append('value', isSwitch ? Number(control.checked) : control.value);
    control.disabled = true;
    try {
        const result = await (await send(`/settings/option/${control.dataset.option}`, { body })).json();
        control.disabled = false;
        control.focus();
        await finish(result, control.id);
    } catch (error) {
        control.disabled = false;
        if (isSwitch) control.checked = !control.checked;
        else control.value = $$('option', control).find(option => option.defaultSelected)?.value ?? control.value;
        toast(error.message, true);
    }
}

async function testOllama(button) {
    const dialog = button.closest('dialog');
    const url = dialog ? $('[name="ollama_url"]', dialog).value : button.dataset.testOllama;
    const restore = busy(dialog || button.parentElement, button, 'Testing…');
    let message, good = false;
    try {
        const response = await fetch('/api/test-ollama', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': $('meta[name="request-token"]').content },
            body: JSON.stringify({ url }),
        });
        const answer = await response.json();
        good = answer.ok === true;
        message = good ? `Ollama answered. It has ${answer.models.length} model${answer.models.length === 1 ? '' : 's'}.`
            : answer.error || answer.detail;
        if (good && dialog) $('#ollama-models').replaceChildren(...answer.models.map(model => new Option(model, model)));
    } catch {
        message = 'The server did not answer.';
    }
    restore();
    button.focus();
    if (dialog) {
        const result = $('.test-result', dialog);
        result.textContent = message;
        result.classList.toggle('error-text', !good);
    } else {
        toast(message, !good);
        await refresh(button.id);
    }
}

async function testProvider(button) {
    const form = button.form, result = form && $('.test-result', form);
    const body = form && new FormData(form);
    if (form) {
        body.delete('current_password'); // testing changes nothing
        tellTest(result, 'Testing…');
    }
    const restore = busy(form?.closest('dialog') || button.parentElement, button, form ? 'Test' : 'Testing…');
    let works = false, reason;
    try {
        ({ works, reason } = await (await send(button.dataset.testProvider, { body })).json());
    } catch (error) {
        reason = error.message;
    }
    restore();
    button.focus();
    if (form) tellTest(result, works ? 'It works' : reason, works === false, works === true);
    else toast(works ? `${button.dataset.name} works` : `${button.dataset.name}: ${reason}`, works === false);
}

// ---------------------------------------------------------------------------
// Cropping a picture
// ---------------------------------------------------------------------------

function setUpCrop(box) {
    const input = $('[name="picture"]', box.closest('form'));
    const canvas = $('canvas', box);
    const zoom = $('[data-crop-zoom]', box), x = $('[data-crop-x]', box), y = $('[data-crop-y]', box);
    let image;
    const side = () => Math.min(image.width, image.height) / zoom.value;
    const draw = () => {
        const context = canvas.getContext('2d');
        context.fillStyle = '#fff';
        context.fillRect(0, 0, canvas.width, canvas.height);
        context.drawImage(image, (image.width - side()) * x.value, (image.height - side()) * y.value, side(), side(),
            0, 0, canvas.width, canvas.height);
    };
    input.addEventListener('change', async () => {
        clearErrors(input.form);
        box.hidden = true;
        image = undefined;
        if (!input.files[0]) return;
        try {
            image = await createImageBitmap(input.files[0]);
        } catch {
            input.value = '';
            showError(input.form, 'Choose a PNG, JPEG or WebP picture.', 'picture');
            return;
        }
        zoom.value = 1;
        x.value = y.value = .5;
        box.hidden = false;
        draw();
    });
    [zoom, x, y].forEach(control => control.addEventListener('input', draw));
    canvas.addEventListener('pointerdown', event => canvas.setPointerCapture(event.pointerId));
    canvas.addEventListener('pointermove', event => {
        if (!canvas.hasPointerCapture(event.pointerId)) return;
        const scale = side() / canvas.clientWidth;
        const move = (control, moved, spare) => { if (spare > 0) control.value -= moved * scale / spare; };
        move(x, event.movementX, image.width - side());
        move(y, event.movementY, image.height - side());
        draw();
    });
}

const cropped = box => new Promise(resolve => { $('canvas', box).toBlob(resolve, 'image/jpeg', .9); });

async function putOnClipboard(text) {
    try {
        await navigator.clipboard.writeText(text);
        return true;
    } catch {
        // Browsers only offer the clipboard over HTTPS. Nothing outside an open dialog can be selected
        const box = make('textarea', { value: text });
        const held = document.activeElement;
        (held?.closest('dialog') || document.body).append(box);
        box.select();
        const copied = document.execCommand('copy');
        box.remove();
        held?.focus();
        return copied;
    }
}

async function copy(text, done = 'Feed address copied', failed) {
    const address = new URL(text, location.href).href;
    toast(await putOnClipboard(address) ? done : failed || `Copy this address: ${address}`);
}

async function copyCallback(button) {
    const copied = await putOnClipboard(document.getElementById(button.dataset.copyCallback).textContent);
    const status = button.nextElementSibling, label = $('span', button);
    status.className = copied ? 'sr-only' : 'error-text';
    status.textContent = copied ? 'Callback address copied' : 'Could not copy. Select the address and copy it yourself.';
    clearTimeout(button.timer);
    label.textContent = copied ? 'Copied' : 'Copy';
    if (copied) button.timer = setTimeout(() => { label.textContent = 'Copy'; status.textContent = ''; }, 2000);
}

let logTimer;
const NO_ENTRIES = { all: 'Nothing', warnings: 'No warnings', errors: 'No errors' };

function setUpLogs() {
    clearInterval(logTimer);
    const list = $('#logs');
    if (!list) return;
    const filter = $('#log-filter'), pause = $('#log-pause');
    let shown = '';
    const load = async () => {
        try {
            const { entries } = await (await send(`/admin/logs/entries?show=${filter.value}`, { method: 'GET' })).json();
            const now = `${filter.value}:${entries[0]?.id}`;
            if (now === shown) return;
            shown = now;
            list.replaceChildren(...entries.map(entry => make('li', {},
                make('time', { dateTime: entry.time, textContent: new Date(entry.time).toLocaleString() }), ' ',
                make('span', { className: entry.number >= 40 ? 'badge bad' : 'badge', textContent: entry.level[0].toUpperCase() + entry.level.slice(1) }), ' ',
                make('span', { textContent: entry.message }),
                make('span', { className: 'muted', textContent: entry.user && ` · ${entry.user}` }))));
            if (!entries.length) list.append(make('li', { textContent: `${NO_ENTRIES[filter.value]} since the app started.` }));
        } catch (error) {
            shown = '';
            const retry = make('button', { type: 'button', className: 'ghost', textContent: 'Retry' });
            retry.addEventListener('click', load);
            list.replaceChildren(make('li', {}, make('p', { className: 'error-text', textContent: error.message }), retry));
        }
        list.setAttribute('aria-busy', 'false');
    };
    const start = () => { load(); logTimer = setInterval(load, 2000); };
    filter.addEventListener('change', load);
    pause.addEventListener('click', () => {
        const paused = pause.getAttribute('aria-pressed') !== 'true';
        pause.setAttribute('aria-pressed', paused);
        pause.textContent = paused ? 'Resume' : 'Pause';
        clearInterval(logTimer);
        if (!paused) start();
    });
    start();
}

// The person's dialog stays open, because other changes in it may not be saved yet
async function removeConnection(button, message) {
    const box = button.closest('[data-connections]'), said = $('#disconnected', box.parentElement);
    button.closest('tr').remove();
    if (!$('tbody tr', box)) box.remove();
    said.textContent = message;
    said.hidden = false;
    await refresh();
    said.focus();
}

// ---------------------------------------------------------------------------
// The menu
// ---------------------------------------------------------------------------

function toggleMenu(open) {
    const button = $('#menu-button'), items = $('#menu-items');
    if (!button || items.hidden === !open) return;
    items.hidden = !open;
    button.setAttribute('aria-expanded', open);
}

// ---------------------------------------------------------------------------
// Wiring
// ---------------------------------------------------------------------------

let syncTimer;

function prepare() {
    showAppearance();
    $('.tabs [aria-current]')?.scrollIntoView({ block: 'nearest', inline: 'center' });
    const notice = $('#open-notice');
    if (notice) notice.hidden = localStorage.getItem('open-notice') === 'dismissed';
    $$('[data-feed]').forEach(link => { link.textContent = link.href; });
    clearTimeout(syncTimer);
    if ($('[data-syncing]')) syncTimer = setTimeout(watchSync, 2000);
    setUpLogs();
}

function showAppearance() {
    $$('[data-theme-choice]').forEach(input => { input.checked = input.value === window.theme.choice(); });
    $$('[data-accent-choice]').forEach(button => {
        button.setAttribute('aria-pressed', button.dataset.accentChoice === window.theme.accent());
    });
}

function watchSync() {
    if ($('dialog[open]')) syncTimer = setTimeout(watchSync, 2000);
    else refresh().catch(() => { syncTimer = setTimeout(watchSync, 5000); });
}

document.addEventListener('click', async event => {
    if (!event.target.closest('#account-menu')) toggleMenu(false);
    if (event.target.localName === 'dialog') {
        dismiss(event.target);
        return;
    }
    const button = event.target.closest('button');
    if (!button) return;
    const data = button.dataset;
    if (button.id === 'menu-button') toggleMenu($('#menu-items').hidden);
    else if ('close' in data) dismiss(button.closest('dialog'));
    else if (data.dialog) {
        // One that leads to another makes way for it
        const parent = button.closest('dialog');
        if (parent) await dismiss(parent);
        if (!parent?.isConnected) openDialog(data.dialog, parent ? document.getElementById(parent.openerId) : button);
    }
    else if (data.confirm) {
        let result;
        const parent = button.closest('dialog');
        const run = async () => { result = await (await send(data.url, { method: data.method || 'DELETE' })).json(); };
        if (!await ask(data.confirm, data.confirmText, data.confirmAction, 'Cancel', run)) return;
        if ('stay' in data) {
            await removeConnection(button, result.toast);
            return;
        }
        if (parent) {
            parent.start = undefined;
            shut(parent);
        }
        finish(result, parent ? undefined : button.id);
    } else if (data.post) {
        button.disabled = true;
        try {
            await finish(await (await send(data.post)).json(), button.id);
        } catch (error) {
            button.disabled = false;
            toast(error.message, true);
        }
    } else if (data.copy) {
        await copy(data.copy, data.copied, data.copyFailed);
        // A dialog covers the toast
        if (button.closest('dialog')) button.textContent = 'Copied';
    }
    else if (data.copyCallback) copyCallback(button);
    else if (data.testProvider) testProvider(button);
    else if ('testOllama' in data) testOllama(button);
    else if ('themeToggle' in data) {
        window.theme.set(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
        prepare();
    } else if (data.accentChoice) {
        window.theme.setAccent(data.accentChoice);
        showAppearance();
    } else if (data.dismiss) {
        localStorage.setItem(data.dismiss, 'dismissed');
        document.getElementById(data.dismiss).hidden = true;
        $('#page').focus();
    }
});

document.addEventListener('submit', event => {
    if ('save' in event.target.dataset) {
        event.preventDefault();
        save(event.target);
    }
});

document.addEventListener('change', event => {
    if (event.target.dataset.option) saveOption(event.target);
    if ('themeChoice' in event.target.dataset) window.theme.set(event.target.value);
});

document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const dialog = $$('dialog[open]').at(-1);
    if (dialog) {
        event.preventDefault();
        dismiss(dialog);
    } else if ($('#menu-items')?.hidden === false) {
        toggleMenu(false);
        $('#menu-button').focus();
    }
});

document.addEventListener('cancel', event => {
    if (event.target.localName !== 'dialog') return;
    event.preventDefault();
    dismiss(event.target);
}, true);

addEventListener('beforeunload', event => {
    if ($$('dialog[open]').some(isDirty)) event.preventDefault();
});

document.addEventListener('DOMContentLoaded', () => {
    prepare();
    toast(sessionStorage.getItem('toast'));
    sessionStorage.removeItem('toast');
    const page = $('[data-open-dialog]');
    if (page) {
        history.replaceState(null, '', '/');
        openDialog(page.dataset.openDialog, $('#add-calendar'));
    }
});
