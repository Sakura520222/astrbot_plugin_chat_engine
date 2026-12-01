const CE = (() => {
    const $ = (id) => document.getElementById(id);
    const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    })[c]);
    const fmt = new Intl.NumberFormat('zh-CN');
    const number = (value) => value == null ? '—' : fmt.format(value);
    const dateFormat = new Intl.DateTimeFormat('zh-CN', {
        month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', timeZone: 'Asia/Shanghai', hour12: false,
    });
    function time(value) {
        if (!value) return '—';
        const date = new Date(/(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value : `${value}+08:00`);
        return Number.isNaN(date.getTime()) ? '—' : dateFormat.format(date);
    }
    function sdk() {
        const instance = window.AstrBotPluginView || window.AstrBotPluginPage;
        if (!instance) throw new Error('请在 AstrBot 控制台打开此页。');
        return instance;
    }
    async function post(path, data = {}) {
        const result = await sdk().apiPost(path, data);
        if (result?.ok === false) throw new Error(result.message || '操作失败，请刷新后重试。');
        return result;
    }
    const btn = (action, label, { id = '', kind = '', disabled = false } = {}) =>
        `<button type="button" class="btn ${escapeHtml(kind)}" data-action="${escapeHtml(action)}" data-id="${escapeHtml(id)}" ${disabled ? 'disabled' : ''}>${escapeHtml(label)}</button>`;
    const empty = (title, message = '') => `<div class="state"><strong>${escapeHtml(title)}</strong>${message ? `<p>${escapeHtml(message)}</p>` : ''}</div>`;
    const loading = '<p class="state" role="status">正在加载…</p>';
    const failure = (error, action = 'reload') => `<div class="state error-state"><p role="alert">${escapeHtml(error.message || '加载失败')}</p>${btn(action, '重试')}</div>`;
    const matches = (query, ...values) => values.some(value => String(value ?? '').toLowerCase().includes(query.trim().toLowerCase()));
    const facts = (items) => `<dl class="facts">${items.map(([label, value]) => `<div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd></div>`).join('')}</dl>`;
    let noticeTimer;
    function notice(message, error = false) {
        clearTimeout(noticeTimer);
        const text = document.createElement('p');
        text.className = error ? 'notice error' : 'notice';
        if (error) text.setAttribute('role', 'alert');
        text.textContent = message;
        $('notices').replaceChildren(text);
        noticeTimer = setTimeout(() => text.remove(), error ? 8500 : 3800);
    }
    const confirmation = $('confirm');
    const confirmationDetails = $('confirm-details');
    let resolveConfirmation;
    function finishConfirmation(accepted) {
        const resolve = resolveConfirmation;
        resolveConfirmation = undefined;
        confirmation.close();
        confirmationDetails.replaceChildren();
        resolve?.(accepted);
    }
    confirmation.addEventListener('submit', (event) => {
        event.preventDefault();
        finishConfirmation(event.submitter?.value === 'confirm');
    });
    confirmation.addEventListener('cancel', (event) => {
        event.preventDefault();
        finishConfirmation(false);
    });
    function confirmAction(label, message, { title = label, danger = true, details = '' } = {}) {
        if (confirmation.open) return Promise.resolve(false);
        $('confirm-title').textContent = title;
        $('confirm-message').textContent = message;
        confirmation.classList.toggle('change-dialog', Boolean(details));
        confirmationDetails.hidden = !details;
        confirmationDetails.innerHTML = details;
        confirmationDetails.scrollTop = 0;
        const submit = $('confirm-submit');
        submit.textContent = label;
        submit.classList.toggle('danger-solid', danger);
        submit.classList.toggle('primary', !danger);
        return new Promise(resolve => {
            resolveConfirmation = resolve;
            confirmation.showModal();
        });
    }

    // Serialize each record's mutations without blocking other records.
    const pending = new Set();
    async function mutate(button, key, operation) {
        if (pending.has(key)) return;
        pending.add(key);
        const label = button.textContent;
        button.disabled = true;
        button.textContent = '处理中…';
        try {
            await operation();
        } catch (error) {
            notice(error.message, true);
        } finally {
            pending.delete(key);
            button.disabled = false;
            button.textContent = label;
        }
    }
    const editor = $('editor');
    const form = $('editor-form');
    let saveEditor;
    let saving = false;
    $('editor-cancel').addEventListener('click', () => editor.close());
    editor.addEventListener('cancel', (event) => { if (saving) event.preventDefault(); });
    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (saving) return;
        const data = new FormData(form);
        const controls = [...form.elements];
        saving = true;
        controls.forEach(el => { el.disabled = true; });
        $('editor-error').hidden = true;
        try {
            await saveEditor(data);
            editor.close();
        } catch (error) {
            $('editor-error').textContent = error.message;
            $('editor-error').hidden = false;
        } finally {
            saving = false;
            controls.forEach(el => { el.disabled = false; });
            if (editor.open) form.querySelector('button[type=submit]').focus();
        }
    });
    function edit({ title, fields, save }) {
        if (editor.open) return;
        $('editor-title').textContent = title;
        $('editor-fields').innerHTML = fields;
        $('editor-error').hidden = true;
        saveEditor = save;
        editor.showModal();
    }
    return { $, escapeHtml, number, time, get: (path, params) => sdk().apiGet(path, params), post, ready: () => sdk().ready?.(),
        btn, empty, loading, failure, matches, facts, notice, confirmAction, mutate, edit };
})();
