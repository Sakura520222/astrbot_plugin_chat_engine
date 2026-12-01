function createSessionWorkspace(openSettings) {
    const { $, escapeHtml: e, number, time, get, post, btn, empty, loading, failure, matches, facts, notice, confirmAction, mutate, edit } = CE;
    const pageSize = 20;
    const list = $('session-list');
    const body = $('session-content');
    const header = $('session-header');
    const workspace = $('session-workspace');
    const roleLabels = new Map([['user', '用户'], ['assistant', '助手'], ['observed', '旁观'], ['tool', '工具'], ['system', '系统']]);
    const memoryTypes = { short: '短期记忆', long: '长期记忆' };
    const diagnosticLabels = {
        received: '已收到', empty: '没有文字或图片', image_only: '纯图片，未触发聊天', command: '由会话命令处理',
        passthrough: '交给其他命令处理器', not_triggered: '未触发聊天', recorded: '已记为旁观消息',
        debounced: '等待合并', batch_passive: '并入消息批次', batched: '已并入另一条消息',
        buffered: '暂存，等待下轮', redirect: '重启当前模型请求', steer: '加入当前工具回合',
        preparing: '准备模型输入', calling: '调用模型', busy: '会话正忙（有任务进行中）', no_provider: '无可用模型',
        hook_stopped: '被框架钩子停止', model_failed: '模型均失败', failed: '处理失败',
        partial: '输出不完整（部分内容已送出）', superseded: '被更新的消息取代',
        processed: '处理完毕', no_output: '没有输出', send_failed: '存在发送失败',
        handed_to_framework: '已交给框架发送（不保证送达）', handed_to_platform: '已交给平台发送（不保证送达）',
        ok: '返回成功', error: '调用出错', no_response: '没有响应',
        // 主动回复管理器的状态：sent / handed_to_* 都只表示已交付发送，不代表对方已收到
        no_origin: '未识别会话来源，跳过', stale_scope: '会话来源已变化，跳过',
        quiet: '免打扰时段，跳过', inflight: '会话正在处理消息，跳过',
        silent: '模型决定不发言', invalidated: '被新消息作废',
        judged_no: 'AI 判断为不插话', judged_yes: 'AI 判断为可以插话',
        sent: '已交给平台发送（不保证送达）',
    };
    const rules = [
        ['timeout', '超时主动发言', 'timeout_enabled', '一段时间内没有新消息时尝试回复。'],
        ['round', '轮数触发', 'round_enabled', '群聊消息达到设定条数时回复。'],
        ['ai_judge', 'AI 判断插话', 'ai_judge_enabled', '群里暂时没有新消息时，由模型决定是否回复。'],
    ];
    let page = 1, pages = 1, rows = [], listRequest = 0, timer, started = false;
    let selected = null, section = 'context', sectionRequest = 0, archiveId = null, sectionData;
    let disposeTimeline;
    // Legacy keys use "platform:private:id", canonical UMO keys use "platform:FriendMessage:id".
    const isPrivate = key => key.includes(':private:') || key.includes(':FriendMessage:');
    // Canonical keys are UMO-shaped ("platform:MessageType:id"); older rows keep plain keys.
    const isLegacyKey = key => !['GroupMessage', 'FriendMessage', 'OtherMessage'].includes(key.split(':', 2)[1]);
    const kindLabel = key => isPrivate(key) ? '私聊' : '群聊';

    function sessionPath(resource, key) {
        // The Dashboard bridge treats reserved path characters as invalid.
        if (/[#?\\/%]/.test(key)) {
            const encoded = Array.from(new TextEncoder().encode(key), byte => byte.toString(16).padStart(2, '0')).join('');
            return `/api/keyed/${resource}/${encoded}`;
        }
        return `/api/${resource}/${key}`;
    }

    async function loadFinder({ preserve = false } = {}) {
        clearTimeout(timer);
        const request = ++listRequest;
        const query = $('session-search').value.trim();
        const kind = $('session-kind').value;
        const source = $('session-source').value;
        const scoped = source !== 'history';
        const showBusy = !preserve || !rows.length;
        if (showBusy) {
            list.innerHTML = loading;
            $('finder-count').textContent = '';
            $('finder-pages').hidden = true;
        }
        try {
            let total;
            const data = await get(source === 'registry' ? '/api/proactive/sessions' : source === 'utility' ? '/api/utility/sessions' : '/api/sessions', scoped ? undefined : { page, page_size: pageSize, query, kind });
            if (request !== listRequest) return;
            if (scoped) {
                const found = (data.sessions || []).filter(({ session_key: key }) =>
                    (!kind || kind === (isPrivate(key) ? 'private' : 'group')) && matches(query, key));
                total = found.length;
                page = Math.min(page, Math.max(1, Math.ceil(total / pageSize)));
                rows = found.slice((page - 1) * pageSize, page * pageSize);
            } else {
                total = data.total || 0;
                const last = Math.max(1, Math.ceil(total / pageSize));
                if (page > last) { page = last; return loadFinder(); }
                rows = data.sessions || [];
            }
            pages = Math.max(1, Math.ceil(total / pageSize));
            $('finder-count').textContent = `${number(total)} 个会话`;
            $('finder-pages').hidden = pages <= 1;
            $('finder-page').textContent = `${page} / ${pages}`;
            $('finder-prev').disabled = page <= 1;
            $('finder-next').disabled = page >= pages;
            const focusedKey = list.contains(document.activeElement) ? document.activeElement.dataset.id : null;
            renderFinder();
            if (focusedKey) ([...list.querySelectorAll('button')].find(el => el.dataset.id === focusedKey) || $('session-search')).focus();
            const current = !scoped && rows.find(row => row.session_key === selected?.session_key);
            if (current) { selected = Object.assign(selected, current); renderHeader(); }
        } catch (error) {
            if (request !== listRequest) return;
            if (showBusy) list.innerHTML = failure(error, 'finder-retry');
            else notice(error.message, true);
        }
    }

    function renderFinder() {
        const source = $('session-source').value;
        const emptyTitle = { history: '暂无聊天记录', registry: '暂无主动回复会话', utility: '暂无诊断、规则或提醒' }[source];
        list.innerHTML = rows.map((row) => {
            const key = row.session_key;
            const [, , ...parts] = key.split(':');
            const label = parts.join(':') || key;
            return `<button type="button" class="session-choice" data-action="open-session" data-id="${e(key)}" ${key === selected?.session_key ? 'aria-current="true"' : ''}>
                <span class="session-choice-top"><strong>${e(label)}</strong><span>${e(kindLabel(key))}</span></span>
                <code>${e(key)}</code>
                <span class="session-choice-meta">${row.message_count == null ? (source === 'utility' ? '诊断、规则或提醒' : '已登记主动回复') : `${number(row.message_count)} 条消息${row.archive_count ? ` · ${number(row.archive_count)} 个归档` : ''}`}<span>${e(time(row.updated_at || row.last_message_at))}</span></span>
            </button>`;
        }).join('') || ($('session-search').value.trim() || $('session-kind').value
            ? empty('未找到会话', '换个关键词，或查看全部类型。')
            : empty(emptyTitle));
    }

    function renderHeader() {
        if (!selected) return;
        const { session_key: key, updated_at, archive_count, message_count } = selected;
        const title = header.querySelector('h2');
        if (!title) {
            header.innerHTML = `<div class="record-heading"><div><h2 tabindex="-1"></h2><code></code></div><div class="actions">
                ${btn('refresh', '刷新详情', { kind: 'quiet' })}${btn('session-delete', '删除会话', { kind: 'danger' })}</div></div><div class="session-meta"></div>`;
        }
        const label = key.split(':').slice(2).join(':') || key;
        header.querySelector('h2').textContent = `${kindLabel(key)} · ${label}`;
        header.querySelector('code').textContent = key;
        header.querySelector('[data-action=session-delete]').hidden = message_count == null;
        header.querySelector('.session-meta').textContent = [isLegacyKey(key) ? '旧会话' : null,
            message_count == null ? null : `${number(message_count)} 条消息`,
            archive_count == null ? null : `${number(archive_count)} 个归档`, updated_at ? `更新于 ${time(updated_at)}（北京时间）` : null].filter(Boolean).join('　·　');
    }

    function openSession(key) {
        const row = rows.find(item => item.session_key === key);
        if (!row) return;
        selected = { ...row };
        for (const el of list.querySelectorAll('.session-choice')) {
            if (el.dataset.id === key) el.setAttribute('aria-current', 'true');
            else el.removeAttribute('aria-current');
        }
        $('session-welcome').hidden = true;
        $('session-record').hidden = false;
        workspace.classList.add('has-record');
        renderHeader();
        const mobile = Boolean($('finder-back').getClientRects().length);
        if (mobile) workspace.scrollIntoView({ block: 'start' });
        header.querySelector('h2').focus({ preventScroll: mobile });
        showSection('context');
    }

    function backToFinder() {
        workspace.classList.remove('has-record');
        ([...list.querySelectorAll('button')].find(el => el.dataset.id === selected?.session_key) || $('session-search')).focus();
    }

    async function showSection(next = section, id = null, memoryId = '') {
        if (!selected) return;
        disposeTimeline?.();
        disposeTimeline = undefined;
        const request = ++sectionRequest;
        section = next;
        archiveId = id;
        sectionData = undefined;
        for (const button of workspace.querySelectorAll('[data-section]')) {
            if (button.dataset.section === section) button.setAttribute('aria-current', 'true');
            else button.removeAttribute('aria-current');
        }
        const key = selected.session_key;
        const base = sessionPath('sessions', key);
        const memories = sessionPath('memories', key);
        const query = selected.umo ? { umo: selected.umo } : undefined;
        body.innerHTML = loading;
        try {
            let data;
            if (next === 'context') data = await get(base);
            if (next === 'preview') data = await get(`${base}/llm-preview`, query);
            if (next === 'archives') data = await get(id == null ? `${base}/archives` : `${base}/archives/${id}`);
            if (next === 'memory') data = await Promise.all([get(`${memories}/short`), get(`${memories}/long`)]);
            if (next === 'proactive') data = await Promise.all([get('/api/proactive/sessions'), get('/api/config'), get(`${base}/utility`, query)]);
            if (next === 'diagnostics' || next === 'policy') data = await get(`${base}/utility`, query);
            if (request !== sectionRequest) return;
            sectionData = data;
            renderSection();
            if (next === 'memory' && memoryId) {
                const search = $('memory-search');
                search.value = memoryId;
                renderMemory();
                search.focus();
            }
        } catch (error) {
            if (request === sectionRequest) body.innerHTML = failure(error);
        }
    }

    function renderSection() {
        const data = sectionData;
        if (section === 'context') {
            body.innerHTML = `<div class="row-between"><h3>已保存的消息</h3>${selected.message_count == null ? '' : btn('session-clear', '清空上下文', { kind: 'danger' })}</div>
                ${facts([['输入 Token', number(data.prompt_tokens)], ['输出 Token', number(data.completion_tokens)], ['累计 Token', number(data.total_tokens)]])}`;
            renderTimeline(data, sessionPath('sessions', selected.session_key));
        } else if (section === 'preview') {
            const filter = data.filter_summary;
            const limits = data.preview_limits || {};
            const factsRows = [
                ['Provider', data.provider || '未识别'],
                ['支持的输入类型', (data.modalities || []).join(' / ') || '—'],
                ['估算 Token', number(data.estimated_tokens)],
                ['消息条数', data.omitted_messages
                    ? `最近 ${number(data.preview_messages)} 条（更早 ${number(data.omitted_messages)} 条未列出）`
                    : number(data.context_count)],
            ];
            if (data.environment) factsRows.push(['群聊环境（缓存）', data.environment]);
            body.innerHTML = `<h3>模型输入预览</h3><p class="muted">这是按${data.umo ? '所选会话规则' : '默认模型和人格'}生成的预览。实际回复请看「回复诊断」。</p>
                <p class="muted">预览为近似值：图片等媒体只显示占位符，不加载原图；每段文字最多 ${number(limits.max_text_chars ?? 2000)} 字。运行时还会注入当前时间、群信息和记忆等环境内容，这里未完整展示。</p>
                ${data.origins?.length > 1 ? originControl(data) : ''}
                ${facts(factsRows)}
                ${filter ? `<p class="muted">过滤结果：图片 ${number(filter.fixed_image_blocks)}、音频 ${number(filter.fixed_audio_blocks)}，修正工具消息 ${number(filter.fixed_tool_messages)}、移除调用 ${number(filter.removed_tool_calls)}。</p>` : ''}
                <details class="disclosure"><summary>系统提示词 · ${number(data.system_prompt_length)} 字</summary><pre>${e(data.system_prompt || '无')}</pre></details>
                <details class="disclosure"><summary>启用的工具 · ${number(data.tool_count)}</summary><p class="mono">${e((data.tools || []).join(' · ') || '无')}</p></details>`;
            renderTimeline({ messages: data.contexts || [] });
        } else if (section === 'archives') {
            if (archiveId != null) {
                body.innerHTML = `<div class="actions">${btn('archive-back', '返回归档列表', { kind: 'quiet' })}${btn('archive-restore', '恢复并继续', { id: data.id, kind: 'primary' })}</div><h3 class="archive-title" tabindex="-1">${e(data.title || '归档详情')}</h3>`;
                renderTimeline(data, `${sessionPath('sessions', selected.session_key)}/archives/${data.id}`);
                body.querySelector('.archive-title').focus();
            } else {
                body.innerHTML = `<h3>归档</h3><p class="muted">在聊天中发送 <code>/new</code> 可归档当前上下文。复制后，恢复副本即可接着聊，原归档不变。</p><div class="record-list">${(data.archives || []).map(a => `<article class="record-row">
                    <div><h4>${e(a.title || '未命名')}</h4><p class="muted">${number(a.message_count)} 条消息 · ${e(time(a.updated_at))}</p></div>
                    <div class="actions">${btn('archive-open', '查看', { id: a.id })}${btn('archive-copy', '复制为新对话', { id: a.id })}${btn('archive-restore', '恢复', { id: a.id })}${btn('archive-delete', '删除', { id: a.id, kind: 'danger' })}</div></article>`).join('') || empty('暂无归档')}</div>`;
            }
        } else if (section === 'memory') {
            body.innerHTML = `<h3>会话记忆</h3><label class="field inline-field"><span>搜索记忆</span><input id="memory-search" type="search" placeholder="按内容或记忆 ID 搜索"></label><div id="memory-results"></div>`;
            $('memory-search').addEventListener('input', renderMemory);
            renderMemory();
        } else if (section === 'diagnostics' || section === 'policy') {
            renderUtility(data);
        } else if (section === 'proactive') {
            const [registry, config, utility] = data;
            const current = (registry.sessions || []).find(row => row.session_key === selected.session_key) || {};
            const on = registry.enabled;
            const scoped = utility.umo === selected.session_key && !isLegacyKey(selected.session_key);
            const descriptions = [config.proactive_timeout_minutes ? `${config.proactive_timeout_minutes} 分钟 · 触发概率 ${config.proactive_timeout_probability ?? '—'}%` : '',
                config.proactive_round_interval ? `每 ${config.proactive_round_interval} 条消息` : '全局间隔为 0，不会触发',
                config.proactive_ai_judge_interval ? `每 ${config.proactive_ai_judge_interval} 条消息` : '全局间隔为 0，不会触发'];
            body.innerHTML = `<div class="row-between"><h3>会话主动回复</h3>${btn('proactive-settings', '全局设置')}</div>
                <p class="callout">${on ? '这些规则只影响当前会话，并对下方选中的会话来源生效。建议只开启「轮数触发」或「AI 判断插话」中的一项。' : '主动回复当前没有运行。要使用这些规则，请先在设置里启用「主动回复」，然后重启插件。'}</p>
                ${originControl(utility)}
                ${isLegacyKey(selected.session_key) ? '<p class="muted">这是旧会话，不能开启主动回复。请在对应聊天中发一条消息，再打开新会话。</p>' : ''}
                <div class="record-list">${rules.map(([id, title, field, hint], index) => {
                    const applies = id === 'timeout' || selected.session_key.split(':', 2)[1] === 'GroupMessage';
                    const enabled = on && scoped && current.umo === utility.umo && current[field];
                    return `<article class="record-row"><div><h4>${title} <span class="tag ${enabled && applies ? 'positive' : ''}">${!applies ? '仅群聊' : enabled ? '已启用' : '已停用'}</span></h4>
                        <p class="muted">${hint}${descriptions[index] && applies ? ` ${e(descriptions[index])}。` : ''}</p></div>
                        ${btn('rule-toggle', enabled ? '停用' : '启用', { id, disabled: !on || !applies || !scoped })}</article>`;
                }).join('')}</div>${renderReminders(utility)}`;
        }
        $('utility-origin')?.addEventListener('change', event => {
            selected.umo = event.target.value;
            void showSection();
        });
    }

    function originControl(data) {
        if (!data.origins?.length) return empty('尚未识别会话来源', '在目标群聊或私聊中发一条消息，再刷新此页。');
        if (data.origins.length === 1 && data.umo) return `<p class="muted origin-label">会话来源：<code>${e(data.umo)}</code></p>`;
        return `<label class="field inline-field"><span>会话来源</span><select id="utility-origin">
            <option value="" disabled ${data.umo ? '' : 'selected'}>选择平台实例和会话</option>
            ${data.origins.map(umo => `<option value="${e(umo)}" ${data.umo === umo ? 'selected' : ''}>${e(umo)}</option>`).join('')}
            </select></label>`;
    }

    function renderUtility(data) {
        const diagnostics = section === 'diagnostics';
        const title = diagnostics ? '回复诊断' : '会话规则';
        body.innerHTML = `<h3>${title}</h3>${originControl(data)}`;
        if (!data.umo) return;
        if (diagnostics) {
            const rows = data.diagnostics || [];
            body.insertAdjacentHTML('beforeend', `<p class="muted">记录最近的处理步骤，插件重启后清空。不记录正文或提示词。</p>
                <div class="record-list">${rows.map(row => `<details class="disclosure diagnostic-entry">
                    <summary><strong>${e(diagnosticLabels[row.status] || row.status)}</strong> · ${e(time(row.created_at))}${row.message_id ? ` · 消息 <code>${e(row.message_id)}</code>` : ''}</summary>
                    ${row.batch_id ? `<p class="muted">合并到记录 <code>${e(row.batch_id.slice(0, 8))}</code></p>` : ''}
                    <p class="muted">记录 <code>${e(row.id.slice(0, 8))}</code>${row.steps?.length ? ` · ${row.steps.map(step => `${e(diagnosticLabels[step.status] || step.status)} ${number(step.elapsed_ms)} 毫秒`).join(' → ')}` : ''}</p>
                    ${row.providers?.length ? `<h4>模型尝试</h4><ol class="trace-list">${row.providers.map(p => `<li>${e(p.id)} · ${e(diagnosticLabels[p.status] || p.status)}${p.elapsed_ms == null ? '' : ` · ${number(p.elapsed_ms)} 毫秒`}</li>`).join('')}</ol>` : ''}
                    ${row.memory?.length ? `<h4>加入模型输入的记忆</h4><ul class="trace-list">${row.memory.map(item => `<li>${e(({ recent: '短期', pinned: '置顶', retrieved: '语义检索' })[item.reason])} · <code>${e(item.id)}</code> ${btn('open-memory-hit', '查看记忆', { kind: 'quiet', id: item.id })}</li>`).join('')}</ul>` : ''}
                    </details>`).join('') || empty('暂无诊断记录')}</div>`);
            return;
        }
        const policy = data.policy;
        const group = data.umo.split(':')[1] === 'GroupMessage';
        body.insertAdjacentHTML('beforeend', `<div class="row-between subsection"><h4>当前生效</h4>${btn('policy-edit', '编辑规则', { kind: 'primary' })}</div>
            ${facts([['人格', policy.effective_persona], ['免打扰（上海时间）', policy.quiet_start ? `${policy.quiet_start} 至 ${policy.quiet_end}` : '未设置'], ...(group ? [['群聊摘要', policy.digest_enabled ? '已开启' : '未开启']] : [])])}
            <h4 class="subsection">回复规则</h4><p class="memory-text">${e(policy.reply_instructions || '未设置额外规则')}</p>
            <p class="muted">免打扰只暂停自动插话，直接对话和已经设置的提醒仍可发送。</p>
            ${group ? '<p class="muted">开启后，管理员可以在群里 @机器人并发送 <code>/ce_digest [条数]</code> 查看摘要。插件最多保留开启后最近 60 条文字消息，关闭摘要时清除这些记录。要记下没触发回复的消息，还需打开「被动记录群聊消息」。</p>' : ''}`);
    }

    function renderReminders(data) {
        if (!data.umo) {
            return `<section class="subsection"><h4>提醒</h4><p class="muted">在上方选择会话来源后，可以查看和取消已设置的提醒。</p></section>`;
        }
        return `<section class="subsection"><h4>提醒</h4><p class="muted">在聊天中发送 <code>/ce_remind 15 喝水</code> 创建提醒。时间按上海时区显示。</p>
            <div class="record-list">${(data.reminders || []).map(row => `<article class="record-row"><div>
                <p class="memory-text">${e(row.text)}</p><p class="muted">${e(time(row.due_at))} · ${e(row.status_label)} · <code>${e(row.id)}</code></p></div>
                ${row.status === 'pending' ? btn('reminder-cancel', '取消提醒', { id: row.id }) : ''}</article>`).join('') || empty('当前会话没有提醒')}</div></section>`;
    }

    function bindHistoryImages(container) {
        const scope = { key: selected.session_key, ...(archiveId == null ? {} : { archive: String(archiveId) }) };
        const requestImage = (details, size) => get('/api/history-image', {
            ...scope, index: Number(details.dataset.index), part: Number(details.dataset.part), stamp: details.dataset.stamp, size,
        });
        const dataImage = /^data:image\/(?:png|jpeg|gif|webp|bmp);base64,/i;
        const queued = [];
        let running = 0, disposed = false;
        function pump() {
            while (!disposed && running < 2 && queued.length) {
                const img = queued.shift();
                const caption = img.previousElementSibling;
                running++;
                requestImage(img.closest('details'), 'thumbnail').then(({ url }) => {
                    if (disposed) return;
                    if (!dataImage.test(url || '')) throw new Error('Invalid thumbnail');
                    img.src = url;
                    img.hidden = false;
                    caption.textContent = '查看原图';
                }).catch(() => {
                    if (!disposed) caption.textContent = '无法显示缩略图，点此查看原图';
                }).finally(() => { running--; pump(); });
            }
        }
        const observer = typeof IntersectionObserver === 'function' ? new IntersectionObserver(entries => {
            for (const { isIntersecting, target } of entries) {
                if (!isIntersecting) continue;
                observer.unobserve(target);
                queued.push(target.querySelector('.history-thumb'));
            }
            pump();
        }, { rootMargin: '120px' }) : null;
        for (const details of container.querySelectorAll('.history-image')) {
            const thumb = details.querySelector('.history-thumb');
            if (thumb) {
                if (observer) observer.observe(details.querySelector('summary'));
                else queued.push(thumb);
            }
            const status = details.querySelector('.history-media-status');
            const image = details.querySelector('.history-original');
            let busy = false;
            image.addEventListener('error', () => {
                image.hidden = true;
                image.removeAttribute('src');
                if (details.open) status.textContent = '原图加载失败。收起后可重试。';
            });
            details.addEventListener('toggle', async () => {
                if (disposed) return;
                if (!details.open) {
                    image.hidden = true;
                    image.removeAttribute('src');
                    status.textContent = '';
                    return;
                }
                if (busy) { status.textContent = '正在加载原图…'; return; }
                if (image.hasAttribute('src')) return;
                status.textContent = '正在加载原图…';
                busy = true;
                try {
                    const { url } = await requestImage(details, 'original');
                    if (disposed || !details.open) return;
                    if (!(thumb ? dataImage : /^https?:\/\//i).test(url || '')) throw new Error('原图地址无效。');
                    image.src = url;
                    image.hidden = false;
                    status.textContent = '';
                } catch (error) {
                    if (!disposed && details.open) status.textContent = error.message || '原图加载失败。收起后可重试。';
                } finally {
                    busy = false;
                }
            });
        }
        pump();
        return () => { disposed = true; observer?.disconnect(); queued.length = 0; };
    }

    function renderTimeline(initialPage, historyPath) {
        const { messages = [], message_count: total } = initialPage;
        if (!messages.length) { body.insertAdjacentHTML('beforeend', empty('没有消息记录')); return; }
        body.insertAdjacentHTML('beforeend', `<div class="timeline-tools"><label class="field"><span>${historyPath ? '本页消息角色' : '消息角色'}</span><select id="message-role"><option value="">全部角色</option>${[...roleLabels].map(([role, label]) => `<option value="${role}">${label}</option>`).join('')}</select></label><span id="message-count" class="muted" role="status"></span></div><div id="history-nav" class="actions" ${historyPath ? 'aria-label="历史消息翻页" role="group"' : 'hidden'}></div><p id="history-error" class="muted" role="alert" hidden></p><div id="message-results"></div>`);
        let shown = 40, history = historyPath ? initialPage : null, clearImages, pageBusy = false;
        const visited = [''];
        const role = $('message-role');
        const results = $('message-results');
        const nav = $('history-nav');
        const error = $('history-error');
        disposeTimeline = () => clearImages?.();

        async function go(before, older) {
            if (pageBusy || !nav.isConnected) return;
            pageBusy = true;
            error.hidden = true;
            renderNav();
            try {
                // Returning to the first page must not skip rows added since it was opened.
                const next = before ? await get(historyPath, { before }) : initialPage;
                if (!nav.isConnected) return;
                if (older) visited.push(before);
                else visited.pop();
                history = next;
            } catch {
                if (!nav.isConnected) return;
                error.textContent = '加载这页失败。可以重试；如果记录已变化，请刷新详情。';
                error.hidden = false;
            } finally {
                pageBusy = false;
            }
            if (error.hidden) render();
            else renderNav();
            (nav.querySelector(`[data-action=${older ? 'older-page' : 'newer-page'}]:not(:disabled)`) ||
                nav.querySelector('button:not(:disabled)') || role).focus();
        }

        function renderNav() {
            if (!history) return;
            nav.setAttribute('aria-busy', String(pageBusy));
            nav.hidden = !initialPage.next_before;
            nav.innerHTML = btn('older-page', '更早一页', { disabled: pageBusy || !history.next_before }) +
                btn('newer-page', '较新一页', { disabled: pageBusy || visited.length < 2 });
            nav.querySelector('[data-action=older-page]').addEventListener('click', () => go(history.next_before, true));
            nav.querySelector('[data-action=newer-page]').addEventListener('click', () => go(visited.at(-2), false));
        }

        function render() {
            clearImages?.();
            const rows = history?.messages || messages;
            const start = history?.start_index || 0;
            const filtered = rows.map((msg, index) => [msg, start + index + 1]).filter(([msg]) => !role.value || msg.role === role.value);
            const count = history ? total : filtered.length;
            $('message-count').textContent = history ? `第 ${number(start + 1)} 至 ${number(start + rows.length)} 条，共 ${number(count)} 条${role.value ? `（本页匹配 ${number(filtered.length)} 条）` : ''}` : `显示 ${number(Math.min(count, shown))} / ${number(count)} 条`;
            renderNav();
            results.innerHTML = (!history && filtered.length > shown ? btn('older', '显示更早的消息') : '') + (filtered.length ? `<ol class="timeline">${filtered.slice(-shown).map(([msg, i]) => {
                const label = roleLabels.get(msg.role) || msg.role || '未知';
                const content = typeof msg.content === 'string' ? e(msg.content) : (Array.isArray(msg.content) ? msg.content.map(part => {
                    if (part.type === 'text') return e(part.text);
                    if (part.redacted) return part.type === 'audio' ? '[音频]' : '[图片]';
                    if (part.type === 'history_image' && history) return `<details class="history-image" name="history-image" data-index="${e(part.index)}" data-part="${e(part.part)}" data-stamp="${e(part.stamp)}"><summary>${part.remote ? '<span>加载外链原图</span>' : '<span>查看原图</span><img class="history-thumb" alt="缩略图" hidden>'}</summary><p class="history-media-status muted" role="status"></p><img class="history-original" alt="消息原图" referrerpolicy="no-referrer" hidden></details>`;
                    if (part.type === 'image_url' || part.type === 'image_ref') return '[图片]';
                    return `[${e(part.type || '附件')}]`;
                }).join('\n') : '');
                const tools = Array.isArray(msg.tool_calls) ? msg.tool_calls.map(call => call?.function?.name).filter(Boolean).join(' · ') : '';
                return `<li><div class="message-index">${number(i)}</div><div class="message-main"><h4><span class="role-label" data-role="${e(msg.role)}">${e(label)}</span>${msg.name ? `<code>${e(msg.name)}</code>` : ''}</h4>
                    <div class="message-text">${content || '<span class="muted">无文本内容</span>'}</div>${tools ? `<p class="muted">调用：${e(tools)}</p>` : ''}</div></li>`;
            }).join('')}</ol>` : empty('本页没有这个角色的消息'));
            results.querySelector('[data-action=older]')?.addEventListener('click', () => {
                shown += 40;
                render();
                (results.querySelector('[data-action=older]') || role).focus();
            });
            if (history) clearImages = bindHistoryImages(results);
        }
        role.addEventListener('change', () => { shown = 40; render(); });
        render();
    }

    function renderMemory() {
        const query = $('memory-search').value;
        $('memory-results').innerHTML = Object.entries(memoryTypes).map(([type, label], i) => {
            const memories = sectionData[i].memories || [];
            const found = memories.filter(item => matches(query, item.content, item.id));
            return `<section class="subsection"><div class="row-between"><h4>${label} <span class="muted">${number(found.length)}</span></h4>${btn('memory-add', '添加', { id: type })}</div>
                <div class="record-list">${found.map(item => `<article class="record-row"><div>
                    <p class="muted">${item.pinned ? '<span class="tag positive">置顶</span> ' : ''}<code>${e(String(item.id).slice(0, 8))}</code> · ${e(({ manual: '手动', auto: '自动', tool: '工具', llm: '模型', summary: '总结' })[item.source] || item.source || '未知来源')} · ${e(time(item.updated_at))}</p>
                    <p class="memory-text">${e(item.content)}</p></div><div class="actions">
                    ${btn('memory-edit', '编辑', { id: `${type}:${item.id}` })}${btn('memory-delete', '删除', { id: `${type}:${item.id}`, kind: 'danger' })}</div></article>`).join('') || empty(memories.length ? '未找到记忆' : `暂无${label}`)}</div></section>`;
        }).join('');
    }

    function openMemoryEditor(record, type, item) {
        const base = `${sessionPath('memories', record.session_key)}/${type}`;
        edit({ title: `${item ? '编辑' : '添加'}${memoryTypes[type]}`, fields: `<label class="field"><span>内容</span><textarea name="content" rows="5" required maxlength="500" autofocus>${e(item?.content)}</textarea></label>
            ${type === 'long' ? `<label class="check"><input type="checkbox" name="pinned" ${item?.pinned ? 'checked' : ''}> 置顶（每次对话都附上这条记忆）</label>` : ''}`,
        save: async form => {
            const content = form.get('content').trim();
            if (!content) throw new Error('请输入记忆内容。');
            await post(item ? `${base}/${item.id}/update` : base, { content, pinned: form.has('pinned') });
            notice(item ? '已更新记忆' : '已添加记忆');
            if (record === selected && section === 'memory') await showSection();
        } });
    }

    async function recordAction(button) {
        const record = selected;
        const { action, id } = button.dataset;
        if (!record) return;
        const key = record.session_key;
        const base = sessionPath('sessions', key);
        if (action === 'refresh' || action === 'reload') {
            await showSection(section, archiveId);
            if (action === 'refresh') void loadFinder({ preserve: true });
            return;
        }
        if (action === 'archive-back') return showSection('archives');
        if (action === 'archive-open') return showSection('archives', id);
        if (action === 'proactive-settings') return openSettings('proactive');
        if (action === 'open-memory-hit') return showSection('memory', null, id);
        if (action === 'policy-edit') {
            const { policy, umo } = sectionData;
            return mutate(button, `session:${key}`, async () => {
                const { personas = [] } = await get('/api/personas');
                if (record !== selected || section !== 'policy' || sectionData?.umo !== umo) return;
                const group = umo.split(':')[1] === 'GroupMessage';
                edit({ title: '会话规则', fields: `<label class="field"><span>人格</span><select name="persona_id" autofocus>
                    <option value="">继承默认人格</option>${personas.map(p => `<option value="${e(p.id)}" ${p.id === policy.persona_id ? 'selected' : ''}>${e(p.name)}</option>`).join('')}</select></label>
                    <label class="field"><span>回复规则</span><textarea name="reply_instructions" rows="4" maxlength="2000">${e(policy.reply_instructions)}</textarea></label>
                    <label class="field"><span>免打扰开始（上海时间）</span><input type="time" name="quiet_start" value="${e(policy.quiet_start)}"></label>
                    <label class="field"><span>免打扰结束（上海时间）</span><input type="time" name="quiet_end" value="${e(policy.quiet_end)}"></label>
                    <p class="muted">两项都留空即关闭免打扰；开始晚于结束时跨午夜。</p>
                    ${group ? `<label class="check"><input name="digest_enabled" type="checkbox" ${policy.digest_enabled ? 'checked' : ''}> 开启群聊摘要</label>` : ''}`,
                save: async form => {
                    const persona = form.get('persona_id');
                    await post(`${base}/policy`, { umo, persona_id: persona ? Number(persona) : null,
                        reply_instructions: form.get('reply_instructions'), quiet_start: form.get('quiet_start'),
                        quiet_end: form.get('quiet_end'), digest_enabled: form.has('digest_enabled') });
                    notice('已保存会话规则');
                    if (record === selected && section === 'policy') await showSection();
                } });
            });
        }
        if (action === 'reminder-cancel') {
            const umo = sectionData?.[2]?.umo;
            if (!umo || !(await confirmAction('取消提醒', `取消编号 ${id} 的待发提醒？`))) return;
            return mutate(button, `session:${key}`, async () => {
                await post(`${base}/reminders/${id}/cancel`, { umo });
                notice('已取消提醒');
                if (record === selected && section === 'proactive') await showSection();
            });
        }
        if (action === 'archive-copy') {
            return mutate(button, `session:${key}`, async () => {
                const result = await post(`${base}/archives/${id}/copy`);
                notice('已复制。恢复副本后可以接着聊，原归档保留。');
                if (record === selected && section === 'archives') await showSection('archives', result.id);
                await loadFinder({ preserve: true });
            });
        }
        const [type, memoryId] = id.split(/:(.*)/s);
        const entry = action.startsWith('memory-') && sectionData?.[type === 'short' ? 0 : 1]?.memories?.find(m => String(m.id) === memoryId);
        if (action === 'memory-add' || (action === 'memory-edit' && entry)) return openMemoryEditor(record, type, entry);
        const task = action === 'session-clear' ? ['清空上下文', `清空「${key}」的消息并将 Token 计数归零？清空后无法恢复，也不会创建归档。`, `${base}/clear`] :
            action === 'session-delete' ? ['删除会话', `删除「${key}」的当前会话记录？记忆和归档会保留。`, `${base}/delete`] :
            action === 'memory-delete' && entry ? ['删除记忆', `删除这条${memoryTypes[type]}？此操作不可恢复。`, `${sessionPath('memories', key)}/${type}/${memoryId}/delete`] : null;
        let operation = task;
        if (action === 'archive-restore' || action === 'archive-delete') {
            const archive = (archiveId == null ? sectionData?.archives?.find(a => String(a.id) === id) : sectionData);
            if (!archive) return;
            operation = action === 'archive-restore' ? ['恢复归档', `恢复「${archive.title || '未命名'}」？当前消息会先归档，恢复后的记录将移出归档列表。`, `${base}/archives/${id}/restore`] :
                ['删除归档', `永久删除「${archive.title || '未命名'}」？`, `${base}/archives/${id}/delete`];
        }
        if (operation) {
            const [label, question, path] = operation;
            const thenSection = section;
            if (!(await confirmAction(label, question, { danger: action !== 'archive-restore' }))) return;
            return mutate(button, `session:${key}`, async () => {
                await post(path);
                notice(`${label}成功`);
                if (record === selected && action === 'session-delete') {
                    backToFinder();
                    selected = null;
                    ++sectionRequest;
                    disposeTimeline?.();
                    disposeTimeline = undefined;
                    body.replaceChildren();
                    $('session-record').hidden = true;
                    $('session-welcome').hidden = false;
                } else if (record === selected && section === thenSection) {
                    await showSection(action === 'archive-restore' ? 'context' : section);
                }
                if (!action.startsWith('memory-')) await loadFinder({ preserve: true });
            });
        }
        if (action === 'rule-toggle') {
            const rule = rules.find(([value]) => value === id);
            if (!rule) return;
            const [registry, , utility] = sectionData;
            const current = registry.sessions?.find(row => row.session_key === key);
            const umo = utility?.umo || selected.umo;
            if (!umo) {
                notice('请先选择会话来源，再开启主动回复规则。', true);
                return;
            }
            return mutate(button, `session:${key}`, async () => {
                await post(`${sessionPath('proactive', key)}/${id}`, { enabled: !current?.[rule[2]], umo });
                notice('已更新主动回复规则');
                if (record === selected && section === 'proactive') await showSection();
            });
        }
    }

    $('session-search').addEventListener('input', () => {
        page = 1;
        clearTimeout(timer);
        ++listRequest;
        timer = setTimeout(loadFinder, 220);
    });
    for (const id of ['session-source', 'session-kind']) $(id).addEventListener('change', () => { page = 1; void loadFinder(); });
    $('finder-prev').addEventListener('click', () => { if (page > 1) { --page; void loadFinder(); } });
    $('finder-next').addEventListener('click', () => { if (page < pages) { ++page; void loadFinder(); } });
    $('finder-refresh').addEventListener('click', () => loadFinder());
    $('finder-back').addEventListener('click', backToFinder);
    list.addEventListener('click', event => {
        const button = event.target.closest('button[data-action]');
        if (button?.dataset.action === 'open-session') openSession(button.dataset.id);
        if (button?.dataset.action === 'finder-retry') loadFinder();
    });
    $('session-record').addEventListener('click', event => {
        const button = event.target.closest('button');
        if (button?.dataset.section) showSection(button.dataset.section);
        if (button?.dataset.action && button.dataset.action !== 'older') recordAction(button);
    });
    return { open() { if (!started) { started = true; void loadFinder(); } } };
}
