function createManagement() {
    const { $, escapeHtml: e, number, time, get, post, btn, empty, loading, failure, matches, facts, notice, confirmAction, mutate, edit } = CE;
    const views = {
        personas: '人格',
        tools: '工具',
        quota: '图片配额',
        config: '设置',
    };
    const panels = new Map();
    let current = null;

    function open(view, group) {
        if (!Object.hasOwn(views, view)) return;
        if (current) current.root.hidden = true;
        if (!panels.has(view)) {
            const root = document.createElement('div');
            $('management-content').append(root);
            panels.set(view, view === 'config' ? configPanel(root) : recordPanel(root, view));
        }
        current = panels.get(view);
        current.root.hidden = false;
        $('management-title').textContent = views[view];
        if (group) current.openGroup?.(group);
    }

    function recordPanel(root, view) {
        const routes = { personas: '/api/personas', tools: '/api/tools', quota: '/api/image-quota' };
        const searchLabel = { personas: '搜索人格', tools: '搜索工具', quota: '搜索用量' };
        const placeholder = { personas: '按名称或提示词搜索', tools: '按名称或说明搜索', quota: '按用户或会话 ID 搜索' };
        const path = routes[view];
        root.className = 'ledger';
        root.innerHTML = `<div class="ledger-tools"><label class="field"><span>${searchLabel[view]}</span><input type="search" placeholder="${placeholder[view]}"></label>
            ${view === 'tools' ? '<label class="field"><span>工具状态</span><select><option value="">所有状态</option><option value="on">已启用</option><option value="off">已停用</option><option value="unavailable">不可用</option></select></label>' : ''}
            <div class="actions">${btn('refresh', '刷新')}${view === 'personas' ? btn('persona-add', '新建人格', { kind: 'primary' }) : ''}${view === 'tools' ? btn('tool-scan', '重新扫描', { kind: 'primary' }) : ''}</div></div>
            <div class="ledger-meta"></div><div class="ledger-records"></div>`;
        const search = root.querySelector('input');
        const filter = root.querySelector('select');
        const content = root.querySelector('.ledger-records');
        const meta = root.querySelector('.ledger-meta');
        let data, request = 0;
        const toolsStatus = tool => tool.available === false ? 'unavailable' : tool.enabled ? 'on' : 'off';

        async function load() {
            const token = ++request;
            if (!data) content.innerHTML = loading;
            try {
                const next = await get(path);
                if (token !== request) return;
                data = next;
                render();
            } catch (error) {
                if (token !== request) return;
                if (!data) content.innerHTML = failure(error, 'refresh');
                else notice(`刷新失败：${error.message}`, true);
            }
        }

        function render() {
            if (!data) return;
            const query = search.value;
            if (view === 'personas') {
                const items = (data.personas || []).filter(row => matches(query, row.name, row.system_prompt));
                meta.textContent = `${number(items.length)} 个人格`;
                content.innerHTML = items.map(row => `<article class="record-row"><div>
                    <h2>${e(row.name)} ${row.is_default ? '<span class="tag positive">默认</span>' : ''}</h2>
                    <details class="record-details"><summary>系统提示词</summary><pre>${e(row.system_prompt)}</pre></details></div>
                    <div class="actions">${btn('persona-edit', '编辑', { id: row.id })}${row.is_default ? '' : btn('persona-default', '设为默认', { id: row.id })}${btn('persona-delete', '删除', { id: row.id, kind: 'danger' })}</div></article>`).join('') || empty(query ? '未找到人格' : '暂无人格');
            } else if (view === 'tools') {
                const all = data.tools || [];
                const items = all.filter(row => matches(query, row.name, row.description) && (!filter.value || filter.value === toolsStatus(row)));
                meta.textContent = `${number(items.length)} / ${number(all.length)} 个工具`;
                content.innerHTML = [['builtin', '内置工具'], ['plugin', '插件工具'], ['mcp', 'MCP 工具']].map(([source, label]) => {
                    const group = items.filter(item => (['builtin', 'mcp'].includes(item.source) ? item.source : 'plugin') === source);
                    if (!group.length) return '';
                    return `<section class="ledger-group"><h2>${label} <span class="muted">${number(group.length)}</span></h2>${group.map(row => {
                        const status = toolsStatus(row);
                        return `<article class="record-row"><div><h3><code>${e(row.name)}</code> <span class="tag ${status === 'on' ? 'positive' : ''}">${{ on: '已启用', off: '已停用', unavailable: '不可用' }[status]}</span></h3>
                            ${row.description ? `<details class="record-details"><summary>工具说明</summary><p>${e(row.description)}</p></details>` : ''}</div>
                            ${btn('tool-toggle', status === 'on' ? '停用' : '启用', { id: row.name, disabled: status === 'unavailable' })}</article>`;
                    }).join('')}</section>`;
                }).join('') || empty(all.length ? '未找到工具' : '暂无工具', all.length ? '换个关键词，或查看所有状态。' : '点击「重新扫描」查找已注册的工具。');
            } else {
                const items = (data.items || []).filter(row => matches(query, row.identifier, row.quota_key));
                meta.innerHTML = facts([['日期（北京时间）', data.date], ['计量方式', data.dimension === 'session' ? '按会话' : '按用户'],
                    ['每日上限', `${number(data.daily_quota)} 次`], ['调用权限', data.admin_only ? '仅管理员' : '允许普通用户']]) + '<p>画图和改图共用额度。管理员不受配额限制。</p>';
                content.innerHTML = items.map(row => {
                    const used = Number(row.used_count) || 0;
                    const limit = Number(data.daily_quota) || 0;
                    return `<article class="record-row quota-row"><div><h2><code>${e(row.identifier)}</code> <span class="tag">${row.dimension === 'session' ? '会话' : row.dimension === 'user' ? '用户' : '未知维度'}</span></h2>
                        <p class="muted">更新于 ${e(time(row.updated_at))}</p></div><div class="quota-meter"><strong>${number(used)} / ${number(limit)} 次</strong>
                        ${limit > 0 ? `<progress max="${limit}" value="${used}" aria-label="今日配额用量"></progress>` : ''}</div>
                        ${btn('quota-reset', '重置配额', { id: row.quota_key, kind: 'danger' })}</article>`;
                }).join('') || empty(query ? '未找到用量记录' : '今天还没有用量记录');
            }
        }

        function personaEditor(row) {
            edit({ title: row ? '编辑人格' : '新建人格', fields: `<label class="field"><span>名称</span><input name="name" required autofocus value="${e(row?.name)}"></label>
                <label class="field"><span>系统提示词</span><textarea name="prompt" required rows="10">${e(row?.system_prompt)}</textarea></label>
                <label class="check"><input type="checkbox" name="default" ${row?.is_default ? 'checked' : ''}> 设为默认人格</label>`,
            save: async form => {
                const name = form.get('name').trim();
                const prompt = form.get('prompt');
                if (!name || !prompt.trim()) throw new Error('请填写名称和 系统提示词。');
                await post(row ? `${path}/${row.id}/update` : path, { name, system_prompt: prompt, is_default: form.has('default') });
                notice(row ? '已更新人格' : '已新建人格');
                await load();
            } });
        }

        search.addEventListener('input', render);
        filter?.addEventListener('change', render);
        root.addEventListener('click', async event => {
            const button = event.target.closest('button[data-action]');
            if (!button) return;
            const { action, id } = button.dataset;
            if (action === 'refresh') return mutate(button, `load:${view}`, load);
            if (action === 'persona-add') return personaEditor();
            if (action === 'tool-scan') return mutate(button, 'tools:scan', async () => {
                const result = await post(`${path}/refresh`);
                notice(`已扫描到 ${number(result.count)} 个工具`);
                await load();
            });
            const row = (data?.personas || data?.tools || data?.items || []).find(item => String(item.id ?? item.name ?? item.quota_key) === id);
            if (!row) return;
            if (action === 'persona-edit') return personaEditor(row);
            if (action === 'persona-delete' && !(await confirmAction('删除人格', `永久删除「${row.name}」？`))) return;
            if (action === 'quota-reset' && !(await confirmAction('重置配额', `清零「${row.identifier}」在 ${data.date} 的用量？`))) return;
            const operations = {
                'persona-delete': [`${path}/${id}/delete`, '已删除人格'],
                'persona-default': [`${path}/${id}/set_default`, '已更新默认人格'],
                'tool-toggle': [`${path}/${id}/${row.enabled ? 'disable' : 'enable'}`, row.enabled ? '工具已停用' : '工具已启用'],
                'quota-reset': [`${path}/reset`, '已重置配额', { quota_key: id, date: data.date }],
            };
            if (!Object.hasOwn(operations, action)) return;
            const [endpoint, message, args] = operations[action];
            return mutate(button, `${view}:${id}`, async () => { await post(endpoint, args); notice(message); await load(); });
        });
        void load();
        return { root };
    }

    function configPanel(root) {
        root.className = 'ledger';
        root.innerHTML = `<div class="ledger-tools settings-tools"><label class="field"><span>搜索设置</span><input type="search" placeholder="搜索名称、说明或配置键"></label>
            <label class="field"><span>设置分组</span><select><option value="">全部分组</option>${CONFIG_GROUPS.map(group => `<option value="${e(group.id)}">${e(group.label)}</option>`).join('')}</select></label>
            <div class="actions">${btn('reload-settings', '重新加载')}</div></div>
            <form class="settings-form" novalidate><fieldset class="settings-fields"></fieldset>
                <div class="settings-bar" hidden><p role="status"></p><div class="actions">${btn('discard', '放弃修改', { kind: 'quiet' })}
                    <button type="submit" class="btn primary" disabled>预览并保存</button></div></div></form>`;
        const search = root.querySelector('input');
        const groupPicker = root.querySelector('select');
        const form = root.querySelector('form');
        const bar = form.querySelector('.settings-bar');
        const status = bar.querySelector('[role=status]');
        const save = bar.querySelector('button[type=submit]');
        const discard = bar.querySelector('[data-action=discard]');
        const reload = root.querySelector('[data-action=reload-settings]');
        const fields = form.querySelector('fieldset');
        let config, initial = {}, busy = false;
        const read = (input, field) => field.type === 'checkbox' ? input.checked : input.value;
        function changes() {
            return CONFIG_FIELDS.filter(field => {
                const input = form.elements.namedItem(field.key);
                if (!input) return false;
                const value = read(input, field);
                return value !== initial[field.key] && !(field.sensitive && !value.trim());
            });
        }
        function updateStatus() {
            const count = changes().length;
            bar.hidden = !count;
            status.textContent = count ? `${number(count)} 项改动未保存` : '';
            save.disabled = busy || !count;
            discard.disabled = reload.disabled = busy;
        }
        function filter() {
            if (!config) return;
            let visible = 0;
            for (const group of CONFIG_GROUPS) {
                const section = fields.querySelector(`[data-group="${group.id}"]`);
                const sameGroup = !groupPicker.value || groupPicker.value === group.id;
                const groupMatches = matches(search.value, group.label);
                let count = 0;
                for (const row of section.querySelectorAll('[data-field]')) {
                    row.hidden = !sameGroup || !(groupMatches || matches(search.value, row.textContent, row.dataset.field));
                    if (!row.hidden) ++count;
                }
                section.hidden = !count;
                visible += count;
            }
            fields.querySelector('.no-settings').hidden = visible > 0;
        }
        function render() {
            fields.innerHTML = CONFIG_GROUPS.map(group => `<section class="settings-group" data-group="${e(group.id)}"><header><h2>${e(group.label)}</h2></header>
                ${CONFIG_FIELDS.filter(f => f.group === group.id).map(field => {
                    const value = config[field.key] ?? '';
                    const attrs = `id="setting-${e(field.key)}" name="${e(field.key)}" aria-describedby="hint-${e(field.key)}"`;
                    let input;
                    if (field.type === 'checkbox') input = `<input ${attrs} type="checkbox" ${value ? 'checked' : ''}>`;
                    else if (field.type === 'select') input = `<select ${attrs}><option value="" disabled ${field.options.includes(value) ? '' : 'selected'}>请选择</option>${field.options.map(option => `<option ${value === option ? 'selected' : ''} value="${e(option)}">${e(option)}</option>`).join('')}</select>`;
                    else if (field.sensitive) input = `<input ${attrs} type="password" autocomplete="new-password" placeholder="${config[`${field.key}_set`] ? '已设置，留空不修改' : '未设置'}">`;
                    else input = `<input ${attrs} type="${e(field.type)}" ${field.type === 'number' ? 'step="any"' : ''} value="${e(value)}">`;
                    return `<div class="setting" data-field="${e(field.key)}"><div><label for="setting-${e(field.key)}">${e(field.label)}</label> ${field.restart ? '<span class="tag">需重启</span>' : ''}
                        <p id="hint-${e(field.key)}" class="muted">${e(field.hint)}</p></div><div class="setting-value">${input}</div></div>`;
                }).join('')}</section>`).join('') + '<p class="state no-settings" hidden>未找到设置。</p>';
            initial = Object.fromEntries(CONFIG_FIELDS.map(field => [field.key, read(form.elements.namedItem(field.key), field)]));
            filter();
            updateStatus();
        }
        async function load() {
            if (!config) fields.innerHTML = loading;
            try { config = await get('/api/config'); render(); }
            catch (error) {
                if (!config) fields.innerHTML = `<p class="state" role="alert">加载设置失败：${e(error.message)}</p>`;
                else notice(`刷新失败：${error.message}`, true);
            }
        }
        async function whileBusy(task) {
            if (busy) return;
            busy = fields.disabled = true;
            updateStatus();
            try { await task(); }
            catch (error) { notice(`保存失败：${error.message}`, true); }
            finally { busy = fields.disabled = false; updateStatus(); }
        }
        search.addEventListener('input', filter);
        groupPicker.addEventListener('change', filter);
        form.addEventListener('input', updateStatus);
        async function reloadSettings() {
            if (changes().length && !(await confirmAction('放弃修改', '未保存的改动将丢失。'))) return;
            await whileBusy(load);
        }
        reload.addEventListener('click', reloadSettings);
        discard.addEventListener('click', reloadSettings);
        form.addEventListener('submit', async event => {
            event.preventDefault();
            if (busy) return;
            const changed = changes();
            if (!changed.length) return;
            const body = {};
            for (const field of changed) {
                const input = form.elements.namedItem(field.key);
                const value = read(input, field);
                if (field.type === 'number' && (value === '' || !Number.isFinite(input.valueAsNumber))) {
                    search.value = '';
                    groupPicker.value = field.group;
                    filter();
                    input.focus();
                    notice(`请在「${field.label}」中填写有效数字。`, true);
                    return;
                }
                body[field.key] = field.type === 'number' ? input.valueAsNumber : value;
            }
            const restart = changed.some(field => field.restart);
            const display = value => typeof value === 'boolean' ? (value ? '开启' : '关闭') : value === '' ? '空' : value;
            const details = `<ul class="change-list">${changed.map(field => {
                const { key, label } = field;
                let before = display(initial[key]);
                let after = display(body[key]);
                if (field.sensitive) {
                    const configured = config[`${key}_set`];
                    before = configured ? '已设置' : '未设置';
                    after = configured ? '更换密钥' : '设置密钥';
                } else if (key === 'mysql_url') {
                    before = initial[key] ? '已填写（已隐藏）' : '空';
                    after = body[key] ? '更新地址（已隐藏）' : '清空地址';
                }
                return `<li><h3>${e(label)}${field.restart ? ' <span class="tag">需重启</span>' : ''}</h3>
                    <dl><div><dt>当前值</dt><dd>${e(before)}</dd></div><div><dt>保存后</dt><dd>${e(after)}</dd></div></dl></li>`;
            }).join('')}</ul>`;
            const note = `${number(changed.length)} 项改动。${restart ? '标有「需重启」的设置要在重启插件后才会生效。' : ''}`;
            if (!(await confirmAction('确认保存', note, { title: '预览改动', danger: false, details }))) return;
            await whileBusy(async () => {
                await post('/api/config/update', body);
                // Use the submitted values until a reload succeeds, without retaining credentials.
                for (const field of changed) {
                    if (field.sensitive) config[`${field.key}_set`] = true;
                    else config[field.key] = body[field.key];
                }
                render();
                notice(restart ? '已保存。请重启插件，让相关设置生效。' : '设置已保存');
                await load();
            });
        });
        void whileBusy(load);
        return { root, openGroup(group) { search.value = ''; groupPicker.value = group; filter(); } };
    }
    return { open };
}
