/* Shared credential-sheet builder.
 *
 * Loaded by the two pages that ever reveal a secret: the setup handover
 * (templates/installing.html) and Settings (templates/dashboard.html, via
 * static/dashboard.js). Both used to carry their own copy of this text; see
 * docs/plans/RECOVERY_SHEET.md F1.
 *
 * Client-side by necessity, not preference: the new master password typed in
 * Settings exists only in the browser form, and the device keeps nothing but a
 * scrypt hash of the recovery phrase. A server-side builder would serve two of
 * the three surfaces and need a new secret round trip for the third (D4).
 *
 * buildCredsSheet is pure — no DOM, no globals, no clock — so
 * scripts/tests/test_creds_sheet.js can exercise it under JavaScriptCore
 * (osascript -l JavaScript), which is the only JS runtime available here.
 */

function _hbSheetParts(date) {
    const pad = (n) => String(n).padStart(2, '0');
    return {
        day: `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`,
        hh: pad(date.getHours()),
        mm: pad(date.getMinutes()),
        ss: pad(date.getSeconds()),
    };
}

// Second resolution, not day: two sheets generated on one day would otherwise
// collide into "…(1).txt" with nothing in the name to say which is current. The
// repeat that actually happens is a second click on the same button after the
// first save went unnoticed, so minutes are not fine enough.
function credsSheetFilename(date) {
    const p = _hbSheetParts(date);
    return `homebrain-recovery-${p.day}T${p.hh}-${p.mm}-${p.ss}.txt`;
}

function memberSheetFilename(name, date) {
    const p = _hbSheetParts(date);
    const slug = String(name || 'member').toLowerCase()
        .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'member';
    return `homebrain-${slug}-${p.day}T${p.hh}-${p.mm}-${p.ss}.txt`;
}

/* Returns the sheet body. ASCII only and CRLF terminated on purpose: this file
 * exists to be opened by an unknown text editor and printed, possibly from a
 * machine the owner does not control. The timestamp is formatted by hand rather
 * than with toLocaleString() for the same reason — modern ICU emits a narrow
 * no-break space (U+202F) inside en-US times, which is neither ASCII nor
 * something anyone would notice until a printout looked wrong. */
function buildCredsSheet({ password, phrase, device, date, phraseUnchanged, ownerVault }) {
    const p = _hbSheetParts(date);
    const lines = [
        'HomeBrain -- recovery sheet',
        `Generated: ${p.day} ${p.hh}:${p.mm}`,
        `Device:    ${device}`,
        '',
    ];
    if (password) lines.push(`Master password:  ${password}`);
    if (ownerVault) lines.push(`Owner vault: ${ownerVault.email || 'not linked'} -- ${ownerVault.status}`);
    lines.push('See Household for the owner login in each service. Phone QR pairing requires a non-admin member.');
    // Mutually exclusive: a sheet that stated both would contradict itself about
    // what the owner's phrase is, which is the one thing it must never do.
    if (phrase) lines.push(`Recovery phrase:  ${phrase}`);
    // Set when the sheet was produced by a deliberate password change. Rotation
    // leaves the phrase untouched, so whichever sheet holds it is still good --
    // deliberately not "the sheet from setup", because an owner who has since
    // regenerated would be sent back to a phrase the box already retired.
    else if (phraseUnchanged) lines.push(
        'Recovery phrase:  unchanged -- this change did not affect it.');
    lines.push(
        '',
        'Keep this offline -- print it, or put it on a USB stick. Anyone holding',
        'it can reset administrative access to this device and open encrypted',
        'backups made after backup-unlock was enabled.',
        '',
    );
    // Only promise the recovery flow when a phrase is actually on the sheet:
    // setup falls back to a password-only handover when the wordlist is
    // unavailable, and telling that user to "enter the phrase" sends them
    // looking for something they were never given.
    if (phrase) lines.push(
        'To use the recovery phrase: open the Dashboard, click "Forgot your',
        'password?", enter the phrase and choose a new master password.',
        'If the box is gone: plug the backup drive into a new HomeBrain, tick',
        '"Restore system", and enter this phrase (or the master password).',
        'An off-site copy works the same way if you have one.',
        '',
    );
    lines.push(
        'Admin access covers the Dashboard, Nextcloud and Home Assistant.',
        'Managed owner vaults participate in password changes and recovery.',
        'Independently managed vaults keep their own password.',
        '',
    );
    return lines.join('\r\n');
}

// Android only: Tailscale can leave single apps out. The browser then works and
// the app does not, which looks like a wrong address.
const MESH_SPLIT_HINT = [
    'Android: does an app fail while the browser works? In Tailscale, open',
    'Settings, App split tunneling, and make sure the app is not excluded.',
];

function buildMemberSheet({ name, password, date, files, vault, home, needsMeshApp }) {
    const p = _hbSheetParts(date);
    const who = name || (files && files.user) || 'member';
    const lines = [
        `HomeBrain -- ${who}`,
        `Generated: ${p.day} ${p.hh}:${p.mm}`,
        `Password:  ${password}`,
        '',
    ];
    if (files && files.url) {
        lines.push(`Files   ${files.url}        user ${files.user}     (or scan the code)`);
    }
    if (vault && vault.url) {
        lines.push(`Vault   ${vault.url}     ${vault.email}`);
    }
    if (home && home.url) {
        lines.push(`Home    ${home.url}        user ${home.user}`);
    }
    if (needsMeshApp) lines.push(
        '',
        'These addresses need the Tailscale app on your phone,',
        'switched on. Sign in to it with your own account, then open the share',
        'link the owner sends you and accept.',
        ...MESH_SPLIT_HINT,
    );
    lines.push(
        '',
        'Forgot it? Ask the owner -- they can issue a new one from the dashboard.',
        'Saved vault items survive that reset, unless you changed the vault',
        'password yourself in the Bitwarden app.',
        '',
    );
    return lines.join('\r\n');
}

/* Phone setup for remote access over the owner's private network. No secret on
 * it: addresses and steps only, so it can be passed to a household member.
 * Pure, like the builders above. */
function phoneSheetFilename(date) {
    const p = _hbSheetParts(date);
    return `homebrain-phone-setup-${p.day}T${p.hh}-${p.mm}-${p.ss}.txt`;
}

function buildPhoneSheet({ name, urls, short, home, isPublic, lockOn, date }) {
    const p = _hbSheetParts(date);
    const u = urls || {};
    const lines = [
        'HomeBrain -- phone setup, away from home',
        `Generated: ${p.day} ${p.hh}:${p.mm}`,
        `Device:    ${name || ''}`,
        '',
    ];
    const join = [
        '1. Install the Tailscale app from the App Store or Play Store.',
        '2. Sign in. The owner uses the account this box was connected with.',
        '   Anyone else signs in with their own Google, Apple or Microsoft',
        '   account, then opens the share link the owner sends and accepts.',
    ];
    if (lockOn) join.push(
        "3. A phone on the owner's own account: approve it in the Dashboard,",
        '   Connectivity, Remote access, Approve. Other people skip this step.',
        '4. Leave Tailscale switched on.');
    else join.push('3. Leave Tailscale switched on.');
    join.push(...MESH_SPLIT_HINT.map(l => `   ${l}`));
    if (isPublic) {
        lines.push(
            'The three apps below have a public address. They work from anywhere',
            'with nothing extra on the phone.',
            '');
    } else {
        lines.push(
            'Every address below is on a private network. A phone reaches them',
            'only with the Tailscale app switched on. Do this first:',
            '', ...join, '');
    }
    lines.push(
        'Files (Nextcloud app)',
        `   Server address:  ${u.nextcloud || ''}`,
        '   Or scan the pairing code: Dashboard, Household.',
        '',
        'Passwords (Bitwarden app)',
        '   On the login screen choose "Self-hosted" and enter:',
        `   Server URL:      ${u.vault || ''}`,
        '',
        'Home (Home Assistant app)',
        '   Choose "Enter address manually":',
        `   Address:         ${u.homeassistant || ''}`,
        '',
        'Dashboard and chat (owner only, any browser)',
        `   ${u.dashboard || ''}`,
    );
    if (short && short.length) lines.push(
        '',
        'Short addresses (owner only, any browser, with Tailscale on)',
        ...short.map(s => `   ${s.replace('http://', '')}`),
        '   Keep the last slash, or the browser may search for it.',
    );
    if (isPublic) lines.push(
        '   The dashboard is never public. To open it away from home:',
        '', ...join);
    lines.push(
        '',
        'At home these names also work, with or without Tailscale:',
        ...(home || []).map(h => `   ${h}`),
        '',
    );
    return lines.join('\r\n');
}

function saveCredsSheet(text, filename) {
    const url = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' }));
    const a = Object.assign(document.createElement('a'), { href: url, download: filename });
    // Firefox has historically ignored a programmatic click on an anchor that is
    // not in the document, and cancelled the transfer when the object URL was
    // revoked in the same task as the click. Both are cheap to avoid.
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
}

// The one call site both pages use. Everything impure lives here and above.
function downloadCredsSheet(opts) {
    const date = new Date();
    saveCredsSheet(
        buildCredsSheet(Object.assign({}, opts, { device: location.hostname, date })),
        credsSheetFilename(date));
}

function downloadMemberSheet(opts) {
    const date = new Date();
    saveCredsSheet(
        buildMemberSheet(Object.assign({}, opts, { date })),
        memberSheetFilename(opts.name || (opts.files && opts.files.user), date));
}

function downloadPhoneSheet(opts) {
    const date = new Date();
    saveCredsSheet(buildPhoneSheet(Object.assign({}, opts, { date })), phoneSheetFilename(date));
}
