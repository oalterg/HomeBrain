/* HomeBrain dashboard.
   Values injected by the template live on window.HB (see dashboard.html). */

const HB = window.HB || { productName: 'HomeBrain' };

let currentLogSource = 'manager';
let rawLogData = '';          // raw text kept for client-side filtering

/* =====================================================================
   Dialogs — toast, confirm, prompt

   These replace window.alert / confirm / prompt, which blocked the page,
   could not be themed, and rendered as OS chrome.
   ===================================================================== */

function hbToast(message, kind) {
    let stack = document.querySelector('.toast-stack');
    if (!stack) {
        stack = document.createElement('div');
        stack.className = 'toast-stack';
        document.body.appendChild(stack);
    }
    const el = document.createElement('div');
    el.className = 'toast' + (kind ? ' toast-' + kind : '');
    el.innerHTML = `<div class="toast-body"></div>
                    <button class="toast-close" aria-label="Dismiss">&times;</button>`;
    el.querySelector('.toast-body').textContent = message;

    const dismiss = () => {
        if (!el.isConnected) return;
        el.classList.add('is-leaving');
        setTimeout(() => el.remove(), 180);
    };
    el.querySelector('.toast-close').onclick = dismiss;
    stack.appendChild(el);
    setTimeout(dismiss, kind === 'error' ? 9000 : 5000);
}

/* Shared modal shell. `build(body)` fills the content and returns a
   function producing the resolve value; null means "not valid yet". */
function hbModal({ title, danger, wide, confirmLabel, cancelLabel, build, focus }) {
    return new Promise(resolve => {
        const backdrop = document.createElement('div');
        backdrop.className = 'modal-backdrop';
        backdrop.innerHTML = `
            <div class="modal${danger ? ' modal-danger' : ''}${wide ? ' modal-wide' : ''}"
                 role="dialog" aria-modal="true">
                <h3></h3>
                <div class="modal-body"></div>
                <div class="modal-error"></div>
                <div class="modal-actions">
                    <button data-act="cancel"></button>
                    <button data-act="ok" class="${danger ? 'btn-danger' : 'btn-primary'}"></button>
                </div>
            </div>`;
        backdrop.querySelector('h3').textContent = title;
        backdrop.querySelector('[data-act="cancel"]').textContent = cancelLabel || 'Cancel';
        backdrop.querySelector('[data-act="ok"]').textContent = confirmLabel || 'Confirm';

        const body = backdrop.querySelector('.modal-body');
        const errEl = backdrop.querySelector('.modal-error');
        const getValue = build(body, () => submit());

        const close = value => {
            document.removeEventListener('keydown', onKey);
            backdrop.remove();
            resolve(value);
        };
        const submit = () => {
            const v = getValue(errEl);
            if (v !== null && v !== undefined) close(v);
        };
        const onKey = e => {
            if (e.key === 'Escape') close(null);
            if (e.key === 'Enter' && e.target.tagName !== 'TEXTAREA') { e.preventDefault(); submit(); }
        };

        backdrop.querySelector('[data-act="ok"]').onclick = submit;
        backdrop.querySelector('[data-act="cancel"]').onclick = () => close(null);
        backdrop.onclick = e => { if (e.target === backdrop) close(null); };
        document.addEventListener('keydown', onKey);
        document.body.appendChild(backdrop);

        const first = focus ? backdrop.querySelector(focus) : backdrop.querySelector('[data-act="ok"]');
        if (first) first.focus();
    });
}

/* Ask before doing something. `requireText` demands the user type an
   exact word — that used to be a second, separate prompt() dialog. */
async function hbConfirm({ title, body, detail, confirm, danger, requireText }) {
    const value = await hbModal({
        title,
        danger,
        confirmLabel: confirm || (danger ? 'Delete' : 'Continue'),
        focus: requireText ? 'input' : null,
        build: (root, submit) => {
            if (body) {
                const p = document.createElement('p');
                p.textContent = body;
                root.appendChild(p);
            }
            if (detail) {
                const p = document.createElement('p');
                p.className = 'modal-detail';
                p.textContent = detail;
                root.appendChild(p);
            }
            if (!requireText) return () => true;

            const label = document.createElement('label');
            label.innerHTML = `Type <code></code> to confirm`;
            label.querySelector('code').textContent = requireText;
            const input = document.createElement('input');
            input.type = 'text';
            input.autocomplete = 'off';
            input.placeholder = requireText;
            input.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); submit(); } });
            root.append(label, input);

            return errEl => {
                if (input.value.trim() === requireText) return true;
                errEl.textContent = `Type ${requireText} exactly to continue.`;
                input.focus();
                return null;
            };
        },
    });
    return value === true;
}

/* Ask for a value. Resolves to the string, or null if cancelled. */
function hbPrompt({ title, body, image, label, value, type, confirm, allowEmpty }) {
    return hbModal({
        title,
        confirmLabel: confirm || 'Save',
        focus: 'input',
        build: (root, submit) => {
            if (body) {
                const p = document.createElement('p');
                p.textContent = body;
                root.appendChild(p);
            }
            if (image) {
                const img = document.createElement('img');
                img.src = image;
                img.alt = 'QR code';
                img.className = 'qr';
                root.appendChild(img);
            }
            if (label) {
                const l = document.createElement('label');
                l.textContent = label;
                root.appendChild(l);
            }
            const input = document.createElement('input');
            input.type = type || 'text';
            input.value = value || '';
            input.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); submit(); } });
            root.appendChild(input);

            return errEl => {
                const v = input.value.trim();
                if (!v && !allowEmpty) {
                    errEl.textContent = 'This field is required.';
                    input.focus();
                    return null;
                }
                return v;
            };
        },
    });
}

/* =====================================================================
   Status helpers
   ===================================================================== */

const STATUS_LABELS = {
    running: 'Running', healthy: 'Healthy', active: 'Active', connected: 'Connected',
    enabled: 'Enabled', unlocked: 'Unlocked', installed: 'Installed', present: 'Present',
    stopped: 'Stopped', offline: 'Offline', disabled: 'Disabled', missing: 'Missing',
    starting: 'Starting', installing: 'Installing', unconfigured: 'Not configured', unknown: 'Unknown',
    not_installed: 'Not installed', failed: 'Failed', locked: 'Locked', deactivated: 'Deactivated',
};

const GOOD = ['running', 'healthy', 'active', 'connected', 'enabled', 'unlocked', 'installed', 'present', 'created'];
const BAD = ['stopped', 'offline', 'disabled', 'missing', 'error', 'failed'];
const PENDING = ['starting', 'installing', 'unconfigured', 'pending'];
const NEUTRAL = ['deactivated'];

function statusClass(raw) {
    if (GOOD.includes(raw)) return 'running';
    if (BAD.includes(raw)) return 'stopped';
    if (PENDING.includes(raw)) return 'starting';
    if (NEUTRAL.includes(raw)) return 'deactivated';
    return 'unknown';
}

function humanise(raw) {
    if (!raw) return 'Unknown';
    return STATUS_LABELS[raw] || (raw.charAt(0).toUpperCase() + raw.slice(1).replace(/_/g, ' '));
}

/* The single primitive every badge goes through. Also clears the
   skeleton classes, which used to be repeated at seven call sites. */
function applyStatus(el, cls, label) {
    if (!el) return;
    el.className = 'status-badge status-' + cls;
    el.textContent = label;
}

function setStatus(el, raw, label) {
    applyStatus(el, statusClass(raw), label || humanise(raw));
}

function fillText(id, text) {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.remove('skeleton', 'sk-mid', 'sk-wide', 'sk-small', 'sk-block');
    el.textContent = text;
}

/* Meter: reading above the bar, fill turns red past the threshold. */
function setMeter(barId, textId, percent, text) {
    const bar = document.getElementById(barId);
    const txt = document.getElementById(textId);
    if (bar) {
        bar.style.width = percent + '%';
        bar.classList.toggle('is-high', percent > 85);
    }
    if (txt) txt.textContent = text;
}

function escapeHtml(text) {
    return text
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

/* True when `host` looks like a LAN-only hostname the box should be
   directly reachable on (loopback, RFC1918, mDNS .local). */
function isLanHostname(host) {
    if (!host) return true;
    host = host.toLowerCase();
    if (host === 'localhost' || host === '127.0.0.1' || host === '[::1]') return true;
    if (host.endsWith('.local')) return true;
    if (/^10\./.test(host)) return true;
    if (/^192\.168\./.test(host)) return true;
    if (/^172\.(1[6-9]|2[0-9]|3[01])\./.test(host)) return true;
    return false;
}

// --- Global error capture (client-side logging) ---
window.onerror = function (msg, url, line) {
    fetch('/api/logs/client', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ level: 'ERROR', message: `JS Error: ${msg} (${url}:${line})` }),
    }).catch(e => console.warn('Failed to ship log', e));
};

/* =====================================================================
   Boot & tabs
   ===================================================================== */

async function init() {
    const hourSel = document.getElementById('bk-hour');
    if (hourSel) {
        for (let i = 0; i < 24; i++) {
            const opt = document.createElement('option');
            opt.value = i;
            opt.innerText = i.toString().padStart(2, '0') + ':00';
            hourSel.appendChild(opt);
        }
    }

    document.querySelectorAll('.tab-btn[data-tab]').forEach(btn => {
        btn.addEventListener('click', () => openTab(btn.dataset.tab));
    });

    try {
        // Parallel fetch for speed. loadSystemConfig drives the AI status
        // badges in the Status tab, so fetching it at init means those rows
        // populate immediately instead of staying skeleton until someone
        // opens the Settings tab.
        await Promise.all([fetchStatus(), loadSystemConfig(), pollTask(), refreshMedia(), fetchVaultStatus(),
            vaultDocsRefresh(), vaultMcpRefresh(), connRefresh(), channelRefresh(),
            loadRecoveryStatus(), loadActivation(), loadNighttime()]);
    } catch (err) {
        console.error('Initial fetch failed:', err);
    }

    fetchHealth();
    startPolling();
}

/* One scheduler instead of nine independent setIntervals, and it stops
   while the tab is in the background — the box was being polled every
   two seconds by every open dashboard whether or not anyone was looking. */
const POLLERS = [
    [fetchHealth, 300000],       // health.json only refreshes every 30 min
    [fetchStatus, 5000],
    [loadSystemConfig, 10000],   // AI state doesn't churn
    [pollTask, 2000],
    [refreshMedia, 2000],
    [fetchVaultStatus, 10000],
    [vaultDocsRefresh, 30000],
    [vaultMcpRefresh, 30000],
    [connRefresh, 15000],
    [channelRefresh, 15000],
    [loadActivation, 60000],
    [loadNighttime, 30000],
    [pollLogsIfVisible, 3000],
    [pollOffsiteStatusIfVisible, 15000],
];
let pollTimers = [];

function startPolling() {
    stopPolling();
    pollTimers = POLLERS.map(([fn, ms]) => setInterval(fn, ms));
}
function stopPolling() {
    pollTimers.forEach(clearInterval);
    pollTimers = [];
}
document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
        stopPolling();
    } else {
        startPolling();
        fetchStatus();
        pollTask();
    }
});

function pollLogsIfVisible() {
    const logsTab = document.getElementById('logs');
    if (logsTab && logsTab.classList.contains('active')) pollLogs();
}

function openTab(id) {
    document.querySelectorAll('.tab-content').forEach(d => d.classList.remove('active'));
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === id));
    const panel = document.getElementById(id);
    if (panel) panel.classList.add('active');

    if (id === 'backup') {
        loadDrives();
        loadBackups();
        loadBackupConfig();
        loadOffsiteConfig();
        loadOffsiteStatus();
        loadReplicaStatus();
        loadDiskStats();
        loadSystemStorage();
        loadNcStorage();
        loadOpenClawBackupStatus();
    }
    if (id === 'logs') pollLogs();
    if (id === 'connectivity') {
        loadMesh();
        loadFtpUsers();
        populateFtpNcUserSelect();
        loadNetworkStatus();
    }
    if (id === 'household') loadHousehold();
    if (id === 'ai') {
        loadSystemConfig();
        loadModelsOnDisk();
        connRefresh();
        vaultMcpRefresh();
        channelRefresh();
    }
    if (id === 'settings') {
        loadSystemConfig();
        briefingSettings();
        loadNighttime();
        loadSerialDevices();
    }
}

/* Jump to a card in another tab and pulse it. */
function goTo(tab, cardId) {
    openTab(tab);
    const card = document.getElementById(cardId);
    if (!card) return;
    card.scrollIntoView({ behavior: 'smooth', block: 'center' });
    card.classList.remove('flash-highlight');
    void card.offsetWidth;                 // restart the animation if re-clicked
    card.classList.add('flash-highlight');
    setTimeout(() => card.classList.remove('flash-highlight'), 2200);
    return false;
}

/* =====================================================================
   Status tab
   ===================================================================== */

async function fetchHealth() {
    try {
        const res = await fetch('/api/health', { credentials: 'include' });
        if (!res.ok) return;
        const h = await res.json();
        const el = document.getElementById('health-banner');
        if (!el) return;
        const issues = (h.checks || []).filter(c => c.level !== 'ok');
        const stale = h.overall === 'unknown' || h.stale;
        if (!stale && (!issues.length || h.overall === 'ok')) {
            el.style.display = 'none';
            return;
        }
        el.classList.remove('notice-warning', 'notice-danger');
        if (h.overall === 'crit') el.classList.add('notice-danger');
        else if (stale || h.overall === 'warn') el.classList.add('notice-warning');
        const heading = stale ? 'Health report is stale' :
            (h.overall === 'info' ? 'Good to know' : 'Needs attention');
        const items = [];
        if (stale) {
            items.push('The checker has not run recently. This box may be fine; the report is too old to trust.');
        }
        items.push(...issues.map(c => c.summary));
        const reboot = issues.some(c => c.id === 'reboot');
        let html = `<strong>${heading}</strong><ul>` +
            items.map(t => `<li>${escapeHtml(t)}</li>`).join('') + '</ul>';
        if (reboot) {
            html += '<p><button type="button" onclick="rebootBox()">Restart now</button></p>';
        }
        el.innerHTML = html;
        el.style.display = 'block';
    } catch (e) { /* non-fatal — banner just stays hidden */ }
}

async function fetchStatus() {
    try {
        const res = await fetch('/api/status', { credentials: 'include' });
        if (!res.ok) {
            if (res.status === 401 && !document.hidden) location.reload();
            return;
        }
        const data = await res.json();

        const map = { nc: 'nextcloud', ha: 'homeassistant', db: 'db', vault: 'vaultwarden' };
        Object.keys(map).forEach(k => setStatus(document.getElementById('st-' + k), data[map[k]]));

        const maint = document.getElementById('st-maint');
        if (maint) setStatus(maint, data.maintenance_mode === 'on' ? 'enabled' : 'disabled',
            data.maintenance_mode === 'on' ? 'On' : 'Off');

        if (data.cpu_load !== undefined) fillText('sys-cpu', data.cpu_load + '%');
        if (data.cpu_temp !== undefined) fillText('sys-cpu-temp', data.cpu_temp + '°C');

        if (data.ram_percent !== undefined) {
            setMeter('ram-bar', 'ram-text', data.ram_percent, `${data.ram_text} · ${data.ram_percent}%`);
        }
        if (data.root_percent !== undefined) {
            setMeter('root-bar', 'root-text', data.root_percent,
                `${data.root_percent}% used · ${data.root_free_gb} GB free`);
        }
        if (data.gpu && data.gpu.available) {
            const g = data.gpu;
            // A missing reading is a dash. Leaving the skeleton up reads as a load that never finishes.
            fillText('gpu-util', g.util_percent != null ? g.util_percent + '%' : '—');
            fillText('gpu-temp', g.temp_c != null ? g.temp_c + '°C' : '—');
            if (g.memory_label) fillText('gpu-mem-label', g.memory_label);
            if (g.vram_percent != null) {
                setMeter('gpu-vram-bar', 'gpu-vram-text', g.vram_percent,
                    `${g.vram_used_gb} / ${g.vram_total_gb} GB`);
            } else {
                setMeter('gpu-vram-bar', 'gpu-vram-text', 0, '—');
            }
        }
    } catch (e) { /* transient — next poll retries */ }
}

async function pollTask() {
    try {
        const res = await fetch('/api/task_status', { credentials: 'include' });
        if (!res.ok) return;
        const data = await res.json();
        const banner = document.getElementById('global-status');
        if (!banner) return;

        const making = window._mediaRunning && (window._mediaRunning.picture ? 'picture' : (window._mediaRunning.video ? 'video' : ''));
        if (making) {
            banner.innerText = MEDIA[making].banner;
            banner.dataset.state = 'busy';
        } else if (data.backup_running) {
            // A scheduled backup never claims the task slot, so status stays
            // idle. This has to win over the idle branch below, or the banner
            // keeps saying "System Active".
            banner.innerText = data.message || 'Backup in progress...';
            banner.dataset.state = 'busy';
        } else if (data.status === 'idle') {
            banner.innerText = 'System Active';
            banner.removeAttribute('data-state');
        } else if (data.status === 'running') {
            banner.innerText = data.message;
            banner.dataset.state = 'busy';
        } else if (data.status === 'error') {
            banner.innerText = 'Error: ' + data.message;
            banner.dataset.state = 'error';
        } else {
            banner.innerText = data.message;
            banner.removeAttribute('data-state');
        }
    } catch (e) { /* transient */ }
}

/* =====================================================================
   Agent integrations
   ===================================================================== */

function openDetails(id, focusId) {
    const el = document.getElementById(id);
    if (!el) return;
    if (el.tagName === 'DETAILS') el.open = true;
    else el.hidden = false;
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    if (focusId) {
        setTimeout(() => {
            const f = document.getElementById(focusId);
            if (f) f.focus();
        }, 350);
    }
}

function closeForm(id) {
    const el = document.getElementById(id);
    if (!el) return;
    if (el.tagName === 'DETAILS') el.open = false;
    else el.hidden = true;
    const hint = document.getElementById('ha-local-hint');
    if (id === 'details-ha' && hint) hint.style.display = 'none';
}

// ── Channel linking ─────────────────────────────────────────────
const CHANNEL_LABELS = {
    telegram: { name: 'Telegram', sub: 'Bot via @BotFather' },
    email:    { name: 'Email',    sub: 'Owner mail to the agent mailbox' },
};

async function channelRefresh() {
    try {
        const r = await fetch('/api/channels/status', { credentials: 'include' });
        if (!r.ok) return;
        const d = await r.json();
        const rows = document.getElementById('channel-rows');
        if (!rows) return;
        rows.innerHTML = '';
        for (const ch of (d.channels || [])) {
            const meta = CHANNEL_LABELS[ch.key] || { name: ch.key, sub: '' };
            let sub = meta.sub;
            let badge;
            if (ch.key === 'telegram' && ch.enabled && !ch.paired) {
                badge = '<span class="status-badge status-unknown">Pairing required</span>';
                sub = 'Bot linked. Message it in Telegram, then approve the pairing code here.';
            } else if (ch.key === 'email' || ch.key === 'telegram' ? ch.ready : ch.enabled)
                badge = '<span class="status-badge status-running">Active</span>';
            else if (ch.configured) badge = '<span class="status-badge status-unknown">Configured</span>';
            else badge = '<span class="status-badge status-stopped">Not linked</span>';

            const buttons = [];
            if (ch.key === 'telegram') {
                if (!ch.configured) {
                    buttons.push(`<button class="btn-primary" onclick="openDetails('details-telegram','tg-token')">Link&hellip;</button>`);
                } else {
                    if (ch.paired) sub = 'Paired with you. Connect other people in Household.';
                    else buttons.push(`<button class="btn-primary" onclick="openDetails('details-telegram-pair','tg-pair-code')">Pair&hellip;</button>`);
                    buttons.push(`<button onclick="channelRemove('telegram')">Unlink</button>`);
                }
            }
            if (ch.key === 'email') {
                window._emailChannel = ch;
                const to = (ch.to_addresses || []).join(', ') || 'no agent mailbox';
                sub = ch.ready ? `To ${to}` : meta.sub;
                if (!ch.configured) {
                    buttons.push(`<button disabled title="Connect an agent mailbox under Agent Integrations first">Enable&hellip;</button>`);
                } else if (ch.enabled) {
                    buttons.push(`<button onclick="channelEmailSave(false)">Disable</button>`);
                    buttons.push(`<button onclick="openEmailChannelForm()">From&hellip;</button>`);
                } else {
                    buttons.push(`<button class="btn-primary" onclick="openEmailChannelForm()">Enable&hellip;</button>`);
                }
            }
            const extra = (ch.key === 'email' && ch.block_reason && !ch.ready)
                ? `<span class="row-meta">${ch.block_reason}</span>`
                : '';
            rows.insertAdjacentHTML('beforeend',
                `<div class="row-item">
                   <div class="row-main">
                     <strong>${meta.name}</strong>
                     <span class="row-meta">${sub}</span>
                     ${extra}
                   </div>
                   <div class="row-actions">${badge}${buttons.join('')}</div>
                 </div>`);
        }
    } catch (e) { console.warn('channelRefresh failed', e); }
}

async function channelTelegramAdd() {
    const token = document.getElementById('tg-token').value.trim();
    if (!token) return;
    const msg = document.getElementById('channel-msg');
    msg.innerText = 'Validating token...';
    try {
        const r = await fetch('/api/channels/telegram/add', {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ token }),
        });
        const d = await r.json();
        if (r.ok) {
            msg.innerText = `Bot linked: @${d.bot_username || 'bot'}. Send it a message in Telegram, then enter its pairing code below.`;
            closeForm('details-telegram');
            document.getElementById('tg-token').value = '';
            openDetails('details-telegram-pair', 'tg-pair-code');
        } else {
            msg.innerText = d.error || 'Failed';
        }
    } catch (e) { msg.innerText = 'Error: ' + e; }
    channelRefresh();
}

async function channelTelegramPair() {
    const code = document.getElementById('tg-pair-code').value.trim();
    if (!code) return;
    const msg = document.getElementById('channel-msg');
    msg.innerText = 'Approving pairing...';
    try {
        const r = await fetch('/api/channels/telegram/pair', {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ code }),
        });
        const d = await r.json();
        if (r.ok) {
            msg.innerText = 'Paired! You can now chat with your agent on Telegram. Connect other people in Household.';
            closeForm('details-telegram-pair');
            document.getElementById('tg-pair-code').value = '';
            loadActivation();
        } else {
            msg.innerText = d.error || 'Pairing failed';
        }
    } catch (e) { msg.innerText = 'Error: ' + e; }
    channelRefresh();
}

function openEmailChannelForm() {
    const ch = window._emailChannel || {};
    const toEl = document.getElementById('em-ch-to');
    const fromEl = document.getElementById('em-ch-from');
    if (toEl) {
        const to = (ch.to_addresses || []).join(', ');
        toEl.innerText = to ? `Agent mailbox: ${to}` : 'No agent mailbox flagged.';
    }
    if (fromEl) fromEl.value = (ch.allow_from || []).join(', ');
    openDetails('details-email-channel', 'em-ch-from');
}

async function channelEmailSave(enabled) {
    const msg = document.getElementById('channel-msg');
    const body = { enabled };
    if (enabled) {
        const fromEl = document.getElementById('em-ch-from');
        body.allow_from = (fromEl && fromEl.value || '').split(/[,;]/).map(s => s.trim()).filter(Boolean);
    }
    try {
        const r = await fetch('/api/channels/email', {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const d = await r.json();
        if (r.ok) {
            msg.innerText = enabled ? 'Email prompts enabled.' : 'Email prompts disabled.';
            closeForm('details-email-channel');
        } else {
            msg.innerText = d.error || 'Failed';
        }
    } catch (e) { msg.innerText = 'Error: ' + e; }
    channelRefresh();
}

async function channelRemove(key) {
    const name = (CHANNEL_LABELS[key] || {}).name || key;
    if (!await hbConfirm({
        title: `Unlink ${name}?`,
        body: 'The agent will stop responding on this channel until you link it again.',
        confirm: 'Unlink', danger: true,
    })) return;
    const msg = document.getElementById('channel-msg');
    msg.innerText = 'Removing...';
    try {
        await fetch(`/api/channels/${key}/remove`, { method: 'POST', credentials: 'include' });
        msg.innerText = 'Removed. Restarting agent...';
    } catch (e) { msg.innerText = 'Error: ' + e; }
    channelRefresh();
}

// ── Integrations ─────────────────────────────────────────────────
const CONN_LABELS = {
    self:          { name: 'Self-tools',     sub: 'Backups, status, restart' },
    homeassistant: { name: 'Home Assistant', sub: 'Lights, scenes, automations' },
    nextcloud:     { name: 'Nextcloud',      sub: 'Files, notes, calendar' },
    vault:         { name: 'Vault',          sub: 'Passwords (read + create)' },
    email:         { name: 'Email',          sub: 'Agent mailbox and optional owner inboxes' },
};

async function connRefresh() {
    try {
        const r = await fetch('/api/integrations/status', { credentials: 'include' });
        if (!r.ok) return;
        const d = await r.json();
        const items = (d.integrations || []).filter(x => x.key !== 'self');
        const selfItem = (d.integrations || []).find(x => x.key === 'self');
        const emailItem = items.find(x => x.key === 'email');
        if (emailItem) ownerEmailRender(emailItem);

        const summary = document.getElementById('sys-integrations-status');
        if (summary) {
            const wired = items.filter(x => x.wired).length;
            const total = items.length;
            const missing = items.filter(x => !x.wired).map(x => (CONN_LABELS[x.key] || {}).name || x.key);
            applyStatus(summary, wired === total && total > 0 ? 'running' : 'unknown',
                `${wired} of ${total} connected`);
            summary.title = missing.length ? `Not connected: ${missing.join(', ')}` : 'All integrations connected';
        }

        const note = document.getElementById('conn-self-note');
        if (note && selfItem) {
            note.innerText = selfItem.wired
                ? 'Your agent can also call HomeBrain itself (backups, status, restart).'
                : '';
        }

        const rows = document.getElementById('conn-rows');
        if (!rows) return;
        rows.innerHTML = '';
        for (const it of items) {
            const meta = CONN_LABELS[it.key] || { name: it.key, sub: '' };
            const badge = it.wired
                ? '<span class="status-badge status-running" title="Agent can use this">Connected</span>'
                : (it.configured
                    ? '<span class="status-badge status-unknown" title="Saved but not yet picked up by the agent — Re-sync under Troubleshoot">Pending sync</span>'
                    : '<span class="status-badge status-stopped" title="Not set up yet">Not connected</span>');

            let extras = '';
            // Multi-account integrations surface a per-account list under the
            // row title with a small remove button.
            if (it.key === 'email') {
                const box = document.getElementById('em-agent-mailbox');
                if (box) box.checked = !(it.accounts || []).some(a => a.agent_mailbox);
                if ((it.accounts || []).length) {
                    extras = renderEmailAccountList(it.accounts, !!it.prompting_enabled);
                }
            }
            if (it.key === 'homeassistant' && (it.accounts || []).length) {
                extras = renderAccountList(it.accounts.map(a => ({ name: a.name, sub: a.base_url })), 'homeassistant');
            }
            if (it.key === 'nextcloud' && (it.accounts || []).length) {
                extras = renderAccountList(it.accounts.map(a => ({
                    name: a.name, sub: `${a.user || ''} @ ${a.base_url || ''}` })), 'nextcloud');
            }
            if (it.key === 'vault' && it.unlocked) {
                extras = '<span class="hint" style="color:var(--accent);">Unlocked</span>';
            }

            const buttons = [];
            if (it.key === 'nextcloud') {
                // Match against is_local, not name — accounts created via the
                // picker are named after the username, not the legacy 'homebrain'.
                const haveAnyLocal = (it.accounts || []).some(a => a.is_local);
                const localLabel = haveAnyLocal ? 'Add another HomeBrain user…' : 'Add HomeBrain user…';
                buttons.push(`<button class="${haveAnyLocal ? '' : 'btn-primary'}" onclick="connNcAddLocal()" title="Mint an app password against this HomeBrain&rsquo;s Nextcloud for any local user">${localLabel}</button>`);
                buttons.push(`<button onclick="openDetails('details-nc','nc-name')">Add external NC…</button>`);
            }
            if (it.key === 'homeassistant') {
                const hasLocal = (it.accounts || []).some(a => a.name === 'home');
                if (!hasLocal) {
                    buttons.push(`<button onclick="connHaAddLocal()" title="Pre-fill with the HomeBrain-shipped Home Assistant; you only paste the token">Add HomeBrain HA</button>`);
                }
                const cta = (it.accounts || []).length > 0 ? '' : 'btn-primary';
                buttons.push(`<button class="${cta}" onclick="openDetails('details-ha','ha-name')">Add external HA…</button>`);
            }
            if (it.key === 'email') {
                window._emailStatus = it;
                if (!(it.accounts || []).some(a => a.agent_mailbox)) {
                    const waiting = (it.pending_address || {}).address;
                    buttons.push(`<button class="btn-primary" onclick="openEmailCreate()">${waiting ? 'Enter code…' : 'Get an address…'}</button>`);
                }
                buttons.push(`<button onclick="openEmailGmail()">Connect your Gmail…</button>`);
                buttons.push(`<button onclick="openDetails('details-email','em-name')">Add account…</button>`);
            }
            if (it.key === 'vault') {
                if (!it.wired) buttons.push(`<button class="btn-primary" onclick="openDetails('vault-mcp')">Configure…</button>`);
                else if (!it.unlocked) buttons.push(`<button class="btn-primary" onclick="openDetails('vault-mcp','vault-mcp-pw')">Unlock…</button>`);
                else buttons.push(`<button onclick="vaultMcpLock()">Lock</button>`);
            }
            if (it.configured) buttons.push(`<button onclick="connTest('${it.key}')">Test</button>`);

            rows.insertAdjacentHTML('beforeend',
                `<div class="row-item" title="MCP server: ${it.mcp_name}">
                   <div class="row-main">
                     <strong>${meta.name}</strong>
                     <span class="row-meta">${meta.sub}</span>
                     ${extras}
                   </div>
                   <div class="row-actions">${badge}${buttons.join('')}</div>
                 </div>`);
        }

        const sd = (d.integrations || []).find(x => x.key === 'email');
        const cb = document.getElementById('em-send-direct');
        if (cb && sd) cb.checked = !!sd.send_direct_enabled;
    } catch (e) { console.warn('connRefresh failed', e); }
}

function ownerEmailRender(em) {
    const input = document.getElementById('owner-email');
    const senderEl = document.getElementById('owner-email-sender');
    if (input && document.activeElement !== input && input.dataset.saved !== (em.owner_email || '')) {
        input.value = em.owner_email || '';
        input.dataset.saved = em.owner_email || '';
    }
    if (senderEl) {
        senderEl.classList.remove('skeleton', 'sk-wide');
        const s = em.system_sender;
        senderEl.innerText = s
            ? `${s.user}${s.agent_mailbox ? ' (agent mailbox)' : ''}`
            : 'No connected email account. Add one under AI → Agent Integrations → Email.';
    }
}

async function ownerEmailSave() {
    const input = document.getElementById('owner-email');
    const msg = document.getElementById('owner-email-msg');
    const owner_email = input.value.trim();
    msg.innerText = 'Saving…';
    try {
        const r = await fetch('/api/integrations/email/owner', {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ owner_email }),
        });
        const d = await r.json().catch(() => ({}));
        if (!r.ok) { msg.innerText = d.error || 'Save failed'; return; }
        input.dataset.saved = d.owner_email || '';
        const parts = [];
        if (!d.owner_email) parts.push('Cleared. Nextcloud no longer sends mail.');
        else if (!d.sender) parts.push('Saved. Nothing can send until you connect an email account.');
        else if (d.test_error) parts.push(`Saved, but the test email failed: ${d.test_error}`);
        else parts.push(`Saved. Test email sent to ${d.owner_email} from ${d.sender}.`);
        if (d.nextcloud_error) parts.push(`Nextcloud not updated: ${d.nextcloud_error}`);
        msg.innerText = parts.join(' ');
    } catch (e) { msg.innerText = 'Error: ' + e; }
    connRefresh();
}

async function connReconcile() {
    const msg = document.getElementById('conn-msg');
    msg.innerText = 'Applying...';
    try {
        const r = await fetch('/api/integrations/reconcile', { method: 'POST', credentials: 'include' });
        const d = await r.json();
        msg.innerText = r.ok ? 'Applied. Agent restarted.' : ('Failed: ' + (d.error || ''));
    } catch (e) { msg.innerText = 'Apply failed: ' + e; }
    connRefresh();
}

/* Inline per-account list under an integration row. `kind` selects the
   remove endpoint (email | homeassistant | nextcloud). */
function renderEmailAccountList(accounts, promptingEnabled) {
    if (!accounts || !accounts.length) return '';
    const agentCount = accounts.filter(a => a.agent_mailbox).length;
    const items = accounts.map(a => {
        const sub = a.user ? ` <span class="faint">— ${a.user}</span>` : '';
        const role = a.agent_mailbox ? 'Agent mailbox' : 'Owner inbox';
        const next = !a.agent_mailbox;
        const esc = (a.name || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'");
        return `<span class="acct-chip">
                  <strong>${a.name}</strong>${sub}
                  <button type="button" class="acct-role"
                          onclick="connEmailAgentMailbox('${esc}', ${next}, ${agentCount}, ${!!promptingEnabled})"
                          title="Click to switch role">${role}</button>
                  <button onclick="connAccountRemove('email','${esc}')"
                          title="Remove account" aria-label="Remove account">&times;</button>
                </span>`;
    }).join('');
    return `<div class="acct-list">${items}</div>`;
}

async function connEmailAgentMailbox(name, next, agentCount, promptingEnabled) {
    if (next && agentCount >= 1) {
        if (!await hbConfirm({
            title: 'Another agent mailbox?',
            body: 'The agent will treat this as another of its own addresses, not yours.',
            confirm: 'Make agent mailbox',
        })) return;
    }
    if (!next && agentCount <= 1 && promptingEnabled) {
        if (!await hbConfirm({
            title: 'Clear the last agent mailbox?',
            body: 'Email prompts will stop until an agent mailbox is set.',
            confirm: 'Make owner inbox', danger: true,
        })) return;
    }
    const r = await fetch('/api/integrations/email/agent-mailbox', {
        method: 'POST', credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, agent_mailbox: next }),
    });
    const d = await r.json().catch(() => ({}));
    document.getElementById('conn-msg').innerText = r.ok
        ? (next ? `“${name}” is the agent mailbox.` : `“${name}” is an owner inbox.`)
        : (d.error || 'Update failed');
    connRefresh();
    channelRefresh();
}

function renderAccountList(accounts, kind) {
    if (!accounts || !accounts.length) return '';
    const items = accounts.map(a => {
        const sub = a.sub ? ` <span class="faint">— ${a.sub}</span>` : '';
        return `<span class="acct-chip">
                  <strong>${a.name}</strong>${sub}
                  <button onclick="connAccountRemove('${kind}','${a.name.replace(/'/g, "\\'")}')"
                          title="Remove account" aria-label="Remove account">&times;</button>
                </span>`;
    }).join('');
    return `<div class="acct-list">${items}</div>`;
}

async function connAccountRemove(kind, name) {
    if (!await hbConfirm({
        title: 'Remove account?',
        body: `The agent will lose access to the ${kind} account "${name}".`,
        confirm: 'Remove', danger: true,
    })) return;
    const path = kind === 'email' ? 'email/remove'
        : kind === 'homeassistant' ? 'homeassistant/remove'
        : 'nextcloud/remove';
    const r = await fetch(`/api/integrations/${path}`, {
        method: 'POST', credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name }),
    });
    const d = await r.json().catch(() => ({}));
    document.getElementById('conn-msg').innerText = r.ok ? `Removed ${kind} account "${name}".` : (d.error || 'Remove failed');
    connRefresh();
    if (kind === 'email') channelRefresh();
}

async function connHaAdd() {
    const body = {
        name: document.getElementById('ha-name').value.trim(),
        base_url: document.getElementById('ha-base-url').value.trim(),
        token: document.getElementById('ha-token-input').value.trim(),
    };
    if (!body.name || !body.base_url || !body.token) {
        hbToast('Label, base URL, and token are all required.', 'error');
        return;
    }
    const r = await fetch('/api/integrations/homeassistant/add', {
        method: 'POST', credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    const d = await r.json();
    document.getElementById('conn-msg').innerText = r.ok ? `Home Assistant account "${body.name}" added.` : (d.error || 'Add failed');
    if (r.ok) {
        ['ha-name', 'ha-base-url', 'ha-token-input'].forEach(id => document.getElementById(id).value = '');
        closeForm('details-ha');
    }
    connRefresh();
}

async function connNcAdd() {
    const body = {
        name: document.getElementById('nc-name').value.trim(),
        base_url: document.getElementById('nc-base-url').value.trim(),
        user: document.getElementById('nc-user').value.trim(),
        token: document.getElementById('nc-token').value,
    };
    if (!body.name || !body.base_url || !body.user || !body.token) {
        hbToast('Label, base URL, user, and app password are all required.', 'error');
        return;
    }
    const r = await fetch('/api/integrations/nextcloud/add', {
        method: 'POST', credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    const d = await r.json();
    document.getElementById('conn-msg').innerText = r.ok ? `Nextcloud account "${body.name}" added.` : (d.error || 'Add failed');
    if (r.ok) {
        ['nc-name', 'nc-base-url', 'nc-user', 'nc-token'].forEach(id => document.getElementById(id).value = '');
        closeForm('details-nc');
    }
    connRefresh();
}

function connHaAddLocal() {
    // No backend equivalent of NC's occ user:add-app-password — HA tokens are
    // user-scoped and require the HA UI. Best we can do is pre-fill the form
    // so the user only pastes the token.
    document.getElementById('ha-name').value = 'home';
    document.getElementById('ha-base-url').value = 'http://127.0.0.1:8123';
    const hint = document.getElementById('ha-local-hint');
    if (hint) {
        const tokenUrl = `https://${HB.names.homeassistant.home}/profile/security`;
        hint.innerHTML = `Open <a href="${tokenUrl}" target="_blank" rel="noopener">Home Assistant → Profile → Security</a>, create a long-lived access token, and paste it below.`;
        hint.style.display = 'block';
    }
    openDetails('details-ha', 'ha-token-input');
}

// Cache the local-users payload between renders so we can decide
// password-field auto-fill without round-tripping on each pick.
let _ncLocal = { admin_user: '', admin_password_stored: false, users: [] };

async function connNcAddLocal() {
    const msg = document.getElementById('conn-msg');
    const sel = document.getElementById('nc-local-user');
    sel.innerHTML = '<option>Loading…</option>';
    openDetails('details-nc-local');
    try {
        const r = await fetch('/api/integrations/nextcloud/local_users', { credentials: 'include' });
        const d = await r.json();
        if (!r.ok) {
            msg.innerText = d.error || 'Could not list local users';
            closeForm('details-nc-local');
            return;
        }
        _ncLocal = d;
        const remaining = (d.users || []).filter(u => !u.configured);
        if (!remaining.length) {
            msg.innerText = 'All local Nextcloud users are already added.';
            closeForm('details-nc-local');
            connRefresh();
            return;
        }
        sel.innerHTML = remaining.map(u => {
            const label = u.displayname && u.displayname !== u.id ? `${u.displayname} (${u.id})` : u.id;
            return `<option value="${u.id}">${label}</option>`;
        }).join('');
        connNcLocalUserPicked();
        document.getElementById('nc-local-pass').focus();
    } catch (e) {
        msg.innerText = 'Could not list local users: ' + e;
        closeForm('details-nc-local');
    }
}

function connNcLocalUserPicked() {
    // Selecting the admin user collapses to one click: we already have
    // admin's password in .env, so hide the password field and show a small
    // reassurance hint. Any other user gets the password input back.
    const sel = document.getElementById('nc-local-user');
    const wrap = document.getElementById('nc-local-pass-wrap');
    const pass = document.getElementById('nc-local-pass');
    const hint = document.getElementById('nc-local-hint');
    if (sel.value === _ncLocal.admin_user && _ncLocal.admin_password_stored) {
        wrap.style.display = 'none';
        pass.value = '';
        hint.innerText = 'Using stored admin password.';
    } else {
        wrap.style.display = '';
        hint.innerText = '';
    }
}

async function connNcAddLocalSubmit() {
    const sel = document.getElementById('nc-local-user');
    const pass = document.getElementById('nc-local-pass');
    const user = sel.value;
    if (!user) return;
    const isAdmin = user === _ncLocal.admin_user;
    const body = { user };
    if (!(isAdmin && _ncLocal.admin_password_stored)) {
        if (!pass.value) { pass.focus(); return; }
        body.password = pass.value;
    }
    const r = await fetch('/api/integrations/nextcloud/add_local', {
        method: 'POST', credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    const d = await r.json();
    document.getElementById('conn-msg').innerText = r.ok ? `HomeBrain user "${user}" added.` : (d.error || 'Add failed');
    if (r.ok) {
        pass.value = '';
        closeForm('details-nc-local');
    }
    connRefresh();
}

async function connTest(key) {
    const m = document.getElementById('conn-msg');
    m.innerText = `Testing ${key}...`;
    try {
        const r = await fetch(`/api/integrations/${key}/test`, { method: 'POST', credentials: 'include' });
        const d = await r.json();
        m.innerText = d.ok ? `${key}: ${d.tool_count} tools — ${(d.tools || []).join(', ')}`
                           : `${key}: ${d.error || 'failed'}`;
    } catch (e) { m.innerText = `${key}: ${e}`; }
}

async function connEmailAdd() {
    const body = {
        name: document.getElementById('em-name').value.trim(),
        user: document.getElementById('em-user').value.trim(),
        imap_host: document.getElementById('em-imap-host').value.trim(),
        imap_port: parseInt(document.getElementById('em-imap-port').value || '993', 10),
        smtp_host: document.getElementById('em-smtp-host').value.trim(),
        smtp_port: parseInt(document.getElementById('em-smtp-port').value || '587', 10),
        agent_mailbox: document.getElementById('em-agent-mailbox').checked,
        password: document.getElementById('em-pass').value,
    };
    const r = await fetch('/api/integrations/email/add', {
        method: 'POST', credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    const d = await r.json();
    document.getElementById('conn-msg').innerText = r.ok ? 'Email account added.' : (d.error || 'Add failed');
    if (r.ok) {
        ['em-name', 'em-user', 'em-imap-host', 'em-imap-port', 'em-smtp-host', 'em-smtp-port', 'em-pass']
            .forEach(id => document.getElementById(id).value = '');
        closeForm('details-email');
        channelRefresh();
    }
    connRefresh();
}

function emailCreateStage(waiting) {
    document.getElementById('em-create-start').hidden = waiting;
    document.getElementById('em-create-confirm').hidden = !waiting;
}

function openEmailCreate(created) {
    const em = window._emailStatus || {};
    const p = created || em.pending_address || {};
    document.getElementById('em-create-owner').value = p.owner_email || em.owner_email || '';
    document.getElementById('em-create-address').innerText = p.address || '';
    document.getElementById('em-create-code-label').innerText = `Code that AgentMail sent to ${p.owner_email || ''}`;
    emailCreateStage(!!p.address);
    openDetails('details-email-create', p.address ? 'em-create-code' : 'em-create-owner');
}

async function emailPost(btnId, busy, path, body) {
    const btn = document.getElementById(btnId);
    const label = btn.innerText;
    const msg = document.getElementById('conn-msg');
    btn.disabled = true;
    btn.innerText = busy;
    msg.innerText = '';
    try {
        const r = await fetch(path, {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const d = await r.json().catch(() => ({}));
        if (r.ok) return d;
        msg.innerText = d.error || 'Failed';
    } catch (e) {
        msg.innerText = 'Error: ' + e;
    } finally {
        btn.disabled = false;
        btn.innerText = label;
    }
    return null;
}

function openEmailGmail() {
    document.getElementById('em-gmail-send').checked = !!(window._emailStatus || {}).send_direct_enabled;
    openDetails('details-email-gmail', 'em-gmail-user');
}

async function connEmailGmail() {
    const user = document.getElementById('em-gmail-user');
    const pass = document.getElementById('em-gmail-pass');
    const send = document.getElementById('em-gmail-send').checked;
    const em = window._emailStatus || {};
    const address = user.value.trim();
    const d = await emailPost('em-gmail-btn', 'Connecting…', '/api/integrations/email/add', {
        name: (em.accounts || []).some(a => a.name === 'Gmail') ? address : 'Gmail',
        user: address, password: pass.value, agent_mailbox: false,
        imap_host: 'imap.gmail.com', imap_port: 993, smtp_host: 'smtp.gmail.com', smtp_port: 587,
    });
    if (d) {
        user.value = pass.value = '';
        closeForm('details-email-gmail');
        const set = send === !!em.send_direct_enabled || await emailPost('em-gmail-btn', 'Connecting…',
            '/api/integrations/email/send-direct-toggle', { enabled: send });
        if (set) {
            document.getElementById('conn-msg').innerText = `${address} is connected. `
                + (send ? 'Your agent can send mail from it.' : 'Your agent writes drafts there, and you send them.');
        }
        channelRefresh();
    }
    connRefresh();
}

async function connEmailCreate() {
    const d = await emailPost('em-create-btn', 'Creating…', '/api/integrations/email/create',
        { owner_email: document.getElementById('em-create-owner').value.trim() });
    if (d) openEmailCreate(d);
    connRefresh();
}

async function connEmailCreateConfirm() {
    const code = document.getElementById('em-create-code');
    const d = await emailPost('em-create-confirm-btn', 'Confirming…',
        '/api/integrations/email/create/confirm', { code: code.value });
    if (d) {
        code.value = '';
        closeForm('details-email-create');
        document.getElementById('conn-msg').innerText = d.test_error
            ? `${d.address} is connected, but the test email to you failed: ${d.test_error}`
            : `${d.address} is connected. A test email is on its way to ${d.owner_email}. Reply to it to give your agent a task.`;
        channelRefresh();
        loadActivation();
    }
    connRefresh();
}

async function connEmailSendDirect(enabled) {
    await fetch('/api/integrations/email/send-direct-toggle', {
        method: 'POST', credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
    });
    connRefresh();
}

/* =====================================================================
   Vault
   ===================================================================== */

async function fetchVaultStatus() {
    try {
        const r = await fetch('/api/vault/status', { credentials: 'include' });
        if (!r.ok) return;
        const v = await r.json();
        const stateEl = document.getElementById('vault-state');

        if (!v.enabled) {
            setStatus(stateEl, 'disabled');
            return;
        }
        setStatus(stateEl, v.container || 'stopped');
        fillText('vault-url', v.public_url || '(not set)');
        fillText('vault-users', v.users === null ? '—' : String(v.users));

        const signupsEl = document.getElementById('vault-signups');
        if (signupsEl) {
            applyStatus(signupsEl, v.signups_allowed ? 'starting' : 'running',
                v.signups_allowed ? 'Open' : 'Closed');
        }

        const openLink = document.getElementById('vault-open');
        const launchLink = document.getElementById('vault-launch');
        if (v.public_url) {
            if (openLink) openLink.href = v.public_url;
            if (launchLink) { launchLink.href = v.public_url; launchLink.style.display = ''; }
        }

        // First-run prompt: container running, no users yet, signups still open.
        const showBootstrap = v.users === 0 &&
            v.container && v.container !== 'stopped';
        const bootstrap = document.getElementById('vault-bootstrap');
        if (bootstrap) bootstrap.style.display = showBootstrap ? '' : 'none';
        // The vault settings live on Settings; this link on the Status tab is
        // the only prompt that first-time setup is still open.
        const setupLink = document.getElementById('vault-setup-link');
        if (setupLink) setupLink.style.display = showBootstrap ? '' : 'none';
    } catch (e) { /* silent */ }
}

async function vaultBootstrap() {
    const emailEl = document.getElementById('vault-bootstrap-email');
    const msg = document.getElementById('vault-bootstrap-msg');
    const email = (emailEl && emailEl.value || '').trim();
    if (!email) { if (msg) msg.innerText = 'Enter an email.'; return; }
    if (msg) msg.innerText = 'Inviting…';
    try {
        const r = await fetch('/api/vault/bootstrap', {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email }),
        });
        const data = await r.json();
        if (!r.ok) {
            if (msg) msg.innerText = 'Error: ' + (data.error || r.statusText);
            return;
        }
        if (msg) {
            msg.innerText = data.already_bootstrapped
                ? `Already bootstrapped (${data.users} user${data.users === 1 ? '' : 's'}).`
                : 'User invited. Open the vault URL above to set the master password.';
        }
        fetchVaultStatus();
    } catch (e) {
        if (msg) msg.innerText = 'Network error: ' + e.message;
    }
}

async function vaultMcpRefresh() {
    const cli = document.getElementById('vault-mcp-cli');
    if (!cli) return;
    const state = document.getElementById('vault-mcp-state');
    const wired = document.getElementById('vault-mcp-wired');
    const unlockRow = document.getElementById('vault-mcp-unlock-row');
    const lockRow = document.getElementById('vault-mcp-lock-row');
    const wireRow = document.getElementById('vault-mcp-wire-row');
    const wireBtn = document.getElementById('vault-mcp-wire-btn');
    const emailEl = document.getElementById('vault-mcp-email');
    try {
        const r = await fetch('/api/vault/mcp/status', { credentials: 'include' });
        if (!r.ok) return;
        const d = await r.json();
        setStatus(cli, d.bw_installed ? 'installed' : 'missing');
        setStatus(state, d.unlocked ? 'unlocked' : 'locked');
        if (!d.openclaw_available) applyStatus(wired, 'unknown', 'Agent missing');
        else applyStatus(wired, d.openclaw_wired ? 'running' : 'unknown', d.openclaw_wired ? 'Yes' : 'No');

        // Only surface the bw-cli line when it would matter (missing).
        const cliWrap = document.getElementById('vault-mcp-cli-wrap');
        if (cliWrap) cliWrap.style.display = d.bw_installed ? 'none' : 'inline';
        if (unlockRow) unlockRow.style.display = (!d.bw_installed || d.unlocked) ? 'none' : 'flex';
        if (lockRow) lockRow.style.display = d.unlocked ? 'flex' : 'none';
        if (wireRow) wireRow.style.display = d.openclaw_available && !d.openclaw_wired ? 'flex' : 'none';
        if (wireBtn) wireBtn.innerText = d.openclaw_wired ? 'Disable for agent' : 'Enable for agent';

        // Surface the email field only on first unlock (bw needs `login`).
        if (emailEl) {
            const showEmail = d.needs_login && !d.unlocked;
            emailEl.style.display = showEmail ? '' : 'none';
            if (showEmail && !emailEl.value && d.known_email) emailEl.value = d.known_email;
        }
    } catch (e) { /* silent */ }
}

async function vaultMcpWireToggle() {
    const msg = document.getElementById('vault-mcp-msg');
    const btn = document.getElementById('vault-mcp-wire-btn');
    const wiredEl = document.getElementById('vault-mcp-wired');
    const isWired = wiredEl && wiredEl.textContent.trim().toLowerCase() === 'yes';
    const url = isWired ? '/api/vault/mcp/unwire' : '/api/vault/mcp/wire-up';
    if (msg) msg.innerText = isWired ? 'Disabling…' : 'Enabling agent access…';
    if (btn) btn.disabled = true;
    try {
        const r = await fetch(url, { method: 'POST', credentials: 'include' });
        const d = await r.json();
        if (msg) {
            msg.innerText = !r.ok ? 'Error: ' + (d.error || r.statusText)
                : isWired ? 'Agent vault access disabled.'
                : 'Agent vault access enabled. Unlock to use it.';
        }
    } catch (e) {
        if (msg) msg.innerText = 'Network error: ' + e.message;
    } finally {
        if (btn) btn.disabled = false;
        vaultMcpRefresh();
    }
}

async function vaultMcpUnlock() {
    const pw = document.getElementById('vault-mcp-pw');
    const emailEl = document.getElementById('vault-mcp-email');
    const msg = document.getElementById('vault-mcp-msg');
    const v = (pw && pw.value) || '';
    if (!v) { if (msg) msg.innerText = 'Enter your vault master password.'; return; }
    const body = { master_password: v };
    if (emailEl && emailEl.style.display !== 'none' && emailEl.value.trim()) {
        body.email = emailEl.value.trim();
    }
    if (msg) msg.innerText = 'Unlocking…';
    try {
        const r = await fetch('/api/vault/mcp/unlock', {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const d = await r.json();
        if (pw) pw.value = '';
        if (!r.ok) {
            let txt = 'Error: ' + (d.error || r.statusText);
            if (d.detail) txt += ' — ' + d.detail;
            if (msg) msg.innerText = txt;
        } else {
            if (msg) msg.innerText = '';
            document.getElementById('conn-msg').innerText = 'Vault unlocked. The agent can search and create entries.';
            closeForm('vault-mcp');
        }
    } catch (e) {
        if (msg) msg.innerText = 'Network error: ' + e.message;
    } finally {
        vaultMcpRefresh();
    }
}

async function vaultMcpLock() {
    const msg = document.getElementById('vault-mcp-msg');
    try {
        await fetch('/api/vault/mcp/lock', { method: 'POST', credentials: 'include' });
        if (msg) msg.innerText = 'Session locked.';
    } catch (e) {
        if (msg) msg.innerText = 'Lock failed: ' + e.message;
    } finally {
        vaultMcpRefresh();
    }
}

async function vaultDocsRefresh() {
    try {
        const r = await fetch('/api/vault/docs/status', { credentials: 'include' });
        if (!r.ok) return;
        const d = await r.json();
        setStatus(document.getElementById('vault-docs-app'), d.e2ee_enabled ? 'enabled' : 'disabled');
        setStatus(document.getElementById('vault-docs-folder'), d.folder_exists ? 'created' : 'missing');
        const openEl = document.getElementById('vault-docs-open');
        if (openEl) {
            if (d.folder_url) { openEl.href = d.folder_url; openEl.style.display = ''; }
            else openEl.style.display = 'none';
        }
        const btnEl = document.getElementById('vault-docs-setup-btn');
        if (btnEl) btnEl.innerText = (d.e2ee_enabled && d.folder_exists) ? 'Re-run setup' : 'Set up encrypted folder';
    } catch (e) { /* silent */ }
}

async function vaultDocsSetup() {
    const msg = document.getElementById('vault-docs-msg');
    const btn = document.getElementById('vault-docs-setup-btn');
    if (msg) msg.innerText = 'Enabling E2EE app and creating folder…';
    if (btn) btn.disabled = true;
    try {
        const r = await fetch('/api/vault/docs/setup', { method: 'POST', credentials: 'include' });
        const d = await r.json();
        if (msg) {
            msg.innerText = r.ok
                ? 'Ready. Mark the folder as encrypted in your Nextcloud client to activate E2EE.'
                : 'Error: ' + (d.error || r.statusText);
        }
    } catch (e) {
        if (msg) msg.innerText = 'Network error: ' + e.message;
    } finally {
        if (btn) btn.disabled = false;
        vaultDocsRefresh();
    }
}

function vaultOpenAdmin(ev) {
    if (ev) ev.preventDefault();
    // Same-origin reverse-proxy through the manager — auth is handled
    // server-side, the admin token never reaches the browser.
    window.open('/admin/', '_blank', 'noopener');
}

/* --- Remote access over the owner's private network (src/mesh.py) --- */
let _meshTimer = null;
let _meshQr = '';

function meshMsg(text, isError) {
    const el = document.getElementById('mesh-msg');
    if (!el) return;
    el.textContent = text || '';
    el.style.color = isError ? 'var(--danger)' : '';
}

async function meshPost(path, body) {
    const res = await fetch(path, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {}),
    });
    if (res.status === 401) { location.reload(); return null; }
    const d = await res.json().catch(() => ({}));
    d._ok = res.ok;
    return d;
}

function meshRow(label, value) {
    return `<div class="stat-item"><span>${label}</span><span>${value}</span></div>`;
}

function meshLink(url) {
    const u = escapeHtml(url);
    return `<a href="${u}" target="_blank" rel="noopener">${u}</a>`;
}

async function loadMesh() {
    const body = document.getElementById('mesh-body');
    if (!body) return;
    if (_meshTimer) { clearTimeout(_meshTimer); _meshTimer = null; }
    let st;
    try {
        st = await (await fetch('/api/mesh/status', { credentials: 'include' })).json();
    } catch (e) {
        body.textContent = 'Remote access status unavailable.';
        return;
    }
    const chip = document.getElementById('mesh-chip');
    chip.innerHTML = '';
    const state = st.state;

    if (state === 'needs_login' && st.auth_url) {
        body.innerHTML =
            `<p class="small"><strong>Sign in to connect this box.</strong> Open the link on any device ` +
            `and sign in with your Tailscale account (free; Google or Apple sign-in works).</p>` +
            `<p class="mono small" style="overflow-wrap:anywhere;">${meshLink(st.auth_url)}</p>` +
            (_meshQr ? `<img src="${escapeHtml(_meshQr)}" alt="Sign-in QR code" width="160" height="160">` : '') +
            `<p class="small muted">Waiting for you to finish signing in…</p>`;
        _meshTimer = setTimeout(loadMesh, 4000);
        return;
    }
    if (state === 'needs_approval' || state === 'starting') {
        body.innerHTML = `<p class="small">${state === 'starting' ? 'Connecting…'
            : 'Signed in. This box is waiting for approval in your Tailscale admin console.'}</p>`;
        _meshTimer = setTimeout(loadMesh, 4000);
        return;
    }
    if (state !== 'running' && st.carried) {
        body.innerHTML =
            `<p class="small"><strong>The backup you restored carried this box's place on your private ` +
            `network.</strong> Resuming brings back the same name and addresses, and paired phones keep ` +
            `working. Only do this if the box the backup came from is gone or switched off for good: ` +
            `two boxes using one identity knock each other off the network.</p>` +
            `<div class="inline-row mt">` +
            `<button class="btn-primary" id="mesh-resume-btn" onclick="meshResume()">Resume as the same device</button>` +
            `<button id="mesh-connect-btn" onclick="meshConnect()">Connect as a new device</button></div>`;
        return;
    }
    if (state !== 'running') {
        body.innerHTML =
            `<p class="small">Not connected. You need a Tailscale account; the free plan is enough. ` +
            `This box joins as <code>homebrain</code>, and that name appears in a public certificate log.</p>` +
            `<button class="btn-primary" id="mesh-connect-btn" onclick="meshConnect()">Connect</button>`;
        return;
    }

    _meshQr = '';
    const name = escapeHtml(st.dns_name || '');
    const on = st.configured_name && st.configured_name === st.dns_name &&
        Object.values(HB.names).every(n => Object.hasOwn(st.published || {}, n.port));
    if (!on) {
        body.innerHTML =
            meshRow('This box', `<code>${name}</code>`) +
            `<p class="small mt">Connected, but remote access is not fully set up. Turning it on restarts Nextcloud, ` +
            `Home Assistant and Vault, and their away-from-home addresses become the ones under this name.</p>` +
            `<div class="inline-row mt">` +
            `<button class="btn-primary" onclick="meshPublish(true)">Turn on remote access</button>` +
            `<button class="btn-danger" onclick="meshDisconnect()">Disconnect</button></div>`;
        return;
    }

    chip.innerHTML = `<span class="chip chip-local">${st.public ? 'Private network · apps public' : 'Private network'}</span>`;
    const u = st.urls || {};
    const lock = st.lock || {};
    const short = st.short_urls || [];
    _meshSheet = { name: st.dns_name, urls: u, short, home: Object.values(HB.names).map(n => n.home), isPublic: !!st.public, lockOn: !!lock.enabled };
    const expiry = st.key_expiry ? new Date(st.key_expiry) : null;
    let html =
        meshRow('Nextcloud', meshLink(u.nextcloud || '')) +
        meshRow('Vault', meshLink(u.vault || '')) +
        meshRow('Home Assistant', meshLink(u.homeassistant || '')) +
        meshRow('Dashboard <span class="muted">— private network only</span>', meshLink(u.dashboard || '')) +
        meshRow('Short addresses', short.map(s =>
            `<a href="${escapeHtml(s)}" target="_blank" rel="noopener noreferrer">${escapeHtml(s.replace('http://', ''))}</a>`).join(' · ')) +
        `<p class="hint">Type one in a browser on any of your own devices, with Tailscale on. Keep the last slash, ` +
        `or the browser may search for it. People you share this box with, and the phone apps, need the full addresses.</p>` +
        meshRow('Lock', lock.enabled
            ? (lock.signed ? '<span class="status-badge status-running">On</span>'
                           : '<span class="status-badge status-stopped">This box is locked out</span>')
            : '<span class="status-badge status-unknown">Off</span>');

    if (expiry && !isNaN(expiry)) {
        html += meshRow('Sign-in expires', escapeHtml(expiry.toLocaleDateString())) +
            `<p class="hint">Remote access stops on that date until you sign this box in again. To avoid ` +
            `that, open the Tailscale admin console, find <code>homebrain</code> under Machines and ` +
            `choose “Disable key expiry”.</p>`;
    }
    if (!lock.enabled) {
        html += `<div class="notice notice-warning mt"><strong>The lock is off.</strong> ` +
            `<span class="small">Until it is on, Tailscale could add a device of its own to your network. ` +
            `With it on, every new device has to be approved here. It applies to your whole Tailscale ` +
            `network; devices already in it stay approved.</span>` +
            `<div class="mt"><button class="btn-primary" onclick="meshLock()">Turn on the lock</button></div></div>`;
    }
    const device = (p) => (p.name ? '' : 'a device of someone you share this box with, ') +
        `<code>${escapeHtml(p.name || p.ip)}</code>`;
    const approve = (p) => `<button onclick="meshSign('${escapeHtml(p.nodekey)}')">Approve</button>`;
    const waiting = (lock.pending || []).filter(p => !p.denied);
    const denied = (lock.pending || []).filter(p => p.denied);
    waiting.forEach((p) => {
        html += meshRow(`Waiting: ${device(p)}`, approve(p) +
            ` <button onclick="meshDeny('${escapeHtml(p.nodekey)}')">Deny</button>`);
    });
    if (waiting.some(p => !p.name)) {
        html += `<p class="hint">Tailscale does not say whose device it is. Ask the person to compare the ` +
            `address with the one in their Tailscale app. Until you approve it, it cannot reach this box.</p>`;
    }
    if (denied.length) {
        html += `<details class="mt"><summary class="small">Denied devices (${denied.length})</summary>` +
            denied.map(p => meshRow(device(p), approve(p))).join('') + `</details>`;
    }
    html += `<div id="mesh-household" class="mt"></div>` +
        `<div class="inline-row mt">` +
        (st.public ? `<button onclick="meshPublish(false)">Make the apps private</button>` : '') +
        `<button onclick="savePhoneSheet()">Save phone setup sheet</button>` +
        `<button class="btn-danger" onclick="meshDisconnect()">Turn off remote access</button></div>`;
    body.innerHTML = html;
    loadMeshHousehold();
}

/* Household: who else reaches this box, and whether the network's rules keep
 * them to the three apps (mesh.household). The box holds no key for the
 * owner's account, so the two steps that change anything happen in the
 * Tailscale console; this section says which, and checks that they took. */
const TS_CONSOLE = 'https://login.tailscale.com/admin';
let _meshRule = '';

async function loadMeshHousehold() {
    const box = document.getElementById('mesh-household');
    if (!box) return;
    let h;
    try {
        h = await (await fetch('/api/mesh/household', { credentials: 'include' })).json();
    } catch (e) {
        box.textContent = 'Household status unavailable.';
        return;
    }
    if (h.error) { box.textContent = h.error; return; }
    _meshRule = h.rule || '';
    let html = '<h4>Household</h4>' + meshRow('Access rule', h.limited
        ? '<span class="status-badge status-running">Limited</span>'
        : h.limited === false ? '<span class="status-badge status-stopped">Not limited</span>'
            : '<span class="status-badge status-unknown">Unknown</span>');
    (h.people || []).forEach((p) => {
        const devices = p.devices.map(d => (d.name ? escapeHtml(d.name) + ' ' : '') +
            (d.online ? 'online' : 'offline')).join(', ');
        html += meshRow(`${escapeHtml(p.name)} <span class="muted">· ${devices}</span>`,
            p.shared ? 'Shared: this box only' : 'Member: all your devices');
    });
    if (!(h.people || []).length) html += meshRow('People', 'Nobody yet');
    html += `<div class="inline-row mt">` +
        (h.limited ? '' :
            `<button class="btn-primary" onclick="meshCopyRule()">Copy rule</button>` +
            `<button onclick="window.open('${TS_CONSOLE}/acls/file', '_blank', 'noopener')">Open policy editor</button>`) +
        `<button onclick="window.open('${TS_CONSOLE}/machines', '_blank', 'noopener')">Open Machines</button>` +
        `<button onclick="loadMeshHousehold()">Check access</button></div>` +
        `<details class="mt"><summary class="small">How this works</summary><div class="small">` +
        `<p><strong>Limited</strong> means only your own devices reach the dashboard and SSH. Anyone you ` +
        `share this box with gets Nextcloud, Vault and Home Assistant, and nothing else of yours.</p>` +
        `<p><strong>To limit:</strong> Copy rule, Open policy editor, replace everything in it with the ` +
        `rule, save, then Check access.</p>` +
        `<p><strong>To add someone:</strong> Open Machines, find <code>homebrain</code>, choose ⋯ then ` +
        `Share, then Copy invite link with Reusable off. Send it to one person. They sign in to Tailscale ` +
        `with their own account and open it, and appear here once they have accepted. To remove someone: ` +
        `the same Share dialog, Revoke.</p>` +
        `<p><strong>Member</strong> means someone is on your Tailscale network itself and reaches all your ` +
        `devices. Remove them under Users, then share the box with them instead.</p>` +
        `<pre class="mono">${escapeHtml(_meshRule)}</pre></div></details>`;
    box.innerHTML = html;
}

async function meshCopyRule() {
    try {
        await navigator.clipboard.writeText(_meshRule);
        hbToast('Rule copied. Paste it into the policy editor.');
    } catch (e) {
        hbToast('Copy failed. Open "How this works" and copy it by hand.');
    }
}

async function meshConnect() {
    const btn = document.getElementById('mesh-connect-btn');
    if (btn) { btn.disabled = true; btn.textContent = 'Preparing…'; }
    meshMsg('Installing the private network software if needed. This can take a minute.');
    const d = await meshPost('/api/mesh/connect');
    if (!d) return;
    if (!d._ok) { meshMsg(d.error || 'Could not start the sign-in.', true); }
    else { meshMsg(''); _meshQr = d.qr || ''; }
    loadMesh();
}

async function meshPublish(first) {
    if (!await hbConfirm(first ? {
        title: 'Turn on remote access?',
        body: 'Nextcloud, Home Assistant and Vault restart and move to their private-network addresses. '
            + 'This takes a minute or two. Phones already paired need the new address.',
        detail: `The names on your home network (${HB.names.nextcloud.home} and the others) keep working.`,
        confirm: 'Turn on',
    } : {
        title: 'Make the apps private?',
        body: 'Phones without the Tailscale app switched on will stop reaching Nextcloud, Vault and '
            + 'Home Assistant away from home.',
        confirm: 'Make private',
    })) return;
    meshMsg('Working…');
    const d = await meshPost('/api/mesh/publish');
    if (!d) return;
    if (!d._ok) {
        const el = document.getElementById('mesh-msg');
        el.style.color = 'var(--danger)';
        el.innerHTML = escapeHtml(d.error || 'That did not work.') +
            (d.enable_url ? ' ' + meshLink(d.enable_url) : '');
        loadMesh();
        return;
    }
    meshMsg('');
    if (d.status === 'started') {
        hbToast('Turning on remote access…');
        pollTask();
        setTimeout(() => location.reload(), 3000);
        return;
    }
    loadMesh();
}

// What the phone sheet needs, kept from the last status read.
let _meshSheet = null;

function savePhoneSheet() {
    if (!_meshSheet || typeof downloadPhoneSheet !== 'function') return;
    downloadPhoneSheet(_meshSheet);
}

async function meshResume() {
    if (!await hbConfirm({
        title: 'Resume as the same device?',
        body: 'This box takes over the identity of the box the backup came from. Nextcloud, Home Assistant '
            + 'and Vault restart and return to their old away-from-home addresses.',
        detail: 'If the old box is still running, both will keep dropping off your network. Switch it off first.',
        confirm: 'Resume',
    })) return;
    const btn = document.getElementById('mesh-resume-btn');
    if (btn) { btn.disabled = true; btn.textContent = 'Resuming…'; }
    meshMsg('Resuming. This can take a minute.');
    const d = await meshPost('/api/mesh/resume');
    if (!d) return;
    if (!d._ok) {
        const el = document.getElementById('mesh-msg');
        el.style.color = 'var(--danger)';
        el.innerHTML = escapeHtml(d.error || 'Could not resume.') +
            (d.enable_url ? ' ' + meshLink(d.enable_url) : '');
        loadMesh();
        return;
    }
    if (d.status === 'needs_login') {
        meshMsg('The saved sign-in is no longer valid. Press Connect and sign in again.', true);
        loadMesh();
        return;
    }
    meshMsg('');
    if (d.status === 'started') {
        hbToast('Resuming remote access…');
        pollTask();
        setTimeout(() => location.reload(), 3000);
        return;
    }
    loadMesh();
}

async function meshLock() {
    if (!await hbConfirm({
        title: 'Turn on the lock?',
        body: 'From now on a new device only joins your Tailscale network after you approve it on this '
            + 'dashboard. This covers your whole Tailscale network, not only this box.',
        detail: 'You will be shown two secrets once. They are the only way to turn the lock off if this box is lost.',
        confirm: 'Turn on the lock',
    })) return;
    const d = await meshPost('/api/mesh/lock');
    if (!d) return;
    if (!d._ok) { meshMsg(d.error || 'Could not turn on the lock.', true); return; }
    document.getElementById('mesh-secrets-list').innerHTML =
        (d.secrets || []).map((s) => `<div>${escapeHtml(s)}</div>`).join('');
    document.getElementById('mesh-secrets').style.display = 'block';
    loadMesh();
}

async function meshSign(nodekey) {
    const d = await meshPost('/api/mesh/sign', { nodekey });
    if (!d) return;
    if (!d._ok) { meshMsg(d.error || 'Could not approve that device.', true); return; }
    hbToast('Device approved.');
    loadMesh();
}

async function meshDeny(nodekey) {
    const d = await meshPost('/api/mesh/deny', { nodekey });
    if (!d) return;
    if (!d._ok) { meshMsg(d.error || 'Could not deny that device.', true); return; }
    hbToast('Device denied. It stays blocked.');
    loadMesh();
}

async function meshDisconnect() {
    if (!await hbConfirm({
        title: 'Turn off remote access?',
        body: 'This box signs out of your private network. Nextcloud, Vault and Home Assistant stop '
            + 'answering away from home, and phones paired to those addresses need pairing again.',
        detail: 'The names on your home network keep working. The lock, if on, stays on for your other devices.',
        confirm: 'Turn off', danger: true,
    })) return;
    const d = await meshPost('/api/mesh/disconnect');
    if (!d) return;
    if (!d._ok) { meshMsg(d.error || 'Could not turn it off.', true); return; }
    if (d.status === 'started') {
        hbToast('Turning off remote access…');
        pollTask();
        setTimeout(() => location.reload(), 3000);
        return;
    }
    loadMesh();
}

/* =====================================================================
   System configuration
   ===================================================================== */

async function briefingSettings(event) {
    event?.preventDefault();
    const form = document.getElementById('briefing-form');
    const destination = document.getElementById('briefing-destination');
    const zone = document.getElementById('briefing-zone');
    const home = document.getElementById('briefing-home');
    const mailbox = document.getElementById('briefing-mailbox');
    const status = document.getElementById('briefing-status');
    const proactive = document.getElementById('briefing-proactive');
    const preferences = document.getElementById('briefing-preferences');
    form.querySelector('button').disabled = true;
    try {
        const response = await fetch('/api/system/briefing', event ? {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: !!destination.value, destination: destination.value,
                timezone: zone.value.trim(), home: home.checked, mailbox: mailbox.value,
                proactive: !!proactive?.checked, preferences: preferences?.value }),
        } : {});
        const data = await response.json();
        if (!response.ok) throw new Error(data.error);
        const { config, destinations, mailboxes, last } = data;
        function choices(select, names, current) {
            select.replaceChildren(new Option('Off', ''), ...names.map(name => new Option(name, name)));
            if (current && !names.includes(current)) select.add(new Option(current + ' (disconnected)', current));
            select.value = current || '';
        }
        choices(destination, destinations, config.destination);
        choices(mailbox, mailboxes, config.mailbox);
        zone.value = config.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone;
        home.checked = !!config.home;
        if (proactive) {
            proactive.checked = !!config.proactive;
            preferences.value = config.preferences || '';
            proactive.onchange = () => {
                document.getElementById('briefing-time').hidden = proactive.checked;
                document.getElementById('briefing-rules').hidden = !proactive.checked;
            };
            proactive.onchange();
        }
        form.hidden = false;
        let message = config.enabled ? 'Morning briefing on.' : 'Morning briefing off.';
        if (config.proactive) message = 'Proactive updates on.';
        if (config.enabled && !destinations.includes(config.destination)) {
            message = 'Delivery paused. Reconnect or choose another destination.';
        } else if (!destinations.length) {
            message += ' Pair Telegram or connect a sending account and save your owner email.';
        } else if (config.mailbox && !mailboxes.includes(config.mailbox)) {
            message += ' Reconnect your invoice mailbox.';
        }
        if (config.enabled && last) message += ' ' + last.day + ' · ' + last.status;
        status.textContent = message;
        if (event) hbToast('Briefing settings saved.');
    } catch (error) {
        status.textContent = error.message || 'Could not load briefing settings.';
    } finally {
        form.querySelector('button').disabled = false;
    }
}

let nighttimeDirty = false;
let nighttimeState = null;

async function loadNighttime() {
    const status = document.getElementById('nighttime-status');
    if (!status) return;
    try {
        const response = await fetch('/api/system/nighttime', { credentials: 'include' });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || 'Could not load nighttime settings.');
        nighttimeState = data;
        if (!nighttimeDirty) {
            document.getElementById('nighttime-enabled').checked = data.config.enabled;
            for (const key of ['start', 'end', 'timezone']) {
                document.getElementById('nighttime-' + key).value = data.config[key];
            }
        }
        document.getElementById('nighttime-enabled').disabled = !data.verified && !data.config.enabled;
        document.getElementById('nighttime-test').disabled = !data.capability.available || !!data.pending;
        document.getElementById('nighttime-confirm').hidden = !data.test_candidate;
        const skip = document.getElementById('nighttime-skip');
        skip.disabled = !data.pending && (!data.config.enabled || !!data.skip_start);
        skip.textContent = data.pending ? 'Cancel wake test' : 'Skip tonight';
        status.textContent = !data.capability.available ? data.capability.hint
            : data.verified ? 'Automatic wake verified on this box.' : data.capability.hint;
        const when = ts => new Date(ts * 1000).toLocaleString([], { timeZone: data.config.timezone, dateStyle: 'medium', timeStyle: 'short' });
        document.getElementById('nighttime-next').textContent = data.pending
            ? `Wake test: shuts down ${when(data.pending.start)}; starts again ${when(data.pending.wake)} (${data.config.timezone}).`
            : data.config.enabled && data.next
                ? `${data.skip_start ? 'Skipping this interval: ' : 'Next: '}${when(data.next.start)} → ${when(data.next.wake)} (${data.config.timezone}).`
                : 'Nighttime is disabled.';
        document.getElementById('nighttime-result').textContent = data.last_result ? data.last_result.message : '';
        document.getElementById('nighttime-backup').textContent = `Backup time: ${data.backup_time} (${data.backup_timezone}). Missed backups run after startup; choose an awake time in Backup & Storage.`;
        const cycle = data.pending || (data.config.enabled && !data.skip_start ? data.next : null);
        const seconds = cycle ? cycle.start - Date.now() / 1000 : Infinity;
        document.getElementById('nighttime-banner').hidden = seconds > 300 || seconds < -900;
        document.getElementById('nighttime-countdown').textContent = seconds > 0
            ? `Nighttime shutdown in about ${Math.ceil(seconds / 60)} minute(s). All services will disconnect.`
            : 'Nighttime shutdown is starting. The dashboard will disconnect.';
    } catch (e) {
        status.textContent = 'Nighttime status unavailable: ' + e.message;
    }
}

async function writeNighttime(path, body) {
    try {
        const response = await fetch('/api/system/nighttime' + path, {
            method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'Nighttime change failed.');
        nighttimeDirty = false;
        await loadNighttime();
        hbToast(path === '/test' ? 'Wake test scheduled. You can cancel it before shutdown.' : 'Nighttime updated.');
    } catch (e) { hbToast(e.message, 'error'); }
}

async function saveNighttime(event) {
    event.preventDefault();
    const config = { enabled: document.getElementById('nighttime-enabled').checked };
    for (const key of ['start', 'end', 'timezone']) config[key] = document.getElementById('nighttime-' + key).value;
    if (config.enabled && !await hbConfirm({ title: 'Enable daily nighttime?',
        body: `Shut down at ${config.start} and start again at ${config.end} (${config.timezone}).`,
        detail: 'Files, vault sync, home automations and the agent will be unavailable. Schedule backups during awake hours.', confirm: 'Save schedule' })) return;
    await writeNighttime('', config);
}

async function nighttimeAction(action) {
    if (action === 'test' && !await hbConfirm({ title: 'Test automatic wake?',
        body: 'The box will shut down in two minutes and attempt to start five minutes later.',
        detail: 'All HomeBrain services will disconnect. Stay nearby to turn it on manually if the wake alarm fails.', confirm: 'Start wake test' })) return;
    if (action === 'confirm-test' && !await hbConfirm({ title: 'Did the wake test succeed?',
        body: 'Confirm only if the fans stopped and the box started again by itself, without pressing its power button.', confirm: 'Yes, it woke automatically' })) return;
    await writeNighttime('/' + action, action === 'confirm-test' ? { id: nighttimeState?.test_candidate?.id } : {});
}

async function loadSystemConfig() {
    try {
        const res = await fetch('/api/system/config', { credentials: 'include' });
        const data = await res.json();

        const setToggle = (id, val, activeVal, labels) => {
            const el = document.getElementById(id);
            if (!el) return;
            applyStatus(el, val === activeVal ? 'running' : 'stopped', (labels || {})[val] || humanise(val));
            el.dataset.val = val;
        };

        // Watchdog and PCIe are Pi-only — the rows stay hidden elsewhere.
        if (data.watchdog !== 'unsupported') {
            const row = document.getElementById('watchdog-row');
            if (row) row.style.display = 'table-row';
            setToggle('sys-wd-status', data.watchdog, 'enabled');
        }
        setToggle('sys-cron-status', data.cron, 'cron', { cron: 'System cron', ajax: 'AJAX' });
        // Only where the private network client is installed.
        if (data.remote_ssh && data.remote_ssh !== 'unsupported') {
            const row = document.getElementById('remote-ssh-row');
            if (row) row.style.display = 'table-row';
            setToggle('sys-ssh-status', data.remote_ssh, 'enabled', { enabled: 'On', disabled: 'Off' });
        }
        if (data.pci !== 'unsupported') {
            const row = document.getElementById('pci-row');
            if (row) row.style.display = 'table-row';
            setToggle('sys-pci-status', data.pci, 'gen3', { gen3: 'Gen 3', gen2: 'Gen 2' });
        }

        updateAIStatus(data.llama_server || 'not_installed', data.openclaw || 'not_installed',
            data.ai_model_id, data.whisper || 'not_installed');
        checkRedisStatus();
    } catch (e) { console.error('Sys Config Load Error', e); }
}

function updateAIStatus(llamaStatus, openclawStatus, currentModelId, whisperStatus) {
    // No-op on hardware without an AI-capable GPU — the AI Assistant card
    // and its DOM nodes don't exist there.
    if (!document.getElementById('sys-llama-status')) return;

    setStatus(document.getElementById('sys-llama-status'), llamaStatus,
        llamaStatus === 'starting' ? 'Loading model…' : undefined);
    document.getElementById('sys-llama-status').dataset.val = llamaStatus;

    setStatus(document.getElementById('sys-openclaw-status'), openclawStatus);
    document.getElementById('sys-openclaw-status').dataset.val = openclawStatus;

    // OpenClaw link — same-origin reverse-proxy mounted on the manager at
    // /openclaw/. Works identically over LAN, mDNS, and the private network because the
    // auth gate is the master-password session already protecting this page.
    const isRunning = openclawStatus === 'running';
    const openclawOpen = document.getElementById('openclaw-open');
    const openclawLaunch = document.getElementById('openclaw-launch');
    if (openclawOpen) {
        openclawOpen.href = '/openclaw/';
        openclawOpen.style.display = isRunning ? 'inline-block' : 'none';
    }
    if (openclawLaunch) {
        openclawLaunch.href = '/openclaw/';
        openclawLaunch.style.display = isRunning ? '' : 'none';
    }

    // Hierarchy: when AI is running, "Open AI Assistant" is the primary
    // action and Disable is secondary. When AI is off, the Install/Start
    // toggle becomes primary so users know what to do next at a glance.
    const btn = document.getElementById('btn-ai-toggle');
    if (btn) {
        btn.classList.toggle('btn-primary', !isRunning);
        btn.disabled = false;
        btn.style.opacity = '';
        if (llamaStatus === 'not_installed' && openclawStatus === 'not_installed') btn.innerText = 'Install';
        else if (llamaStatus === 'running' && openclawStatus === 'running') btn.innerText = 'Disable';
        else if (llamaStatus === 'installing' || openclawStatus === 'installing') {
            btn.innerText = 'Installing…';
            btn.disabled = true;
        } else if (llamaStatus === 'starting' || openclawStatus === 'starting') {
            btn.innerText = 'Starting…';
            btn.disabled = true;
        } else btn.innerText = 'Enable';
    }

    const modelName = document.getElementById('ai-model-name');
    if (modelName) modelName.textContent = currentModelId ? currentModelId + ' ·' : '';
    const modelLink = document.getElementById('ai-model-link');
    if (modelLink) modelLink.textContent = currentModelId ? 'change' : 'choose a model';

    const modelSelector = document.getElementById('ai-model-selector');
    if (modelSelector) {
        if (llamaStatus === 'not_installed' && openclawStatus === 'not_installed') {
            modelSelector.style.display = 'block';
            loadAIModels();
        } else if (llamaStatus === 'running' || llamaStatus === 'disabled') {
            modelSelector.style.display = 'block';
            loadAIModels(currentModelId);
        } else {
            modelSelector.style.display = 'none';
        }
    }

    const whisperRow = document.getElementById('whisper-row');
    if (whisperRow) {
        const known = whisperStatus && whisperStatus !== 'not_installed';
        whisperRow.style.display = known ? '' : 'none';
        if (known) setStatus(document.getElementById('sys-whisper-status'), whisperStatus);
    }
    applyMediaPause();
}

const MEDIA = {
    picture: {
        api: '/api/picture',
        file: (id) => '/api/picture/images/' + id,
        remove: (id) => '/api/picture/' + id,
        visual: 'img',
        busy: 'Making a picture…',
        ready: 'Picture ready. Chat is back.',
        fail: 'The picture failed.',
        running: 'Chat is paused while the picture is made.',
        start: 'Chat is paused while the picture is made. This takes a couple of minutes.',
        pause: 'Paused for a picture',
        banner: 'Making a picture. Chat is paused.',
    },
    video: {
        api: '/api/video',
        file: (id) => '/api/video/clips/' + id,
        remove: (id) => '/api/video/' + id,
        visual: 'video',
        busy: 'Making a video…',
        ready: 'Video ready. Chat is back.',
        fail: 'The video failed.',
        running: 'Chat is paused while the video is made.',
        start: 'Chat is paused while the video is made. This takes several minutes.',
        pause: 'Paused for a video',
        banner: 'Making a video. Chat is paused.',
    },
};
window._mediaRunning = { picture: false, video: false };

function mediaBusy() {
    return window._mediaRunning.picture || window._mediaRunning.video;
}

function applyMediaPause() {
    const kind = window._mediaRunning.picture ? 'picture' : (window._mediaRunning.video ? 'video' : '');
    if (!kind) return;
    const el = document.getElementById('sys-llama-status');
    if (el) setStatus(el, 'starting', MEDIA[kind].pause);
}

async function refreshMedia() {
    const fetched = await Promise.all(Object.keys(MEDIA).map(async (kind) => {
        const card = document.getElementById(kind + '-card');
        if (!card) return [kind, null];
        try {
            const res = await fetch(MEDIA[kind].api, { credentials: 'include' });
            if (!res.ok) return [kind, null];
            return [kind, await res.json()];
        } catch (e) {
            return [kind, null];
        }
    }));
    for (const [kind, data] of fetched) {
        if (!data) continue;
        window._mediaRunning[kind] = !!(data.available && data.state === 'running');
    }
    for (const [kind, data] of fetched) paintMedia(kind, data);
    if (fetched.some(([, data]) => data?.available)) refreshMediaDelivery();
    applyMediaPause();
}

function paintMedia(kind, data) {
    const card = document.getElementById(kind + '-card');
    if (!card || !data) return;
    const spec = MEDIA[kind];
    card.style.display = data.available ? '' : 'none';
    if (!data.available) {
        window._mediaRunning[kind] = false;
        return;
    }
    const button = document.getElementById(kind + '-generate');
    const modelSelect = document.getElementById(kind + '-model');
    if (modelSelect) {
        for (const option of modelSelect.options) {
            const model = (data.models || []).find(m => m.id === option.value);
            option.disabled = !model?.available;
        }
        modelSelect.disabled = mediaBusy();
    }
    if (button) {
        button.disabled = mediaBusy() || !!modelSelect?.selectedOptions[0]?.disabled;
        button.textContent = window._mediaRunning[kind] ? spec.busy : 'Generate';
    }
    const msg = document.getElementById(kind + '-msg');
    if (msg) {
        if (data.state === 'running') msg.textContent = data.message || spec.running;
        else if (data.state === 'error') msg.textContent = data.message || spec.fail;
        else if (data.state === 'success') msg.textContent = data.chat_ready === false ? data.message : spec.ready;
    }
    const gallery = document.getElementById(kind + '-gallery');
    if (!gallery) return;
    const images = data.images || [];
    const key = images.map(image => image.id).join(',');
    if (gallery.dataset.key === key) return;
    gallery.dataset.key = key;
    gallery.replaceChildren();
    for (const image of images) {
        const figure = document.createElement('figure');
        const visual = document.createElement(spec.visual);
        visual.src = spec.file(image.id);
        if (spec.visual === 'video') {
            visual.controls = true;
            visual.preload = 'metadata';
        } else {
            visual.alt = image.prompt || 'Picture';
        }
        const caption = document.createElement('figcaption');
        caption.textContent = image.prompt || '';
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.textContent = 'Remove';
        remove.addEventListener('click', () => mediaDelete(kind, image.id));
        figure.append(visual, caption, remove);
        gallery.appendChild(figure);
    }
}

async function mediaGenerate(kind) {
    if (mediaBusy()) return;
    const spec = MEDIA[kind];
    const prompt = (document.getElementById(kind + '-prompt')?.value || '').trim();
    const msg = document.getElementById(kind + '-msg');
    const model = document.getElementById(kind + '-model')?.value;
    const promptEl = document.getElementById(kind + '-prompt');
    const fingerprint = JSON.stringify({ prompt, model });
    if (promptEl.dataset.request !== fingerprint) {
        promptEl.dataset.request = fingerprint;
        promptEl.dataset.requestId = Array.from(crypto.getRandomValues(new Uint8Array(16)), x => x.toString(16).padStart(2, '0')).join('');
    }
    const res = await fetch(spec.api, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt, model, request_id: promptEl.dataset.requestId }),
    });
    let data = {};
    try { data = await res.json(); } catch (e) { /* non-json */ }
    if (!res.ok) {
        if (res.status < 500) delete promptEl.dataset.request;
        if (msg) msg.textContent = data.error || 'Could not start.';
        return;
    }
    delete promptEl.dataset.request;
    if (msg) msg.textContent = spec.start;
    window._mediaRunning[kind] = true;
    applyMediaPause();
    for (const name of Object.keys(MEDIA)) {
        const button = document.getElementById(name + '-generate');
        if (!button) continue;
        button.disabled = true;
        if (name === kind) button.textContent = spec.busy;
    }
}

async function mediaDelete(kind, id) {
    const res = await fetch(MEDIA[kind].remove(id), { method: 'DELETE', credentials: 'include' });
    if (res.ok) refreshMedia();
}

async function refreshMediaDelivery() {
    try {
        const res = await fetch('/api/media/delivery', { credentials: 'include' });
        if (!res.ok) return;
        const data = await res.json();
        document.getElementById('media-delivery-card').style.display = '';
        const select = document.getElementById('media-delivery-target');
        const key = JSON.stringify([data.targets, data.target]);
        if (select.dataset.key !== key) {
            select.replaceChildren(new Option('Disabled', ''));
            for (const target of data.targets) select.add(new Option(target, target));
            select.value = data.target;
            select.dataset.key = key;
        }
        const list = document.getElementById('media-jobs');
        list.replaceChildren();
        for (const job of data.jobs) {
            const row = document.createElement('div');
            const status = job.delivery?.state;
            row.textContent = `${job.model}: ${job.state}${status ? ' · Telegram: ' + status : ''}${job.delivery?.error ? ' · ' + job.delivery.error : ''}`;
            if (['failed', 'unknown', 'blocked'].includes(status)) {
                const retry = document.createElement('button');
                retry.textContent = 'Retry delivery';
                retry.onclick = async () => {
                    if (status === 'unknown' && !confirm('Telegram may already have received this message. Send it again?')) return;
                    await fetch('/api/media/jobs/' + job.id + '/retry-delivery', { method: 'POST', credentials: 'include' });
                    refreshMediaDelivery();
                };
                row.appendChild(retry);
            }
            list.appendChild(row);
        }
    } catch (e) { /* retry on next refresh */ }
}

async function saveMediaDelivery() {
    const res = await fetch('/api/media/delivery', {
        method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target: document.getElementById('media-delivery-target').value }),
    });
    const data = await res.json();
    document.getElementById('media-delivery-msg').textContent = res.ok ? 'Recipient saved.' : data.error;
    refreshMediaDelivery();
}

let aiModelsLoaded = false;
async function loadAIModels(currentModelId) {
    const select = document.getElementById('ai-model-select');
    if (!select) return;
    if (aiModelsLoaded) {
        if (currentModelId) {
            select.value = currentModelId;
            select.dataset.currentModel = currentModelId;
        }
        return;
    }
    try {
        const res = await fetch('/api/ai/models', { credentials: 'include' });
        const data = await res.json();
        select.innerHTML = '';
        const preferred = currentModelId || data.platform_default || '';
        (data.models || []).forEach(m => {
            const opt = document.createElement('option');
            opt.value = m.id;
            opt.textContent = `${m.id} (${(m.min_size_bytes / 1073741824).toFixed(0)} GB)`;
            if (preferred ? m.id === preferred : m.default) opt.selected = true;
            select.appendChild(opt);
        });
        // A box can be running a model this build no longer offers. Show what
        // is actually loaded instead of letting the picker display the first
        // catalog entry as though it were selected.
        if (currentModelId && !(data.models || []).some(m => m.id === currentModelId)) {
            const opt = document.createElement('option');
            opt.value = currentModelId;
            opt.textContent = `${currentModelId} (installed, no longer offered)`;
            opt.selected = true;
            select.insertBefore(opt, select.firstChild);
        }
        if (currentModelId) select.dataset.currentModel = currentModelId;
        aiModelsLoaded = true;
    } catch (e) { console.error('Failed to load AI models', e); }
}

/* On-demand, not part of the 10 s status poll: this is a directory listing and
   nothing about it changes unless the owner switches or deletes a model. */
async function loadModelsOnDisk() {
    const wrap = document.getElementById('models-on-disk');
    const list = document.getElementById('models-on-disk-list');
    if (!wrap || !list) return;
    try {
        const res = await fetch('/api/ai/models', { credentials: 'include' });
        const data = await res.json();
        const models = data.on_disk || [];
        if (!models.length) { wrap.style.display = 'none'; return; }
        wrap.style.display = 'block';
        list.innerHTML = models.map(m => `
            <div class="drive-row">
              <div class="row-main">
                <strong>${escapeHtml(m.filename)}</strong>
                <span class="row-meta">${m.size_gb} GB</span>
              </div>
              ${m.active
                ? '<span class="status-badge status-running">In use</span>'
                : `<div class="row-actions">
                     <button class="btn-danger" onclick="deleteModel('${escapeHtml(m.filename)}')">Delete</button>
                   </div>`}
            </div>`).join('');
    } catch (e) { wrap.style.display = 'none'; }
}

async function deleteModel(filename) {
    if (!await hbConfirm({
        title: 'Delete this model?',
        body: `${filename} is removed from the disk. It is not your data — if you want it back later, `
            + 'switching to it downloads it again.',
        confirm: 'Delete model', danger: true,
    })) return;
    const res = await fetch(`/api/ai/models/${encodeURIComponent(filename)}`, {
        method: 'DELETE', credentials: 'include',
    });
    // A rate-limit reply is HTML, not JSON, so it lands here with no .error and
    // would otherwise read as "that model could not be deleted" — which is both
    // wrong and the sort of thing an owner retries forever.
    const d = await res.json().catch(() => ({}));
    if (res.ok) hbToast(`Deleted — ${d.freed_gb} GB reclaimed.`, 'success');
    else if (res.status === 429) hbToast('Deleting too quickly — wait a moment and continue.', 'error');
    else hbToast(d.error || 'Could not delete that model.', 'error');
    loadModelsOnDisk();
    loadSystemStorage();
}

function onModelSelectChange() {
    const btn = document.getElementById('btn-switch-model');
    const select = document.getElementById('ai-model-select');
    const llamaStatus = document.getElementById('sys-llama-status')?.dataset?.val;
    const changed = llamaStatus && llamaStatus !== 'not_installed' &&
        select.dataset.currentModel && select.value !== select.dataset.currentModel;
    btn.style.display = changed ? 'inline-block' : 'none';
}

async function switchModel() {
    const modelId = document.getElementById('ai-model-select').value;
    if (!await hbConfirm({
        title: `Switch model to ${modelId}?`,
        body: 'AI services stop, the new model downloads if needed, then everything restarts.',
        detail: 'The assistant is unavailable during the switch.',
        confirm: 'Switch model',
    })) return;
    try {
        const res = await fetch('/api/ai/model/switch', {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ model_id: modelId }),
        });
        if (res.ok) {
            showSetupLog();
            document.getElementById('btn-switch-model').style.display = 'none';
            setTimeout(loadSystemConfig, 5000);
        } else {
            const err = await res.json();
            hbToast(err.error || 'Failed to switch model', 'error');
        }
    } catch (e) { hbToast('Failed to start model switch: ' + e, 'error'); }
}

function showSetupLog() {
    currentLogSource = 'setup';
    document.getElementById('log-selector').value = 'setup';
    openTab('logs');
}

async function toggleSystem(feature) {
    if (feature === 'openclaw') return toggleAiStack();

    const ids = { watchdog: 'sys-wd-status', cron: 'sys-cron-status', remote_ssh: 'sys-ssh-status' };
    const el = document.getElementById(ids[feature] || 'sys-pci-status');
    const current = el.dataset.val;
    let action, title, body;

    if (feature === 'watchdog') {
        action = current === 'enabled' ? 'disable' : 'enable';
        title = `${action === 'enable' ? 'Enable' : 'Disable'} hardware watchdog?`;
        body = 'The watchdog automatically reboots the system if it freezes.';
    } else if (feature === 'cron') {
        action = 'enable';
        title = 'Enforce system cron for Nextcloud?';
        body = 'System cron is more reliable than Nextcloud’s AJAX scheduler.';
    } else if (feature === 'remote_ssh') {
        action = current === 'enabled' ? 'disable' : 'enable';
        if (action === 'enable') {
            title = 'Allow SSH over remote access?';
            body = 'This is for developers. Every device on your private network can then try to log in to this box ' +
                'over SSH, with the account password unless password login is turned off. Use SSH keys. ' +
                'The self-test reports a failure while SSH still takes passwords.';
        } else {
            title = 'Turn off SSH over remote access?';
            body = 'SSH then works only from your home network. Your private network reaches only the apps.';
        }
    } else {
        action = current === 'gen3' ? 'disable' : 'enable';
        title = `Switch PCIe to ${action === 'enable' ? 'Gen 3 (experimental)' : 'Gen 2 (stable)'}?`;
        body = 'A reboot is required for this to take effect.';
    }

    if (!await hbConfirm({ title, body, confirm: 'Apply' })) return;
    triggerAction('/api/system/config', 'System Config', { feature, action });
    setTimeout(loadSystemConfig, 3000);
}

async function toggleAiStack() {
    const llamaState = document.getElementById('sys-llama-status').dataset.val;
    const ocState = document.getElementById('sys-openclaw-status').dataset.val;
    const bothRunning = llamaState === 'running' && ocState === 'running';
    const action = bothRunning ? 'disable' : 'enable';
    const freshInstall = action === 'enable' && llamaState === 'not_installed';

    let title, body, detail;
    if (freshInstall) {
        const model = document.getElementById('ai-model-select')?.value || 'the default model';
        title = 'Install the AI stack?';
        body = `Downloads a prebuilt llama-server, the ${model} model, and installs OpenClaw.`;
        detail = 'Progress appears in the Setup log.';
    } else if (action === 'enable') {
        title = 'Start the AI services?';
        body = 'llama-server takes a few minutes to load the model into memory.';
    } else {
        title = 'Stop the AI services?';
        body = 'Both llama-server and OpenClaw will shut down.';
    }

    if (!await hbConfirm({ title, body, detail, confirm: action === 'enable' ? 'Start' : 'Stop', danger: action === 'disable' })) return;

    // Persist model selection before any enable path. The 'disabled' state
    // (binary on disk, service stopped after an upgrade) also hits
    // setup_llama_server, which reads AI_MODEL_FILENAME from .env — so .env
    // must track the dropdown on every enable click, not just first install.
    if (action === 'enable') {
        const modelId = document.getElementById('ai-model-select')?.value;
        if (modelId) {
            await fetch('/api/ai/model', {
                method: 'POST', credentials: 'include',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ model_id: modelId }),
            });
        }
    }
    triggerAction('/api/system/config', 'AI Stack', { feature: 'openclaw', action });
    if (action === 'enable') showSetupLog();
    setTimeout(loadSystemConfig, 5000);
}

async function checkRedisStatus() {
    try {
        const res = await fetch('/api/redis/status', { credentials: 'include' });
        const data = await res.json();
        const el = document.getElementById('sys-redis-status');
        const btn = document.getElementById('btn-redis-fix');
        if (!el) return;
        setStatus(el, data.status === 'connected' ? 'active' : data.status);
        if (btn) btn.style.display = data.status === 'unconfigured' ? 'inline-block' : 'none';
    } catch (e) { /* silent */ }
}

async function configureRedis() {
    if (!await hbConfirm({
        title: 'Configure Redis for Nextcloud?',
        body: 'Nextcloud will use Redis for caching and file locking.',
        confirm: 'Configure',
    })) return;
    triggerAction('/api/redis/configure', 'Redis Configuration');
    setTimeout(checkRedisStatus, 5000);
}

/* =====================================================================
   FTP & network
   ===================================================================== */

async function populateFtpNcUserSelect() {
    // Replace the seeded `admin` option with the real on-device NC user list.
    // Degrades silently if the endpoint isn't available (NC container down,
    // partial install) — the seeded admin option stays so the form works.
    const sel = document.getElementById('ftp-nc-user');
    if (!sel) return;
    try {
        const r = await fetch('/api/integrations/nextcloud/local_users', { credentials: 'include' });
        if (!r.ok) return;
        const d = await r.json();
        const users = d.users || [];
        if (!users.length) return;
        const prev = sel.value;
        sel.innerHTML = users.map(u => {
            const label = u.displayname && u.displayname !== u.id ? `${u.displayname} (${u.id})` : u.id;
            return `<option value="${u.id}">${label}</option>`;
        }).join('');
        if (users.some(u => u.id === prev)) sel.value = prev;
        else if (d.admin_user && users.some(u => u.id === d.admin_user)) sel.value = d.admin_user;
    } catch (e) { /* silent — keep the seeded admin option */ }
}

async function loadFtpUsers() {
    const el = document.getElementById('ftp-user-list');
    if (!el) return;
    el.innerHTML = '<span class="skeleton sk-block"></span><span class="skeleton sk-block"></span>';
    try {
        const res = await fetch('/api/ftp/users', { credentials: 'include' });
        const users = await res.json();

        const recipe = document.getElementById('ftp-recipe');
        if (recipe) recipe.style.display = users.length ? 'block' : 'none';

        if (!users.length) {
            el.innerHTML = '<p class="faint small">No FTP users configured.</p>';
            return;
        }
        el.innerHTML =
            '<table><thead><tr><th>FTP user</th><th>Nextcloud user</th><th></th></tr></thead><tbody>' +
            users.map(u => `<tr>
                <td>${escapeHtml(u.ftp_user)}</td>
                <td>${escapeHtml(u.nc_user)}</td>
                <td style="text-align:right"><button class="btn-danger" onclick="deleteFtpUser('${u.ftp_user}')">Delete</button></td>
            </tr>`).join('') +
            '</tbody></table>';
    } catch (e) { el.innerHTML = '<p class="faint small">Failed to load users.</p>'; }
}

let _household = { members: [], unmatched: [], errors: {}, flags: {} };
let _memberSheet = null;

function svcChip(label, on, user, canAdd) {
    // null means the service did not answer. Showing that as "off" tells the
    // owner a member has no vault because Vaultwarden happened to be
    // restarting, which is worse than admitting we could not check.
    //
    // Deliberately not clickable in that state: "we could not ask" is not
    // "they do not have one", and adding on a guess would try to create an
    // account that may already exist.
    if (on === null || on === undefined) {
        return `<span class="chip chip-off" title="Could not check — the service did not answer">${label} ?</span>`;
    }
    if (!on && canAdd) {
        return `<button type="button" class="chip chip-add" onclick="addMemberService('${user}', '${label}')"
                        title="Give them ${label}">${label} +</button>`;
    }
    return `<span class="chip ${on ? 'chip-local' : 'chip-off'}">${label}</span>`;
}

/* Not a service with a password: it is a Telegram chat, so it can also be
   taken away here without touching the account. */
function assistantChip(m, index, ready) {
    if (m.assistant) {
        return `<button type="button" class="chip chip-local" onclick="disconnectAssistant(${index})"
                        title="Disconnect their assistant">assistant</button>`;
    }
    return ready ? `<button type="button" class="chip chip-add" onclick="connectAssistant(${index})"
                            title="Give them an assistant on Telegram">assistant +</button>` : '';
}

async function connectAssistant(index) {
    const m = _household.members[index];
    try {
        let res = await fetch('/api/household/assistant', { credentials: 'include' });
        const bot = await res.json();
        if (!res.ok) { hbToast(bot.error || 'Could not reach your bot.', 'error'); return; }
        const code = await hbPrompt({
            title: `Connect ${m.name}’s assistant`,
            body: `${m.name} scans this with their phone, or opens ${bot.url}, and taps Start. The bot answers with a code.`,
            image: bot.qr,
            label: `${m.name}’s code`,
            confirm: 'Connect',
        });
        if (!code) return;
        res = await fetch(`/api/household/members/${encodeURIComponent(m.user)}/assistant`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            credentials: 'include', body: JSON.stringify({ code }),
        });
        const d = await res.json();
        if (!res.ok) { hbToast(d.error || 'Could not connect them.', 'error'); return; }
        hbToast(`Almost done. The bot tells ${m.name} when they can write.`);
        setTimeout(loadHousehold, 15000);
    } catch (e) { hbToast('Could not connect them.', 'error'); }
}

async function disconnectAssistant(index) {
    const m = _household.members[index];
    if (!await hbConfirm({
        title: `Disconnect ${m.name}’s assistant?`,
        body: 'It stops answering them, and their reminders stop. It remembers them if you connect it again.',
        confirm: 'Disconnect',
    })) return;
    try {
        const res = await fetch(`/api/household/members/${encodeURIComponent(m.user)}/assistant`,
            { method: 'DELETE', credentials: 'include' });
        if (!res.ok) { hbToast((await res.json()).error || 'Could not disconnect it.', 'error'); return; }
        hbToast(`${m.name}’s assistant is disconnected.`);
        loadHousehold();
    } catch (e) { hbToast('Could not disconnect it.', 'error'); }
}

function applyHouseholdFlags(flags) {
    _household.flags = flags || {};
    const vaultCb = document.getElementById('member-svc-vault');
    const homeCb = document.getElementById('member-svc-home');
    const vaultHint = document.getElementById('member-svc-vault-hint');
    const homeHint = document.getElementById('member-svc-home-hint');
    if (vaultCb) {
        vaultCb.disabled = !_household.flags.backup_unlock;
        if (!_household.flags.backup_unlock) vaultCb.checked = false;
    }
    if (vaultHint) {
        vaultHint.textContent = _household.flags.backup_unlock
            ? 'Same password. HomeBrain can reset it if they forget — unless they change it in the Bitwarden app.'
            : 'Backup unlock is not enabled — HomeBrain cannot create a recoverable vault.';
    }
    if (homeCb) {
        homeCb.disabled = !_household.flags.ha_managed;
        if (!_household.flags.ha_managed) homeCb.checked = false;
    }
    if (homeHint) {
        homeHint.textContent = _household.flags.ha_managed
            ? 'They can control every device. They cannot add integrations or reach the Users page.'
            : 'Home Assistant manages its own login — HomeBrain cannot add people to it.';
    }
}

async function manageOwnerVault() {
    const panel = document.getElementById('owner-vault-panel');
    const select = document.getElementById('owner-vault-account');
    try {
        const r = await fetch('/api/household/owner/vault', { credentials: 'include' });
        const d = await r.json();
        if (!r.ok) { hbToast(d.error || 'Could not read vault accounts.', 'error'); return; }
        select.replaceChildren(...d.accounts.map(a => new Option(a.email, a.id)));
        if (d.linked_id) select.value = d.linked_id;
        document.getElementById('owner-vault-create').hidden = !!d.linked_id;
        document.getElementById('owner-vault-verify').hidden = !d.linked_id;
        document.getElementById('owner-vault-link').disabled = !d.accounts.length;
        panel.hidden = false;
    } catch (e) { hbToast('Could not reach the vault.', 'error'); }
}

async function ownerVaultAction(action) {
    const password = document.getElementById('owner-vault-password');
    const body = { action };
    if (action === 'link') {
        body.id = document.getElementById('owner-vault-account').value;
        body.managed = document.getElementById('owner-vault-managed').checked;
        body.password = password.value;
    }
    try {
        const r = await fetch('/api/household/owner/vault', {
            method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const d = await r.json();
        if (!r.ok) { hbToast(d.error || 'Owner vault setup is incomplete.', 'error'); return; }
        hbToast(`Owner vault: ${d.status}. ${d.email || ''}`);
        await loadHousehold();
        await manageOwnerVault();
    } catch (e) { hbToast('Could not reach the vault; retry to resume.', 'error'); }
    finally { password.value = ''; }
}

async function loadHousehold() {
    const el = document.getElementById('household-list');
    const errEl = document.getElementById('household-errors');
    const unmatchedEl = document.getElementById('household-unmatched');
    if (!el) return;
    try {
        const res = await fetch('/api/household/members', { credentials: 'include' });
        const d = await res.json();
        if (d.error) { el.innerHTML = `<p class="faint small">${escapeHtml(d.error)}</p>`; return; }
        _household = d;
        applyHouseholdFlags(d.flags || {});
        if (errEl) {
            const bits = [];
            if (d.errors && d.errors.files) bits.push(`Files list unavailable: ${d.errors.files}`);
            if (d.errors && d.errors.vault) bits.push(`Vault list unavailable: ${d.errors.vault}`);
            if (d.errors && d.errors.ha) bits.push(`Home Assistant list unavailable: ${d.errors.ha}`);
            errEl.innerHTML = bits.length
                ? `<p class="faint small">${bits.map(escapeHtml).join(' ')}</p>` : '';
        }
        if (!d.members.length) {
            el.innerHTML = d.owner ? '' : '<p class="faint small">No household accounts could be found.</p>';
        } else {
            el.innerHTML = d.members.map((m, index) => `
            <div class="drive-row">
              <div class="row-main">
                <strong>${escapeHtml(m.name)}</strong>
                <span class="row-meta">${escapeHtml(m.user)} — last seen ${hbAgo(m.last_seen)}</span>
                <div class="svc-chips">
                  ${svcChip('files', m.files)}
                  ${svcChip('vault', m.vault, m.user, d.flags && d.flags.backup_unlock)}
                  ${svcChip('home', m.home, m.user, d.flags && d.flags.ha_managed)}
                  ${assistantChip(m, index, d.flags && d.flags.assistant)}
                  ${m.sealed ? svcChip('sealed', true) : ''}
                </div>
              </div>
              <div class="row-actions">
                <button onclick="setupMemberPhone(${index})">Set up phone</button>
                <button onclick="toggleMemberDetail('${m.user}')">Storage &amp; devices</button>
                <button onclick="repairMember('${m.user}')">New password</button>
                <button class="btn-danger" onclick="removeMember('${m.user}', '${escapeHtml(m.name)}', ${m.vault ? 'true' : 'false'})">Remove</button>
              </div>
            </div>
            <div id="detail-${m.user}" class="mt" style="display:none;"></div>`).join('');
        }
        if (d.owner) {
            const o = d.owner;
            const vaultState = ({disabled: 'Disabled', unknown: 'Could not check',
                unlinked: 'No owner vault linked', missing: 'Linked account missing',
                needs_relink: 'Account changed — relink in Household',
                needs_attention: 'Password change incomplete — verify or relink',
                managed: `${o.vault_email} (managed password)`,
                independent: `${o.vault_email} (independent password)`})[o.vault_status] || 'Could not check';
            el.insertAdjacentHTML('afterbegin', `
              <p class="hint">${d.total} ${d.total === 1 ? 'person' : 'people'} in this household</p>
              <div class="drive-row" id="household-owner">
                <div class="row-main">
                  <div class="inline-row"><strong>${escapeHtml(o.user)}</strong><span class="chip chip-local">Owner</span></div>
                  <div class="svc-chips">${svcChip('files', o.files)}${svcChip('vault', o.vault)}${svcChip('home', o.home)}</div>
                  <span class="row-meta">Files: ${escapeHtml(o.user)} · Vault: ${escapeHtml(vaultState)} · Home: ${escapeHtml(o.home_user || 'Could not check')}</span>
                  ${o.vault_status === 'disabled' ? '' : '<button type="button" onclick="manageOwnerVault()">Manage owner vault</button>'}
                  <p class="hint">The owner manages this box. Phone QR pairing is available for additional, non-admin members.</p>
                </div>
              </div>`);
        }
        if (unmatchedEl) {
            if (d.unmatched && d.unmatched.length) {
                unmatchedEl.innerHTML = '<p class="hint">Accounts not linked to a household person — left as they are.</p>' +
                    d.unmatched.map(u => {
                        const who = u.kind === 'vault' ? (u.email || u.name) : (u.username || u.name);
                        return `<div class="drive-row"><div class="row-main">
                          <strong>${escapeHtml(u.name || who)}</strong>
                          <span class="row-meta">${escapeHtml(u.kind)} — ${escapeHtml(who)}</span>
                        </div></div>`;
                    }).join('');
            } else {
                unmatchedEl.innerHTML = '';
            }
        }
    } catch (e) { el.innerHTML = '<p class="faint small">Failed to load members.</p>'; }
}

function hbBytes(n) {
    if (!n) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return `${i === 0 ? n : n.toFixed(1)} ${units[i]}`;
}

function hbAgo(when) {
    // Nextcloud says "never" for an account that has never signed in, and an
    // ISO timestamp otherwise. A device that stopped syncing looks exactly
    // like one that never started, so both have to read plainly.
    if (!when || when === 'never') return 'never';
    const then = typeof when === 'number' ? when * 1000 : Date.parse(when);
    if (isNaN(then)) return 'unknown';
    const days = Math.floor((Date.now() - then) / 86400000);
    if (days <= 0) return 'today';
    if (days === 1) return 'yesterday';
    if (days < 31) return `${days} days ago`;
    return `${Math.floor(days / 30)} months ago`;
}

function toggleMemberDetail(user) {
    const el = document.getElementById(`detail-${user}`);
    if (!el) return;
    if (el.style.display !== 'none') { el.style.display = 'none'; return; }
    el.style.display = '';
    loadMemberDetail(user);
}

async function loadMemberDetail(user) {
    const el = document.getElementById(`detail-${user}`);
    if (!el || el.style.display === 'none') return;
    el.innerHTML = '<span class="skeleton sk-wide"></span>';
    try {
        const res = await fetch(`/api/household/members/${encodeURIComponent(user)}`,
            { credentials: 'include' });
        const d = await res.json();
        if (!res.ok) { el.innerHTML = `<p class="faint small">${escapeHtml(d.error || 'Unavailable.')}</p>`; return; }
        renderMemberDetail(el, d);
    } catch (e) { el.innerHTML = '<p class="faint small">Could not load their details.</p>'; }
}

function renderMemberDetail(el, d) {
    const unlimited = !d.total || d.quota === 'none';
    const pct = unlimited ? 0 : Math.min(100, Math.round(d.used / d.total * 100));
    const row = (_household.members || []).find(m => m.user === d.user) || {};
    const devices = d.devices.length ? d.devices.map(dev => `
        <div class="drive-row">
          <div class="row-main">
            <strong>${dev.name === 'cli' ? 'Unnamed device' : escapeHtml(dev.name)}</strong>
            <span class="row-meta">last active ${hbAgo(dev.last_activity)}</span>
          </div>
          <div class="row-actions">
            <button class="btn-danger" onclick="revokeDevice('${d.user}', ${dev.id})">Revoke</button>
          </div>
        </div>`).join('')
        : '<p class="faint small">No device has signed in as them yet.</p>';

    let recover = '';
    if (row.vault) {
        if (d.recoverable === 'recoverable') {
            recover = '<p class="hint">Their vault password is still the one HomeBrain issued.</p>';
        } else if (d.recoverable === 'unknown') {
            recover = '<p class="hint">Could not check whether their vault is still recoverable. Try again in a minute.</p>';
        } else {
            recover = '<p class="hint">They changed the vault password in the Bitwarden app. HomeBrain cannot reset that vault.</p>';
        }
    }

    el.innerHTML = `
        ${recover}
        <div class="meter">
          <div class="meter-head">
            <span>Storage</span>
            <span class="meter-value">${hbBytes(d.used)}${unlimited ? ' — no limit set' : ` of ${hbBytes(d.total)}`}</span>
          </div>
          <div class="progress-bg"><div class="progress-fill${pct >= 90 ? ' is-high' : ''}" style="width:${pct}%"></div></div>
        </div>
        <div class="inline-row mt" style="align-items:end; flex-wrap:wrap;">
          <div>
            <label for="quota-${d.user}">Limit</label>
            <input type="text" id="quota-${d.user}" style="width:120px;"
                   value="${escapeHtml(d.quota === 'none' ? '' : d.quota)}" placeholder="200 GB">
          </div>
          <button onclick="setMemberQuota('${d.user}')">Set limit</button>
        </div>
        <p class="hint">Their phone stops uploading when they reach it. Blank or “none” means no limit.</p>
        <label class="mt" style="display:block;">Nextcloud devices</label>
        <details class="mt">
          <summary>Lost a phone?</summary>
          <p>Revoke its Nextcloud entry below. This stops file sync. Copies already on the phone remain.</p>
          ${_household.flags.needs_mesh_app ? `<p>To stop remote access on all their devices, open
            <a href="${TS_CONSOLE}/machines" target="_blank" rel="noreferrer">Machines ↗</a>,
            select this box, then Share and revoke their share.</p>` : ''}
          ${row.vault ? '<p>Have them deauthorize sessions in their Bitwarden web vault.</p>' : ''}
          ${row.home ? '<p>Have them revoke the lost phone’s refresh token in their Home Assistant profile.</p>' : ''}
        </details>
        ${devices}`;
}

async function setMemberQuota(user) {
    const quota = document.getElementById(`quota-${user}`).value.trim() || 'none';
    try {
        const res = await fetch(`/api/household/members/${encodeURIComponent(user)}/quota`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            credentials: 'include', body: JSON.stringify({ quota }),
        });
        const d = await res.json();
        if (!res.ok) { hbToast(d.error || 'Could not set the limit.', 'error'); return; }
        hbToast(`Limit set to ${quota}.`);
        loadMemberDetail(user);
    } catch (e) { hbToast('Could not set the limit.', 'error'); }
}

async function revokeDevice(user, id) {
    if (!await hbConfirm({
        title: 'Revoke this Nextcloud session?',
        body: 'This stops file and photo sync for this session. Other apps, remote access and files already on the phone are unaffected.',
        confirm: 'Revoke', danger: true,
    })) return;
    try {
        const res = await fetch(`/api/household/members/${encodeURIComponent(user)}/devices/${id}`,
            { method: 'DELETE', credentials: 'include' });
        const d = await res.json();
        if (!res.ok) { hbToast(d.error || 'Could not revoke it.', 'error'); return; }
        hbToast('Nextcloud session revoked.');
        loadMemberDetail(user);
    } catch (e) { hbToast('Could not revoke it.', 'error'); }
}

function setupMemberPhone(index) {
    const m = _household.members[index];
    if (_memberSheet?.password) {
        document.getElementById('member-pair-title').focus();
        if (_memberSheet.files.user !== m.user) hbToast('Save and close the current password first.');
        return;
    }
    showMemberPairing({ ..._household.flags, ...m });
}

function closeMemberSetup() {
    _memberSheet = null;
    document.getElementById('member-invite').value = '';
    document.getElementById('member-pair').hidden = true;
    document.getElementById('member-pass').textContent = '';
    document.getElementById('member-steps').replaceChildren();
}

async function checkMemberAccess() {
    const sheet = _memberSheet;
    const status = document.getElementById('member-access');
    const share = document.getElementById('member-share');
    share.hidden = true;
    const button = document.getElementById('member-check-access');
    button.disabled = true;
    status.textContent = 'Checking access…';
    try {
        const res = await fetch('/api/mesh/household');
        const h = await res.json();
        if (_memberSheet !== sheet) return;
        if (!res.ok || h.limited !== true) {
            status.textContent = h.error || (h.limited === false
                ? 'Check the access rule in Remote access settings. Limit sharing to the three apps before inviting anyone.'
                : 'Could not verify the access rule. Check Remote access settings before sharing.');
            return;
        }
        const names = (h.people || []).filter(p => p.shared).map(p => p.name || 'Unnamed account');
        status.textContent = 'Access limited to three apps. ' +
            (names.length ? 'Shared with ' + names.join(', ') + '.' : 'No accepted shares yet.');
        share.hidden = false;
    } catch {
        if (_memberSheet === sheet) status.textContent = 'Could not check access. Retry before sharing.';
    } finally {
        if (_memberSheet === sheet) button.disabled = false;
    }
}

function updateMemberProgress() {
    const steps = document.querySelectorAll('#member-steps input');
    const done = document.querySelectorAll('#member-steps input:checked').length;
    document.getElementById('member-progress').textContent = `${done} of ${steps.length} confirmed`;
}

async function copyMemberSteps(includeInvite = false) {
    const input = document.getElementById('member-invite');
    const link = includeInvite ? input.value.trim() : '';
    // A user invite (/uinv/) joins the whole network. Accept only device shares.
    if (includeInvite && !/^https:\/\/(?:login|console)\.tailscale\.com\/admin\/invite\/[a-zA-Z0-9_-]+$/.test(link)) {
        hbToast('Paste the device share link from Machines, then try again.', 'error');
        input.focus();
        return;
    }
    const steps = Array.from(document.querySelectorAll('#member-steps label'), label => label.innerText);
    try {
        await navigator.clipboard.writeText(['HomeBrain phone setup',
            document.getElementById('member-network').textContent, link, ...steps].filter(Boolean).join('\n\n'));
        if (includeInvite) input.value = '';
        hbToast(includeInvite ? 'Invitation copied. Send it privately.' : 'Setup steps copied.');
    } catch {
        hbToast('Clipboard unavailable. Select the setup steps and copy them manually.', 'error');
    }
}

function showMemberPairing(d) {
    hideServiceAdded();
    document.getElementById('member-invite').value = '';
    const vault = d.services ? d.services.vault === 'ok' : d.vault;
    const home = d.services ? d.services.home === 'ok' : d.home;
    _memberSheet = {
        name: d.name || d.user,
        password: d.password,
        files: { url: d.url, user: d.user },
        vault: vault ? { url: d.vault_url, email: d.vault_email } : null,
        home: home ? { url: d.home_url, user: d.user } : null,
        needsMeshApp: !!d.needs_mesh_app,
    };
    document.getElementById('member-pair-who').textContent = _memberSheet.name;
    document.getElementById('member-secret').hidden = !d.password;
    document.getElementById('member-pass').textContent = d.password || '';
    document.getElementById('member-mesh').hidden = !d.needs_mesh_app;
    document.getElementById('member-network').textContent = d.needs_mesh_app
        ? 'Install Tailscale, sign in with your own account and accept the share link. Keep Tailscale on and test with Wi-Fi off.'
        : 'Connect to your home Wi-Fi. These addresses only work at home. Ask the owner for the HomeBrain certificate if needed.';
    if (d.needs_mesh_app) {
        document.getElementById('member-machine').textContent = new URL(d.url).hostname.split('.')[0];
        checkMemberAccess();
    }

    const steps = document.getElementById('member-steps');
    steps.replaceChildren();
    function step(title, instruction, address, login) {
        const row = document.createElement('label');
        row.innerHTML = '<input type="checkbox"> <strong></strong><span></span>';
        row.querySelector('strong').textContent = title;
        row.querySelector('span').textContent = instruction;
        if (address) {
            const line = document.createElement('code');
            line.textContent = address + ' · ' + login;
            row.append(line);
        }
        steps.append(row);
    }
    step('Files', 'Sign in to Nextcloud and open a file or folder.', d.url, d.user);
    if (d.qr) {
        const qr = document.createElement('img');
        qr.id = 'member-qr';
        qr.alt = 'Nextcloud login QR code';
        qr.src = d.qr;
        steps.append(qr);
        qr.insertAdjacentHTML('afterend', '<p class="hint">Or scan this code from the Nextcloud login screen.</p>');
    }
    step('Photos', 'In Nextcloud, enable Auto Upload for the camera folder. Take a photo and check it appears in Files.');
    if (vault) step('Passwords', 'In Bitwarden, choose Self-hosted, enter the server URL, sign in and sync.', d.vault_url, d.vault_email);
    if (home) step('Smart home', 'In Home Assistant, enter the address manually and check that your devices appear.', d.home_url, d.user);
    updateMemberProgress();
    document.getElementById('member-pair').hidden = false;
    document.getElementById('member-pair-title').focus({ preventScroll: true });
    document.getElementById('member-pair').scrollIntoView({ block: 'start' });
}

function saveMemberSheet() {
    if (!_memberSheet || typeof downloadMemberSheet !== 'function') return;
    downloadMemberSheet(_memberSheet);
}

async function addMember(e) {
    e.preventDefault();
    const input = document.getElementById('member-name');
    const name = input.value.trim();
    if (!name) return;
    const services = ['files'];
    if (document.getElementById('member-svc-vault')?.checked) services.push('vault');
    if (document.getElementById('member-svc-home')?.checked) services.push('home');
    try {
        const res = await fetch('/api/household/members', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            credentials: 'include', body: JSON.stringify({ name, services }),
        });
        const d = await res.json();
        if (!res.ok) { hbToast(d.error || 'Could not add them.', 'error'); return; }
        input.value = '';
        const vaultCb = document.getElementById('member-svc-vault');
        const homeCb = document.getElementById('member-svc-home');
        if (vaultCb) vaultCb.checked = false;
        if (homeCb) homeCb.checked = false;
        showMemberPairing(d);
        if (d.services) {
            for (const [svc, st] of Object.entries(d.services)) {
                if (st !== 'ok') hbToast(`${svc}: ${st}`, 'error');
            }
        }
        loadHousehold();
        loadActivation();
    } catch (e) { hbToast('Could not add them — see the browser console.', 'error'); }
}

/* Give one person one more service, from the greyed chip on their row.

   Their password is not touched: this creates the account on the other
   service under the password they already use for Files. That is also why
   it does not end in a pairing sheet — there is nothing new to save, only
   an address to pass on. */
async function addMemberService(user, svc) {
    const nice = svc === 'vault' ? 'Vault' : 'Home Assistant';
    const ok = await hbConfirm({
        title: `Give ${user} ${nice}?`,
        body: 'Uses the password they already have for Files, so nothing they use today changes.',
        detail: svc === 'home'
            ? 'Home Assistant has no per-device permissions — they will be able to control every device.'
            : 'HomeBrain can reset this vault for them later, unless they change its password in the Bitwarden app.',
        confirm: 'Add',
    });
    if (!ok) return;

    const send = async (password) => {
        const body = { services: [svc] };
        if (password) body.password = password;
        const res = await fetch(`/api/household/members/${encodeURIComponent(user)}/services`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            credentials: 'include', body: JSON.stringify(body),
        });
        return { res, d: await res.json() };
    };
    try {
        let { res, d } = await send();
        if (res.status === 400 && (d.error || '').toLowerCase().includes('type the password')) {
            // No escrow blob. Usually a hand-made Nextcloud account, but not
            // always: a member the dashboard created before backup unlock was
            // on has no blob either, and telling that owner "HomeBrain did not
            // create this account" would be a plain lie. Say what is actually
            // known, and do not send them looking for a sheet that may never
            // have existed.
            const typed = await hbPrompt({
                title: `${user}'s password`,
                body: `HomeBrain does not have a password stored for them. `
                    + `Type the one they use for Files — it is checked before anything is created.`,
                label: 'Password',
                type: 'password',
                confirm: 'Add',
            });
            if (!typed) return;
            ({ res, d } = await send(typed));
        }
        if (!res.ok) { hbToast(d.error || 'Could not add that service.', 'error'); return; }
        const state = (d.services || {})[svc];
        if (state !== 'ok') {
            hbToast(`${svc}: ${state || 'could not be added'}`, 'error');
            loadHousehold();
            return;
        }
        showServiceAdded(user, svc, d);
        loadHousehold();
    } catch (e) { hbToast('Could not add that service.', 'error'); }
}

/* Where the new account lives. Not a pairing sheet — the password is
   unchanged — but a vault nobody can find is a vault nobody has, and its
   username is an email, not their uid.

   Tracks who the panel is describing so that adding vault and then home
   reads as two lines about one person, rather than the second address
   quietly overwriting the first. */
let _addedFor = null;                  // { user, svcs: [] }

function hideServiceAdded() {
    const box = document.getElementById('member-added');
    if (box) box.style.display = 'none';
    _addedFor = null;
}

function showServiceAdded(user, svc, d) {
    const box = document.getElementById('member-added');
    const lines = document.getElementById('member-added-lines');
    if (!box || !lines) return;

    // Only one of these panels at a time. A pairing sheet on screen is about
    // a different person and a password that did change; leaving it up next
    // to this one invites reading the wrong password off the wrong notice.
    closeMemberSetup();

    if (!_addedFor || _addedFor.user !== user) {
        lines.textContent = '';
        _addedFor = { user, svcs: [] };
    }
    if (!_addedFor.svcs.includes(svc)) _addedFor.svcs.push(svc);

    const vault = svc === 'vault';
    const block = document.createElement('div');
    if (lines.children.length) block.className = 'mt';
    const head = document.createElement('div');
    head.textContent = vault ? 'Vault' : 'Home Assistant';
    const addr = document.createElement('div');
    addr.textContent = `Address: ${(vault ? d.vault_url : d.home_url) || 'on this box'}`;
    const who = document.createElement('div');
    who.textContent = `Username: ${vault ? (d.vault_email || '') : user}`;
    block.append(head, addr, who);
    lines.appendChild(block);

    const names = _addedFor.svcs.map(x => (x === 'vault' ? 'the Vault' : 'Home Assistant'));
    document.getElementById('member-added-head').textContent =
        `${user} now has ${names.join(' and ')}.`;
    box.style.display = '';
}

async function repairMember(user) {
    if (!await hbConfirm({
        title: `Issue a new password for ${user}?`,
        body: 'Their password changes on every service they already have. They need this new code to sign in on a computer. Phones paired earlier keep working — each holds its own app password — so this does not cut off a lost phone. For a lost phone, see Storage & devices.',
        confirm: 'New password',
    })) return;
    try {
        const res = await fetch(`/api/household/members/${encodeURIComponent(user)}/password`,
            { method: 'POST', credentials: 'include' });
        const d = await res.json();
        if (!res.ok) { hbToast(d.error || 'Could not issue a password.', 'error'); return; }
        showMemberPairing(d);
        if (d.services && d.services.vault && d.services.vault !== 'ok') {
            hbToast(d.services.vault, 'error');
        }
    } catch (e) { hbToast('Could not issue a password.', 'error'); }
}

async function removeMember(user, name, hasVault) {
    const vaultNote = hasVault
        ? ' Their vault and everything in it is gone forever — a forgotten password can be reset, a deleted account cannot.'
        : '';
    if (!await hbConfirm({
        title: `Remove ${name}?`,
        body: `Deletes ${user}'s account, their assistant and everything in their files on this box.${vaultNote} This cannot be undone.`,
        detail: _household.flags.needs_mesh_app ? 'Revoke their Tailscale share separately in Machines.' : '',
        confirm: 'Remove', danger: true, requireText: 'REMOVE',
    })) return;
    try {
        const res = await fetch(`/api/household/members/${encodeURIComponent(user)}`,
            { method: 'DELETE', credentials: 'include' });
        const d = await res.json();
        if (!res.ok) { hbToast(d.error || 'Could not remove them.', 'error'); return; }
        hbToast(`${name} removed.`);
        if (_memberSheet?.files.user === user) closeMemberSetup();
        if (_addedFor && _addedFor.user === user) hideServiceAdded();
        loadHousehold();
    } catch (e) { hbToast('Could not remove them.', 'error'); }
}

async function setupFtp(e) {
    e.preventDefault();
    const ncUser = document.getElementById('ftp-nc-user').value || 'admin';
    const ftpUser = document.getElementById('ftp-user').value;
    const ftpPass = document.getElementById('ftp-pass').value;
    if (!ftpUser || !ftpPass) { hbToast('FTP user and password are required.', 'error'); return; }

    if (!await hbConfirm({
        title: 'Create FTP user?',
        body: `"${ftpUser}" will upload into the Nextcloud account "${ncUser}".`,
        confirm: 'Create',
    })) return;
    triggerAction('/api/ftp/setup', 'FTP Setup', { nc_user: ncUser, ftp_user: ftpUser, ftp_pass: ftpPass });
    document.getElementById('ftp-pass').value = '';
    setTimeout(loadFtpUsers, 3000);
}

async function deleteFtpUser(user) {
    if (!await hbConfirm({
        title: `Delete FTP user "${user}"?`,
        body: 'Any camera uploading with these credentials will stop working.',
        confirm: 'Delete', danger: true,
    })) return;
    triggerAction('/api/ftp/delete', 'Delete FTP User', { ftp_user: user });
    setTimeout(loadFtpUsers, 3000);
}

let _netInfo = null;
let _netCountdownTimer = null;

async function loadNetworkStatus() {
    const statusEl = document.getElementById('net-status');
    if (!statusEl) return;
    try {
        const res = await fetch('/api/network/info', { credentials: 'include' });
        const n = await res.json();
        if (n.error) { statusEl.textContent = 'Network status unavailable: ' + n.error; return; }
        _netInfo = n;

        const isStatic = (n.method === 'manual');
        statusEl.innerHTML = `Current address <code>${n.ip}</code> ` +
            `<span class="muted">— ${isStatic ? 'fixed' : 'automatic (DHCP)'}</span>`;

        const host = document.getElementById('ftp-recipe-host');
        if (host) host.textContent = n.ip;
        const warn = document.getElementById('ftp-recipe-warn');
        if (warn) warn.style.display = isStatic ? 'none' : 'block';

        document.getElementById('net-pin-form').style.display = 'flex';
        const ipInput = document.getElementById('net-ip');
        if (document.activeElement !== ipInput) ipInput.value = n.suggested || n.ip;
        document.getElementById('net-dhcp-btn').style.display = isStatic ? 'inline-block' : 'none';

        // If a change is awaiting confirmation (e.g. we just reconnected at
        // the new address), surface the confirm panel automatically.
        if (n.pending) showConfirmPanel(n.ip, null);
    } catch (e) {
        statusEl.textContent = 'Network status unavailable (offline?).';
    }
}

function showConfirmPanel(newIp, revertSeconds) {
    document.getElementById('net-confirm').style.display = 'block';
    document.getElementById('net-confirm-msg').innerHTML =
        `The box is now reachable at <a href="http://${newIp}/"><code>${newIp}</code></a>. ` +
        `Choose <b>Keep this address</b> to make it permanent. If you don't, it reverts to DHCP automatically.`;
    if (_netCountdownTimer) clearInterval(_netCountdownTimer);
    if (revertSeconds) {
        let left = revertSeconds;
        const cd = document.getElementById('net-countdown');
        const tick = () => {
            cd.textContent = left > 0 ? `auto-revert in ${left}s` : 'reverting…';
            if (left-- <= 0) clearInterval(_netCountdownTimer);
        };
        tick();
        _netCountdownTimer = setInterval(tick, 1000);
    }
}

async function pinNetwork() {
    const ip = document.getElementById('net-ip').value.trim();
    if (!_netInfo) return;
    if (!await hbConfirm({
        title: `Pin this box to ${ip}?`,
        body: `The box's address changes immediately. Reconnect at http://${ip}/ and choose "Keep this address" within about 3 minutes, or it reverts to DHCP on its own.`,
        detail: `Remember to point your camera's FTP server at ${ip} afterwards.`,
        confirm: 'Pin address',
    })) return;

    const body = { ip, prefix: _netInfo.prefix || '24', gateway: _netInfo.gateway, dns: _netInfo.dns, revert: 180 };
    try {
        const res = await fetch('/api/network/pin', {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const data = await res.json();
        if (!res.ok) { hbToast('Could not pin address: ' + (data.error || res.status), 'error'); return; }
        showConfirmPanel(data.new_ip, data.revert_seconds);
        // The current page may lose the box when the IP flips; nudge the user over.
        setTimeout(() => { window.location.href = data.new_url; }, (data.revert_seconds > 20 ? 6000 : 3000));
    } catch (e) {
        // Expected: the connection may drop as the IP changes. Guide the user.
        showConfirmPanel(ip, body.revert);
    }
}

async function confirmNetwork() {
    try {
        const res = await fetch('/api/network/confirm', { method: 'POST', credentials: 'include' });
        const data = await res.json();
        if (!res.ok) { hbToast('Confirm failed: ' + (data.error || res.status), 'error'); return; }
        if (_netCountdownTimer) clearInterval(_netCountdownTimer);
        document.getElementById('net-confirm').style.display = 'none';
        document.getElementById('net-countdown').textContent = '';
        hbToast('Fixed address saved. Point your camera at this IP.');
        loadNetworkStatus();
    } catch (e) {
        hbToast('Confirm failed — are you connected to the box at its new address?', 'error');
    }
}

async function revertDhcp() {
    if (!await hbConfirm({
        title: 'Back to automatic addressing?',
        body: 'The box returns to DHCP and its IP may change again.',
        confirm: 'Use DHCP',
    })) return;
    try {
        await fetch('/api/network/dhcp', { method: 'POST', credentials: 'include' });
        hbToast('Reverting to DHCP. The box address may change.');
    } catch (e) { /* connection may drop as the IP changes */ }
}

async function loadSerialDevices() {
    const sel = document.getElementById('zigbee-device');
    if (!sel) return;
    try {
        const res = await fetch('/api/hardware/serial', { credentials: 'include' });
        const devices = await res.json();
        const currentRes = await fetch('/api/manager/zigbee', { credentials: 'include' });
        const activeDev = (await currentRes.json()).current || 'none';

        sel.innerHTML = '<option value="none">None</option>';
        if (!devices.length) {
            const opt = document.createElement('option');
            opt.disabled = true;
            opt.innerText = 'No USB devices found';
            sel.appendChild(opt);
        } else {
            devices.forEach(d => {
                const opt = document.createElement('option');
                opt.value = d;
                opt.innerText = d;
                sel.appendChild(opt);
            });
        }
        if (activeDev !== 'none' && !devices.includes(activeDev)) {
            const opt = document.createElement('option');
            opt.value = activeDev;
            opt.innerText = `${activeDev} (not plugged in)`;
            sel.appendChild(opt);
        }
        sel.value = activeDev;
    } catch (e) { /* silent */ }
}

async function updateZigbee() {
    triggerAction('/api/manager/zigbee', 'Zigbee Config', { device: document.getElementById('zigbee-device').value });
}

/* =====================================================================
   Backup & storage
   ===================================================================== */

async function loadDrives() {
    const el = document.getElementById('drive-list');
    if (!el) return;
    el.innerHTML = '<span class="skeleton sk-block"></span>';
    try {
        const res = await fetch('/api/drives', { credentials: 'include' });
        const drives = await res.json();
        if (!drives.length) {
            el.innerHTML = '<p class="faint small">No external drives found.</p>';
            return;
        }
        el.innerHTML = drives.map(d => `
            <div class="drive-row">
              <div class="row-main">
                <strong>${escapeHtml(d.path)}</strong>
                <span class="row-meta">${[d.size, d.model].map(v => (v || '').trim()).filter(Boolean).map(escapeHtml).join(' · ')}</span>
              </div>
              ${d.is_backup
                ? '<span class="status-badge status-running">Backup drive</span>'
                : d.is_nextcloud_data
                ? '<span class="status-badge status-running">Files drive</span>'
                : `<div class="row-actions">
                     <button class="btn-warning" onclick="mountDrive('${d.path}')">Mount</button>
                     <button class="btn-danger" onclick="formatDrive('${d.path}')">Format</button>
                     <button class="btn-danger" onclick="moveNcData('${d.path}')">Store files here</button>
                   </div>`}
            </div>`).join('');
    } catch (e) { el.innerHTML = '<p class="faint small">Error loading drives.</p>'; }
}

async function mountDrive(path) {
    if (!await hbConfirm({
        title: `Use ${path} as the backup drive?`,
        body: 'Existing data on the drive is kept.',
        confirm: 'Mount',
    })) return;
    triggerAction('/api/drives/mount', 'Mount Drive', { path });
}

async function formatDrive(path) {
    // One dialog with a typed confirmation, where this used to be a
    // confirm() immediately followed by a prompt().
    if (!await hbConfirm({
        title: 'Erase this drive?',
        body: `Every byte on ${path} will be destroyed. This cannot be undone.`,
        confirm: 'Erase drive', danger: true, requireText: 'FORMAT',
    })) return;
    await triggerAction('/api/drives/format', 'Format Drive', { path });
    setTimeout(loadDrives, 5000);   // refresh to show the new partition
}

async function moveNcData(path) {
    if (!await hbConfirm({
        title: 'Store your files on this drive?',
        body: `Everything on ${path} will be erased, then your Nextcloud files are copied onto it. `
            + 'A large library can take hours; Nextcloud goes offline only for the last, short pass. '
            + 'Leave the drive connected.',
        detail: 'If your files are already on a drive, that drive is left untouched as a spare copy '
            + 'once the move is verified. If they are on the internal disk, that space is reclaimed.',
        confirm: 'Move files', danger: true, requireText: 'MOVE',
    })) return;
    await triggerAction('/api/drives/nextcloud-data', 'Move Nextcloud Data', { path });
    showStorageLog();
}

async function moveNcDataInternal() {
    if (!await hbConfirm({
        title: 'Move your files back to the internal disk?',
        body: 'Your files are copied from the drive onto the box\'s own disk. Once that is verified '
            + 'and Nextcloud is serving from it, the drive is released and can be unplugged — it '
            + 'keeps its copy and nothing on it is erased.',
        detail: 'This only works if the internal disk has room for the whole library.',
        confirm: 'Move to internal disk', danger: true, requireText: 'MOVE',
    })) return;
    await triggerAction('/api/drives/nextcloud-data', 'Move Nextcloud Data', { internal: true });
    showStorageLog();
}

/* The move runs for hours and its only progress report is the storage log. */
function showStorageLog() {
    currentLogSource = 'storage';
    const sel = document.getElementById('log-selector');
    if (sel) sel.value = 'storage';
    openTab('logs');
}

async function loadNcStorage() {
    const el = document.getElementById('nc-storage');
    if (!el) return;
    const backBtn = document.getElementById('btn-nc-internal');
    try {
        const res = await fetch('/api/nextcloud/storage', { credentials: 'include' });
        const d = await res.json();
        // Offered only when there is something to move back, and never while
        // the drive is missing — that case needs the drive, not a migration.
        if (backBtn) backBtn.style.display = (d.external && !d.missing) ? 'inline-block' : 'none';
        if (d.missing) {
            el.innerHTML = `<strong>Your files drive is not connected.</strong> Nextcloud cannot start `
                + `without it and will not write a second copy to the internal disk. Reconnect `
                + `${escapeHtml(d.path)} and it comes back on its own.`;
            el.className = 'small notice notice-warning mt';
            return;
        }
        el.className = 'small faint mt';
        const where = d.external ? 'a dedicated drive' : 'the internal disk';
        el.textContent = d.total_gb === undefined
            ? `Your files live on ${where}: ${d.path}`
            : `Your files live on ${where}: ${d.path} — ${d.used_gb} of ${d.total_gb} GB used`;
    } catch (e) { el.textContent = ''; }
}

async function loadSystemStorage() {
    try {
        const res = await fetch('/api/system/storage', { credentials: 'include' });
        const d = await res.json();
        if (d.error) return;
        setMeter('sys-disk-bar', 'sys-disk-text', d.percent, `${d.used_gb} / ${d.total_gb} GB`);
        const note = document.getElementById('sys-disk-note');
        if (note) {
            note.textContent = d.models_count
                ? `${d.models_gb} GB of that is ${d.models_count} downloaded AI model`
                  + `${d.models_count === 1 ? '' : 's'} — the Assistant tab can remove the ones you are not using.`
                : '';
        }
    } catch (e) { /* silent */ }
}

async function loadDiskStats() {
    try {
        const res = await fetch('/api/backup/stats', { credentials: 'include' });
        const d = await res.json();
        if (d.mounted) {
            setMeter('disk-bar', 'disk-text', d.percent,
                `${d.used_gb} / ${d.total_gb} GB` + (d.internal ? ' · internal disk' : ''));
        } else {
            setMeter('disk-bar', 'disk-text', 0, 'Not mounted');
        }
        const cb = document.getElementById('internal-backup');
        if (cb) cb.checked = !!d.internal;
    } catch (e) { /* silent */ }
}

async function toggleInternalBackup(enabled) {
    const res = await fetch('/api/backup/internal', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
    });
    const d = await res.json().catch(() => ({}));
    if (!res.ok) hbToast(d.error || 'Could not change backup storage.', 'error');
    loadDiskStats();
}

async function loadBackupConfig() {
    try {
        const res = await fetch('/api/backup/config', { credentials: 'include' });
        const d = (await res.json()) || {};
        // Robust defaults if keys are missing.
        if (!d.retention) d.retention = 7;
        if (!d.hour) d.hour = 3;
        if (d.minute === undefined || d.minute === null) d.minute = 0;
        if (!d.day_week) d.day_week = '*';
        if (!d.day_month) d.day_month = '*';

        document.getElementById('bk-retention').value = d.retention;
        document.getElementById('bk-hour').value = d.hour;
        document.getElementById('bk-min').value = d.minute;

        let freq = 'daily';
        if (d.day_week !== '*') {
            freq = 'weekly';
            document.getElementById('bk-dow').value = d.day_week;
        } else if (d.day_month !== '*') {
            freq = 'monthly';
            document.getElementById('bk-dom').value = d.day_month;
        }
        document.getElementById('bk-freq').value = freq;
        updateFreqUI();
    } catch (e) { console.error('Failed to load backup config:', e); }
}

function updateFreqUI() {
    const freq = document.getElementById('bk-freq').value;
    document.getElementById('ui-dow').style.display = freq === 'weekly' ? 'block' : 'none';
    document.getElementById('ui-dom').style.display = freq === 'monthly' ? 'block' : 'none';
}

async function saveBackupConfig(e) {
    e.preventDefault();
    const freq = document.getElementById('bk-freq').value;
    const body = {
        retention: document.getElementById('bk-retention').value,
        hour: document.getElementById('bk-hour').value,
        minute: document.getElementById('bk-min').value,
        day_week: freq === 'weekly' ? document.getElementById('bk-dow').value : '*',
        day_month: freq === 'monthly' ? document.getElementById('bk-dom').value : '*',
    };
    const res = await fetch('/api/backup/config', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    if (res.ok) {
        hbToast('Backup schedule saved.');
        fetchHealth();
        loadActivation();
    } else {
        hbToast('Could not save the backup schedule.', 'error');
    }
}

async function runBackup() {
    triggerAction('/api/backup/now', 'Manual Backup', { strategy: document.getElementById('backup-strategy').value });
}

async function loadOffsiteConfig() {
    try {
        const res = await fetch('/api/backup/offsite', { credentials: 'include' });
        const d = await res.json();
        document.getElementById('os-enabled').checked = !!d.enabled;
        if (d.type) document.getElementById('os-type').value = d.type;
        document.getElementById('os-host').value = d.host || '';
        document.getElementById('os-user').value = d.user || '';
        document.getElementById('os-pass').value = '';
        document.getElementById('os-pass').placeholder = d.has_pass ? '(unchanged)' : '';
        document.getElementById('os-path').value = d.path || '';
        document.getElementById('os-keep').value = d.keep || 3;
        updateOffsiteUI();
    } catch (e) { /* silent */ }
}

async function loadOffsiteStatus() {
    const el = document.getElementById('os-sync-status');
    if (!el) return;
    const meter = document.getElementById('os-progress');
    const inv = document.getElementById('os-inventory');
    const hide = () => {
        el.style.display = 'none';
        if (meter) meter.style.display = 'none';
        if (inv) inv.style.display = 'none';
    };
    try {
        const res = await fetch('/api/backup/offsite/status', { credentials: 'include' });
        const d = await res.json();
        if (!d.configured) { hide(); return; }
        el.style.display = '';
        el.style.color = '';
        // A full archive uploads for hours over a home uplink, so "in progress"
        // on its own is indistinguishable from a wedged transfer. The bar is
        // only drawn once rclone has reported a line for THIS run.
        const p = d.syncing ? d.progress : null;
        if (meter) meter.style.display = p ? '' : 'none';
        if (p) {
            document.getElementById('os-progress-text').textContent =
                `${p.done} / ${p.total} · ${p.percent}%`;
            // Not setMeter(): it reddens past 85%, which is the right signal
            // for a filling disk and the wrong one for an upload nearing done.
            document.getElementById('os-progress-bar').style.width = p.percent + '%';
        }
        if (d.syncing) {
            el.innerText = p
                ? `🔄 Off-site sync — ${p.speed}${p.eta ? `, ETA ${p.eta}` : ''}`
                : '🔄 Off-site sync starting…';
        } else if (d.last_sync_ts) {
            const when = new Date(d.last_sync_ts * 1000).toLocaleString();
            if (d.last_sync_ok) {
                el.innerText = `✅ Last synced ${when}`;
            } else {
                el.style.color = 'var(--danger)';
                el.innerText = `⚠️ Last sync failed (${when}) — check the backup log`;
            }
        } else {
            el.innerText = 'Not yet synced.';
        }
        if (inv) {
            const i = d.inventory;
            inv.style.display = i ? '' : 'none';
            if (i) {
                // Full archives are what off-site keeps (the last N). System
                // snapshots are local-only; leftover remote ones from older
                // versions still get counted until the next mirror removes them.
                const parts = [];
                if (i.fulls) parts.push(`${i.fulls} full backup${i.fulls === 1 ? '' : 's'}`);
                if (i.snapshots) parts.push(`${i.snapshots} leftover system snapshot${i.snapshots === 1 ? '' : 's'}`);
                inv.innerText = parts.length
                    ? `☁️ Stored off-site: ${parts.join(' · ')} · ${hbBytes(i.bytes)}`
                    : '☁️ Nothing stored off-site yet.';
            }
        }
    } catch (e) { hide(); }
}

function pollOffsiteStatusIfVisible() {
    const backupTab = document.getElementById('backup');
    if (backupTab && backupTab.classList.contains('active')) loadOffsiteStatus();
}

function updateOffsiteUI() {
    const labels = {
        sftp:   ['Host (host or host:port)', 'backup.example.com', 'Username', 'Password'],
        webdav: ['WebDAV URL', 'https://cloud.example.com/remote.php/dav/files/USER', 'Username', 'App password'],
        s3:     ['Endpoint URL', 'https://s3.example.com', 'Access key ID', 'Secret key'],
    }[document.getElementById('os-type').value];
    document.getElementById('os-host-label').innerText = labels[0];
    document.getElementById('os-host').placeholder = labels[1];
    document.getElementById('os-user-label').innerText = labels[2];
    document.getElementById('os-pass-label').innerText = labels[3];
    document.getElementById('os-path-label').innerText =
        document.getElementById('os-type').value === 's3' ? 'Bucket / prefix' : 'Remote folder';
}

async function saveOffsiteConfig(e) {
    e.preventDefault();
    const status = document.getElementById('os-status');
    const enabled = document.getElementById('os-enabled').checked;
    const body = {
        enabled,
        type: document.getElementById('os-type').value,
        host: document.getElementById('os-host').value,
        user: document.getElementById('os-user').value,
        pass: document.getElementById('os-pass').value,
        path: document.getElementById('os-path').value,
        keep: document.getElementById('os-keep').value,
    };
    status.style.color = '';
    status.innerText = 'Saving...';
    const res = await fetch('/api/backup/offsite', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    const d = await res.json().catch(() => ({}));
    if (!res.ok) {
        status.style.color = 'var(--danger)';
        status.innerText = d.error || 'Error saving settings.';
        return;
    }
    if (!enabled) {
        status.innerText = 'Off-site copy disabled.';
        loadActivation();
        return;
    }
    status.innerText = 'Testing connection...';
    const t = await fetch('/api/backup/offsite/test', { method: 'POST' });
    const td = await t.json().catch(() => ({}));
    if (t.ok) {
        status.style.color = 'var(--accent)';
        status.innerText = 'Connected — backups are copied off-site after each run.';
        document.getElementById('os-pass').value = '';
        document.getElementById('os-pass').placeholder = '(unchanged)';
        loadActivation();
    } else {
        status.style.color = 'var(--danger)';
        status.innerText = td.error || 'Connection test failed.';
    }
}

let replicaEnabled = false;

async function loadReplicaStatus() {
    const status = document.getElementById('replica-status');
    const btn = document.getElementById('replica-btn');
    if (!status) return;
    try {
        const res = await fetch('/api/backup/replica', { credentials: 'include' });
        const d = await res.json();
        if (!res.ok) throw new Error(d.error);
        replicaEnabled = !!d.enabled;
        if (replicaEnabled) {
            status.innerHTML = `<span class="status-badge status-running">Receiving</span> ` +
                `<span class="muted small">at <code>${d.url}</code> · ${d.used} used</span>`;
            btn.innerText = 'Disable and delete received archives';
            btn.className = 'btn-danger';
        } else {
            status.innerHTML = '<span class="muted small">Not enabled.</span>';
            btn.innerText = 'Enable';
            btn.className = '';
        }
        btn.disabled = false;
    } catch (e) {
        status.innerHTML = '<span class="muted small">Status unavailable.</span>';
    }
}

async function toggleReplica() {
    const btn = document.getElementById('replica-btn');
    if (replicaEnabled) {
        if (!await hbConfirm({
            title: 'Stop receiving backups?',
            body: 'This deletes the replica account and every archive received from the other HomeBrain.',
            detail: 'That box’s own local backups are unaffected.',
            confirm: 'Delete archives', danger: true, requireText: 'DELETE',
        })) return;
    }
    btn.disabled = true;
    const res = await fetch('/api/backup/replica', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: replicaEnabled ? 'disable' : 'enable' }),
    });
    const d = await res.json().catch(() => ({}));
    if (!res.ok) {
        hbToast(d.error || 'Operation failed.', 'error');
        btn.disabled = false;
        return;
    }
    const creds = document.getElementById('replica-creds');
    if (d.pass) {
        document.getElementById('replica-url').innerText = d.url;
        document.getElementById('replica-pass').innerText = d.pass;
        creds.style.display = 'block';
    } else {
        creds.style.display = 'none';
    }
    loadReplicaStatus();
}

let backupIndex = {};   // name -> {encrypted, ...} from /api/backups/list

async function loadBackups() {
    try {
        const res = await fetch('/api/backups/list', { credentials: 'include' });
        const list = await res.json();
        const localNames = new Set(list.map(b => b.name));

        // Archives on the off-site remote. Fetched separately because the
        // remote can be slow or down, and that must not stop the local list
        // from rendering. An archive already present locally is annotated
        // with offsite:true rather than skipped — the ☁️ marker below means
        // "this is off-site protected", not just "not on this drive". The
        // `remote` flag keeps its narrower original meaning (no local copy,
        // so restoring it means a download first) for confirmRestore below.
        let offsiteOnly = [];
        try {
            const rres = await fetch('/api/backups/offsite/list', { credentials: 'include' });
            if (rres.ok) {
                const rlist = await rres.json();
                if (Array.isArray(rlist)) {
                    const offsiteNames = new Set(rlist.map(b => b.name));
                    list.forEach(b => { b.offsite = offsiteNames.has(b.name) && !b.name.includes('_system_'); });
                    offsiteOnly = rlist.filter(b => !localNames.has(b.name) && !b.name.includes('_system_'))
                        .map(b => ({ ...b, remote: true, offsite: true }));
                }
            }
        } catch (e) { /* off-site listing is best-effort */ }

        const sel = document.getElementById('backup-list');
        sel.innerHTML = '';
        backupIndex = {};
        list.concat(offsiteOnly).forEach(b => {
            backupIndex[b.name] = b;
            const opt = document.createElement('option');
            opt.value = b.name;
            // Archives made before the last master-password change need that
            // old password — say so in the list rather than letting the user
            // discover it at the passphrase prompt.
            const stale = b.needs_old_passphrase ? ' — needs previous password' : '';
            const where = b.offsite ? '☁️ ' : '';
            opt.innerText = `${where}${b.encrypted ? '🔒 ' : ''}${b.name} (${b.type}, ${b.size})${stale}`;
            sel.appendChild(opt);
        });
    } catch (e) { /* silent */ }
}

async function confirmRestore() {
    const file = document.getElementById('backup-list').value;
    if (!file) return;
    const isRemote = !!(backupIndex[file] && backupIndex[file].remote);
    if (!await hbConfirm({
        title: 'Restore this snapshot?',
        body: `All current data is wiped and replaced with ${file}.`,
        detail: isRemote
            ? 'This archive lives only on your off-site remote. It is downloaded first, which can take a long time on a slow connection. This cannot be undone.'
            : 'This cannot be undone.',
        confirm: 'Restore', danger: true, requireText: 'RESTORE',
    })) return;

    const payload = { filename: file };
    if (isRemote) payload.source = 'offsite';
    if (backupIndex[file] && backupIndex[file].encrypted) {
        // Normally decrypts with the current master password. A passphrase is
        // only needed when the archive predates a password change — and we
        // know which archives those are, so don't make the user guess.
        const meta = backupIndex[file];
        const stale = meta.needs_old_passphrase;
        const unlock = meta.unlock || '';
        let body, label;
        // stale first: an off-site row is always reported as master_or_phrase
        // (its header cannot be read without fetching it), so checking unlock
        // first would swallow the pre-rotation warning entirely.
        if (stale) {
            body = 'This backup was made before your master password changed, so it needs the password that was in use back then — not your current one.'
                + (unlock === 'legacy' ? '' : ' If it was made after backup unlock was enabled, your recovery phrase opens it too.');
            label = 'Previous master password';
        } else if (unlock === 'master_or_phrase') {
            body = 'Leave this empty to use the current master password. You can also enter the recovery phrase, or a previous master password.';
            label = 'Passphrase (optional)';
        } else if (unlock === 'legacy') {
            body = 'This backup predates backup-unlock, so it needs the master password that was in use when it was made — the recovery phrase will not open it.';
            label = 'Previous master password';
        } else {
            body = 'Leave this empty to use the current master password. Only enter a passphrase if this backup was made before a master-password change.';
            label = 'Passphrase (optional)';
        }
        const pw = await hbPrompt({
            title: 'Archive passphrase',
            body,
            label,
            type: 'password',
            confirm: 'Restore',
            allowEmpty: true,
        });
        if (pw === null) return;      // cancelled
        if (pw) payload.passphrase = pw;
    }
    triggerAction('/api/restore', 'Restore', payload);
}

function loadOpenClawBackupStatus() {
    fetch('/api/openclaw/backup-status')
        .then(r => r.json())
        .then(data => {
            setStatus(document.getElementById('oc-backup-config-status'),
                data.config_present ? 'present' : 'missing');
            const sizeEl = document.getElementById('oc-backup-workspace-size');
            if (sizeEl) {
                sizeEl.textContent = data.workspace_size_mb !== null ? data.workspace_size_mb + ' MB' : 'Not found';
            }
            const warnEl = document.getElementById('oc-backup-size-warning');
            if (warnEl) warnEl.style.display = data.workspace_size_warning ? 'inline' : 'none';
            const inclEl = document.getElementById('oc-backup-include-workspace');
            if (inclEl) inclEl.checked = data.backup_workspace;
            const exclEl = document.getElementById('oc-backup-exclude-caches');
            if (exclEl) exclEl.checked = data.exclude_caches;
        })
        .catch(() => {});
}

function updateOpenClawBackupSetting(key, value) {
    fetch('/api/backup/openclaw-settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ [key]: value }),
    }).catch(() => {});
}

/* =====================================================================
   Actions, maintenance, updates
   ===================================================================== */

async function triggerAction(endpoint, name, body = {}) {
    try {
        const res = await fetch(endpoint, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        if (res.status === 401) { location.reload(); return; }
        const data = await res.json();
        // Accept both 'started' (async task) and 'success' (immediate).
        if (data.status === 'started' || data.status === 'success') {
            hbToast(data.message || `${name} started.`);
            pollTask();
        } else {
            hbToast(data.error || `${name} failed.`, 'error');
        }
    } catch (e) {
        console.error(e);
        hbToast('Request failed — see the browser console for details.', 'error');
    }
}

async function toggleMaintenance(mode) {
    await fetch('/api/maintenance/mode', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode }),
    });
    setTimeout(fetchStatus, 1000);
}

let pendingUpdateTarget = '';

function resetUpdateUI() {
    document.getElementById('update-msg').innerText = '';
    document.getElementById('btn-do-update').style.display = 'none';
}

async function checkManagerUpdate() {
    const btn = document.getElementById('btn-check-update');
    const msg = document.getElementById('update-msg');
    const doBtn = document.getElementById('btn-do-update');
    const channel = document.getElementById('update-channel').value;

    btn.disabled = true;
    btn.innerText = 'Checking…';
    msg.innerText = '';
    doBtn.style.display = 'none';

    try {
        const res = await fetch(`/api/manager/check_update?channel=${channel}`, { credentials: 'include' });
        const data = await res.json();
        pendingUpdateTarget = data.target_ref;
        msg.innerText = data.message;
        msg.style.color = data.available ? 'var(--accent)' : 'var(--text-dim)';
        if (data.available) {
            doBtn.style.display = 'inline-block';
            doBtn.innerText = `Install ${data.target_ref}`;
        }
    } catch (e) {
        msg.innerText = 'Check failed.';
        msg.style.color = 'var(--danger)';
    } finally {
        btn.disabled = false;
        btn.innerText = 'Check now';
    }
}

async function doManagerUpdate() {
    const channel = document.getElementById('update-channel').value;
    if (!await hbConfirm({
        title: `Update ${HB.productName} Manager?`,
        body: `Installs ${channel} ${pendingUpdateTarget}.`,
        detail: 'The interface restarts and this page reloads.',
        confirm: 'Install update',
    })) return;

    const res = await fetch('/api/manager/update', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ channel, target_ref: pendingUpdateTarget }),
    });
    const data = await res.json();
    if (data.status === 'started') {
        hbToast(data.message || 'Update started. This page reloads in 15 seconds.');
        pollTask();
        setTimeout(() => location.reload(), 15000);
    } else {
        hbToast('Update failed to start: ' + (data.error || 'unknown error'), 'error');
    }
}

async function rebootBox() {
    if (!await hbConfirm({
        title: 'Restart this box?',
        body: 'Finishes kernel and libc security updates. The dashboard drops for about a minute.',
        confirm: 'Restart',
        danger: true,
    })) return;
    await triggerAction('/api/system/reboot', 'Restart');
}

async function shutdownBox() {
    if (!await hbConfirm({
        title: 'Shut down this box?',
        body: 'Files, vault sync, home automations and the agent stay offline until you start it again. Wait until the fans stop before you cut the power.',
        confirm: 'Shut down',
        danger: true,
    })) return;
    await triggerAction('/api/system/poweroff', 'Shutdown');
}

/* =====================================================================
   Logs
   ===================================================================== */

function changeLogSource(val) {
    currentLogSource = val;
    pollLogs();
}

async function pollLogs() {
    const statusEl = document.getElementById('log-status');
    if (!statusEl) return;
    statusEl.innerText = 'Fetching…';
    try {
        const res = await fetch('/api/logs/' + currentLogSource, { credentials: 'include' });
        if (!res.ok) return;
        const txt = await res.text();
        if (txt !== rawLogData) {
            rawLogData = txt;
            renderLogs();
            statusEl.innerText = 'Updated ' + new Date().toLocaleTimeString();
        } else {
            statusEl.innerText = 'No changes';
        }
    } catch (e) { /* silent */ }
}

function renderLogs() {
    const div = document.getElementById('console-output');
    const showErr = document.getElementById('chk-error').checked;
    const showWarn = document.getElementById('chk-warn').checked;
    const showInfo = document.getElementById('chk-info').checked;
    const showDebug = document.getElementById('chk-debug').checked;

    let html = '';
    let total = 0;
    rawLogData.split('\n').forEach(line => {
        if (!line.trim()) return;
        total++;
        const upper = line.toUpperCase();
        let cssClass = 'log-debug';
        let visible = false;

        if (upper.includes('ERROR') || upper.includes('CRITICAL') ||
            upper.includes('EXCEPTION') || upper.includes('TRACEBACK')) {
            cssClass = 'log-error';
            visible = showErr;
        } else if (upper.includes('WARN')) {
            cssClass = 'log-warning';
            visible = showWarn;
        } else if (upper.includes('INFO')) {
            cssClass = 'log-info';
            visible = showInfo;
        } else {
            visible = showDebug;   // raw lines and stack traces
        }
        if (visible) html += `<div class="log-line ${cssClass}">${escapeHtml(line)}</div>`;
    });

    // A source can return plenty and still render nothing: journal and
    // container lines often carry no ERROR/WARN/INFO token, so every one of
    // them lands under "Debug / raw", which ships unchecked. Nextcloud and the
    // OpenClaw gateway are both like this. An empty console then reads as
    // "nothing happened" when it means "all of it is filtered" — say which.
    if (!html && total) {
        html = '<div class="log-line log-info">' +
               escapeHtml(`${total} lines hidden by the filters above — tick "Debug / raw" to see them.`) +
               '</div>';
    }

    div.innerHTML = html;
    div.scrollTop = div.scrollHeight;
}

/* =====================================================================
   Day-2 activation
   ===================================================================== */

async function loadActivation() {
    const card = document.getElementById('activation-card');
    if (!card) return;
    try {
        const r = await fetch('/api/activation', { credentials: 'include' });
        if (!r.ok) { card.style.display = 'none'; return; }
        const d = await r.json();
        const rows = d.remaining || [];
        if (!rows.length) {
            card.style.display = 'none';
            return;
        }
        const ids = rows.map(s => s.id);
        const lede = document.getElementById('activation-lede');
        if (lede) {
            if (ids.includes('recovery')) {
                lede.textContent = 'Write the recovery phrase down. It is shown only once.';
            } else if (ids.includes('telegram')) {
                lede.textContent = 'Pair Telegram first — then the agent can finish the rest from chat.';
            } else {
                lede.textContent = 'These jobs are still open.';
            }
        }
        const box = document.getElementById('activation-rows');
        if (!box) return;
        box.innerHTML = rows.map(s => {
            const skip = s.skip
                ? `<button onclick="activationSkip('${s.skip}')">${escapeHtml(s.skip_cta || 'Skip')}</button>`
                : '';
            const extra = s.id === 'phone'
                ? `<a class="link-out" href="/api/vault/local-ca">This box's certificate</a>`
                : '';
            return `<div class="row-item">
                <div class="row-main">
                  <strong>${escapeHtml(s.title)}</strong>
                  <span class="row-meta">${escapeHtml(s.detail)}</span>
                  ${extra}
                </div>
                <div class="row-actions">
                  <button class="btn-primary" onclick="return goTo('${s.tab}','${s.card}')">${escapeHtml(s.cta)}</button>
                  ${skip}
                </div>
              </div>`;
        }).join('');
        card.style.display = 'block';
    } catch (e) {
        card.style.display = 'none';
    }
}

async function activationSkip(step) {
    const costs = {
        offsite: 'If this box burns, the copy on it burns with it.',
        email: 'Your agent has no address of its own. You can still connect your own mailbox.',
        phone: 'Phones will show a certificate warning and cannot back up photos.',
    };
    if (!await hbConfirm({
        title: { offsite: 'Skip off-site copy?', email: 'Skip email?', phone: 'Skip phone setup?' }[step],
        body: costs[step] || '',
        confirm: 'Skip',
        danger: true,
    })) return;
    try {
        const r = await fetch('/api/activation/skip', {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ step }),
        });
        const d = await r.json().catch(() => ({}));
        if (!r.ok) { hbToast(d.error || 'Could not skip.', 'error'); return; }
        loadActivation();
    } catch (e) {
        hbToast('Could not skip.', 'error');
    }
}

/* =====================================================================
   Recovery phrase
   ===================================================================== */

async function loadRecoveryStatus() {
    const line = document.getElementById('recovery-status-line');
    const btn = document.getElementById('recovery-gen-btn');
    if (!line) return;
    try {
        const r = await fetch('/api/recovery/status', { credentials: 'include' });
        const d = await r.json();
        if (!d.wordlist_ok) {
            line.textContent = 'Recovery wordlist unavailable on this device — contact support.';
            if (btn) btn.disabled = true;
            const enable = document.getElementById('recovery-enable-unlock');
            if (enable) enable.style.display = 'none';
            return;
        }
        if (d.configured) {
            let when = '';
            if (d.created_at) {
                try { when = ' on ' + new Date(parseInt(d.created_at, 10) * 1000).toLocaleDateString(); } catch (e) {}
            }
            // Say the gap out loud. Signalling it by omitting a sentence means
            // an owner who never opens this card never learns their backups are
            // not phrase-openable.
            const unlock = d.backup_unlock
                ? ' Backups made from now on open with this phrase if the box is gone.'
                : ' It cannot open your encrypted backups yet.';
            line.textContent = `A recovery phrase is configured${when}.${unlock}`;
            if (btn) btn.textContent = 'Regenerate recovery phrase';
            const enable = document.getElementById('recovery-enable-unlock');
            if (enable) enable.style.display = d.backup_unlock ? 'none' : 'block';
        } else {
            line.textContent = 'No recovery phrase is set. Generate one now so you can recover access if you forget your master password.';
            if (btn) btn.textContent = 'Generate recovery phrase';
            const enable = document.getElementById('recovery-enable-unlock');
            if (enable) enable.style.display = 'none';
        }
    } catch (e) { /* leave the placeholder text */ }
}

async function regenerateRecovery() {
    const btn = document.getElementById('recovery-gen-btn');
    const msg = document.getElementById('recovery-msg');
    // Only confirm the destructive case (replacing a working phrase).
    // First-time generation is exactly what we're nudging the user to do.
    const replacing = btn && /regenerate/i.test(btn.textContent || '');
    if (replacing && !await hbConfirm({
        title: 'Generate a new recovery phrase?',
        body: 'Your previous phrase stops working immediately, including for backups made after it was generated.',
        confirm: 'Generate', danger: true,
    })) return;

    btn.disabled = true;
    msg.textContent = 'Generating…';
    try {
        const r = await fetch('/api/recovery/regenerate', { method: 'POST', credentials: 'include' });
        const d = await r.json();
        if (d.status === 'ok' && d.recovery_phrase) {
            document.getElementById('recovery-phrase-box').textContent = d.recovery_phrase;
            document.getElementById('recovery-reveal').style.display = 'block';
            msg.textContent = '';
            await loadRecoveryStatus();
            loadActivation();
        } else {
            msg.textContent = d.error || 'Failed to generate phrase';
        }
    } catch (e) {
        msg.textContent = 'Network error — try again';
    } finally {
        btn.disabled = false;
    }
}

async function enableBackupUnlock() {
    const msg = document.getElementById('recovery-msg');
    const input = document.getElementById('recovery-enable-phrase');
    const phrase = (input && input.value || '').trim();
    if (!phrase) {
        if (msg) msg.textContent = 'Enter your recovery phrase.';
        return;
    }
    if (msg) msg.textContent = 'Checking…';
    try {
        const r = await fetch('/api/recovery/enable-backup-unlock', {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ phrase }),
        });
        const d = await r.json();
        if (r.ok && d.status === 'ok') {
            if (input) input.value = '';
            if (msg) msg.textContent = d.message || 'Backup unlock enabled.';
            await loadRecoveryStatus();
        } else {
            if (msg) msg.textContent = d.error || 'Could not enable backup unlock.';
        }
    } catch (e) {
        if (msg) msg.textContent = 'Network error — try again';
    }
}

// The sheet builder itself lives in static/creds_sheet.js, shared with the
// setup handover page.
function downloadRevealedPhrase() {
    const phrase = document.getElementById('recovery-phrase-box').textContent.trim();
    if (phrase) downloadCredsSheet({ phrase });
}

// Rotation leaves the RECOVERY_* keys alone, so the phrase the owner already has
// still works — say so rather than reprinting a phrase we no longer hold. Ask
// first, though: a box provisioned while the wordlist was unavailable has no
// phrase at all, and promising one sends that owner hunting for something that
// was never generated.
async function downloadChangedPassword() {
    if (!mpChanged) return;
    let configured = false;
    try {
        const r = await fetch('/api/recovery/status', { credentials: 'include' });
        configured = !!(await r.json()).configured;
    } catch (e) { /* no promise is safer than a false one */ }
    downloadCredsSheet({ password: mpChanged, phraseUnchanged: configured });
    // The sheet is saved; stop holding the plaintext. The code this replaced
    // cleared the inputs immediately, and a dashboard tab stays open for hours.
    mpChanged = null;
    document.getElementById('mp-sheet').style.display = 'none';
}

/* =====================================================================
   Master password
   ===================================================================== */

async function suggestMasterPassword() {
    const msg = document.getElementById('mp-msg');
    try {
        const r = await fetch('/api/system/suggest-password', { credentials: 'include' });
        const d = await r.json();
        if (!d.password) { msg.textContent = d.error || 'Could not suggest a password'; return; }
        // Show it in the clear — it is useless to the user hidden behind dots,
        // and they have to copy it somewhere before submitting.
        for (const id of ['mp-new', 'mp-confirm']) {
            const el = document.getElementById(id);
            el.value = d.password;
            el.type = 'text';
        }
        msg.textContent = 'Suggested — save it somewhere before you submit.';
    } catch (e) {
        msg.textContent = 'Network error — try again';
    }
}

// Held between a confirmed rotation and the sheet being saved, then dropped.
let mpChanged = null;

// The rotation runs on a background thread, so `started` means launched, not
// succeeded — and it can still abort before any .env write (a MariaDB failure
// does exactly that). Revealing the sheet on the acknowledgement would hand the
// owner a freshly dated sheet naming a password the box never accepted, which
// is worse than no sheet at all. Fail closed: reveal only on an observed success.
async function rotationSucceeded(msg) {
    const deadline = Date.now() + 6 * 60 * 1000;
    let sawRunning = false;
    while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 2000));
        let d;
        try {
            const r = await fetch('/api/task_status', { credentials: 'include' });
            if (!r.ok) continue;
            d = await r.json();
        } catch (e) { continue; }
        if (d.status === 'running') { sawRunning = true; continue; }
        if (d.status === 'success') return true;
        if (d.status === 'error') { msg.textContent = d.message || 'Rotation failed — check the logs.'; return false; }
        // The status file returns to idle ~10s after a terminal state, so idle
        // after we have seen running means we missed the window. Say nothing
        // rather than guess which way it went.
        if (sawRunning) {
            msg.textContent = 'Rotation finished — check the log to confirm, then change it again to get a sheet.';
            return false;
        }
    }
    msg.textContent = 'Rotation is taking longer than expected — check the log.';
    return false;
}

async function changeMasterPassword() {
    const btn = document.getElementById('mp-submit');
    const msg = document.getElementById('mp-msg');
    const sheet = document.getElementById('mp-sheet');
    const current = document.getElementById('mp-current').value;
    const next = document.getElementById('mp-new').value;
    const confirm = document.getElementById('mp-confirm').value;

    if (!current || !next) { msg.textContent = 'Fill in your current and new password.'; return; }
    if (next !== confirm) { msg.textContent = 'The two new passwords do not match.'; return; }
    if (!await hbConfirm({
        title: 'Change the master password?',
        body: 'Every service on the device is re-credentialed. Existing encrypted backups will still '
            + 'need the old password, so keep it until the new backup finishes.',
        confirm: 'Change it',
    })) return;

    btn.disabled = true;
    msg.textContent = 'Rotating…';
    sheet.style.display = 'none';
    try {
        const r = await fetch('/api/system/master-password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'include',
            body: JSON.stringify({ current_password: current, new_password: next }),
        });
        const d = await r.json();
        if (d.status === 'started') {
            msg.textContent = d.message;
            for (const id of ['mp-current', 'mp-new', 'mp-confirm']) {
                const el = document.getElementById(id);
                el.value = '';
                el.type = 'password';
            }
            if (await rotationSucceeded(msg)) {
                mpChanged = next;
                sheet.style.display = 'block';
                msg.textContent = 'Rotation complete — save your updated sheet.';
            }
        } else {
            msg.textContent = d.error || 'Could not change the password';
        }
    } catch (e) {
        msg.textContent = 'Network error — try again';
    } finally {
        // Stays disabled for the whole rotation on purpose: a second attempt
        // would only earn a 409 from the busy-task guard.
        btn.disabled = false;
    }
}

/* =====================================================================
   Factory reset
   ===================================================================== */

async function showNuclearModal() {
    const confirmed = await hbModal({
        title: 'Permanent factory wipe',
        danger: true,
        wide: true,
        confirmLabel: 'Wipe everything',
        focus: '#nuclear-current-pw',
        build: (root, submit) => {
            root.innerHTML = `
                <div class="notice notice-danger" style="margin-bottom:14px;">
                  <strong>This permanently destroys:</strong>
                  <ul>
                    <li>All Nextcloud files and configuration</li>
                    <li>All Home Assistant automations and history</li>
                    <li>Your entire HomeBrain Vault — passwords, TOTP, attachments</li>
                    <li>OpenClaw agent memory, chats, and every integration</li>
                    <li>Downloaded AI models (by default)</li>
                    <li>Every secret and runtime state on this device</li>
                  </ul>
                </div>
                <p class="modal-detail">
                  Your backup drive (<code>/mnt/backup</code>) is not touched.
                  The device reboots when the wipe completes.
                </p>
                <label for="nuclear-current-pw">Current master password</label>
                <input type="password" id="nuclear-current-pw" autocomplete="current-password">
                <label for="nuclear-phrase">Type <code>DESTROY ALL DATA</code> to confirm</label>
                <input type="text" id="nuclear-phrase" class="mono" placeholder="DESTROY ALL DATA" autocomplete="off">
                <label class="check" style="margin-top:12px;">
                  <input type="checkbox" id="nuclear-wipe-models" checked>
                  <span>Delete downloaded AI models (saves 10–30 GB, needs re-download later)</span>
                </label>
                <label class="check" style="margin-top:8px;">
                  <input type="checkbox" id="nuclear-wipe-runtime">
                  <span>Also delete AI runtime binaries — forces a slow rebuild</span>
                </label>`;
            root.querySelector('#nuclear-phrase')
                .addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); submit(); } });

            return errEl => {
                const pw = root.querySelector('#nuclear-current-pw').value;
                const phrase = root.querySelector('#nuclear-phrase').value;
                if (!pw) {
                    errEl.textContent = 'Current master password is required.';
                    return null;
                }
                if (phrase !== 'DESTROY ALL DATA') {
                    errEl.textContent = 'Type "DESTROY ALL DATA" exactly to continue.';
                    return null;
                }
                return {
                    current_password: pw,
                    confirmation_phrase: phrase,
                    wipe_ai_models: root.querySelector('#nuclear-wipe-models').checked,
                    wipe_ai_runtime: root.querySelector('#nuclear-wipe-runtime').checked,
                };
            };
        },
    });
    if (!confirmed) return;

    try {
        const res = await fetch('/api/system/nuclear-reset', {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(confirmed),
        });
        const data = await res.json();
        if (res.ok && data.status === 'started') showNuclearProgressScreen();
        else hbToast(data.error || 'Factory reset could not start.', 'error');
    } catch (e) {
        hbToast('Network error — factory reset did not start.', 'error');
    }
}

function showNuclearProgressScreen() {
    stopPolling();
    const overlay = document.createElement('div');
    overlay.className = 'modal-backdrop';
    overlay.style.background = '#000';
    overlay.innerHTML = `
        <div style="text-align:center; max-width:520px; color:#fff;">
          <h2 style="color:#ff5555;">Factory reset in progress</h2>
          <p id="nuclear-progress-msg">Stopping all services and destroying data.<br>This takes 30–90 seconds.</p>
          <p style="opacity:0.7;">The device reboots automatically when complete.<br>Do not power it off.</p>
          <p class="mono" style="opacity:0.6; font-size:0.85em;">Status: <span id="nuclear-task-status">running</span></p>
        </div>`;
    document.body.appendChild(overlay);

    const poll = setInterval(async () => {
        try {
            const r = await fetch('/api/task_status', { credentials: 'include' });
            const s = await r.json();
            const msgEl = document.getElementById('nuclear-progress-msg');
            const stEl = document.getElementById('nuclear-task-status');
            if (s.status === 'success') {
                clearInterval(poll);
                if (msgEl) msgEl.innerHTML = 'Reset complete.<br>The device is rebooting now.';
                if (stEl) stEl.textContent = 'rebooting';
            } else if (s.status === 'error') {
                clearInterval(poll);
                if (msgEl) msgEl.textContent = 'An error occurred. Check the logs after reboot.';
            } else if (stEl) {
                stEl.textContent = s.status || 'running';
            }
        } catch (e) {
            clearInterval(poll);   // connection lost = reboot in progress
        }
    }, 1500);
}

/* --- self-test --- */

// Three outcomes, rendered as three different things. A check that could not
// run says so; it is never folded into the green count. "We could not tell you
// whether your backups work" is information the owner needs.
const SELFTEST_LOOK = {
    ok:   { badge: 'status-running', label: 'pass' },
    fail: { badge: 'status-stopped', label: 'FAIL' },
    skip: { badge: 'status-unknown', label: 'not checked' },
};

/* The button a self-test row can carry. Reports the outcome in place of the
   row's detail line rather than in an alert, so the answer stays attached to
   the question — and leaves the button gone on success, because the thing it
   offered to do is done. */
function selfTestAction(action, detail) {
    const btn = document.createElement('button');
    btn.className = 'btn-primary';
    btn.style.margin = '0 0 12px';
    btn.textContent = action.label;
    btn.onclick = () => {
        btn.disabled = true;
        btn.textContent = 'Working…';
        fetch(action.endpoint, { method: 'POST' })
            .then(r => r.json().then(d => ({ ok: r.ok, d })))
            .then(({ ok, d }) => {
                if (!ok) throw new Error(d.error || 'That did not work.');
                detail.textContent = d.message || 'Done. Run the self-test again to confirm.';
                detail.style.color = 'var(--accent)';
                btn.remove();
            })
            .catch(e => {
                detail.textContent = e.message;
                detail.style.color = 'var(--danger)';
                btn.disabled = false;
                btn.textContent = action.label;
            });
    };
    return btn;
}

function runSelfTest() {
    const btn = document.getElementById('btn-selftest');
    const summary = document.getElementById('selftest-summary');
    const rows = document.getElementById('selftest-rows');

    btn.disabled = true;
    btn.textContent = 'Running…';
    summary.textContent = 'Logging in to each service and reading the backups. This takes a moment.';
    summary.style.color = '';
    rows.innerHTML = '';

    fetch('/api/system/selftest', { method: 'POST' })
        .then(r => r.json())
        .then(data => {
            if (data.error) throw new Error(data.error);
            const checks = data.checks || [];
            checks.forEach(c => {
                const look = SELFTEST_LOOK[c.status] || SELFTEST_LOOK.skip;
                const row = document.createElement('div');
                row.className = 'stat-item';

                const name = document.createElement('span');
                name.textContent = c.name;

                const badge = document.createElement('span');
                badge.className = 'status-badge ' + look.badge;
                badge.textContent = look.label;

                row.append(name, badge);
                rows.appendChild(row);

                const detail = document.createElement('p');
                detail.className = 'small muted';
                detail.style.margin = '0 0 10px';
                detail.textContent = c.hint ? c.detail + ' — ' + c.hint : c.detail;
                rows.appendChild(detail);

                // A check that found something fixable carries its own fix, so
                // the owner is not sent to a settings page to work out which of
                // several passwords the row was talking about.
                if (c.action && c.action.endpoint && c.action.label) {
                    detail.style.margin = '0 0 6px';
                    rows.appendChild(selfTestAction(c.action, detail));
                }
            });

            const n = s => checks.filter(c => c.status === s).length;
            const parts = [`${n('ok')} passed`];
            if (n('fail')) parts.push(`${n('fail')} failed`);
            if (n('skip')) parts.push(`${n('skip')} not checked`);
            summary.textContent = parts.join(', ') + '.';
            summary.style.color = data.summary === 'fail' ? 'var(--danger)'
                : data.summary === 'skip' ? 'var(--warning)' : 'var(--accent)';
        })
        .catch(e => {
            summary.textContent = e.message || 'The self-test could not run.';
            summary.style.color = 'var(--danger)';
        })
        .finally(() => {
            btn.disabled = false;
            btn.textContent = 'Run self-test';
        });
}

/* --- boot --- */

init();
