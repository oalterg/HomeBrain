/* Tests for src/static/creds_sheet.js.
 *
 *   osascript -l JavaScript scripts/tests/test_creds_sheet.js     (from repo root)
 *   node scripts/tests/test_creds_sheet.js                        (same, in CI)
 *
 * JavaScriptCore via osascript is the only JS runtime on the development Mac —
 * no node, deno or bun — and it is the engine Safari runs, so it is the one that
 * matters locally. CI has node and not osascript, and a regression guard that
 * only fires on one developer's laptop is a guard that rots, so the handful of
 * runtime-specific calls below are abstracted rather than picking a side.
 * buildCredsSheet() itself is pure and takes its clock and hostname as
 * arguments, which is what lets it run anywhere at all.
 * See docs/plans/RECOVERY_SHEET.md §6.
 */

var IS_JXA = (typeof ObjC !== 'undefined');
if (IS_JXA) { ObjC.import('Foundation'); ObjC.import('stdlib'); }

var MODULE = 'src/static/creds_sheet.js';
var failures = 0;

function exit(code) { if (IS_JXA) { $.exit(code); } else { process.exit(code); } }

function readFile(path) {
    if (!IS_JXA) return require('fs').readFileSync(path, 'utf8');
    var s = $.NSString.stringWithContentsOfFileEncodingError(
        $(path), $.NSUTF8StringEncoding, null);
    if (!s) {
        console.log('FAIL  cannot read ' + path + ' — run from the repo root');
        exit(1);
    }
    return ObjC.unwrap(s);
}

function check(name, cond) {
    if (cond) { console.log('ok    ' + name); }
    else { console.log('FAIL  ' + name); failures++; }
}

eval(readFile(MODULE));

var DATE = new Date(2026, 7, 20, 9, 5);      // 2026-08-20 09:05, local
var PHRASE = 'wobble tundra deputy chrome amulet salsa';
var PW = 'correct-horse-battery-staple';

function sheet(opts) {
    return buildCredsSheet(Object.assign(
        { device: 'homebrain.local', date: DATE }, opts));
}

var both = sheet({ password: PW, phrase: PHRASE });
var phraseOnly = sheet({ phrase: PHRASE });
var pwOnly = sheet({ password: PW });
var changed = sheet({ password: PW, phraseUnchanged: true });

// --- 1-4: the conditional blocks ----------------------------------------
check('phrase-only omits the password line', phraseOnly.indexOf('Master password:') === -1);
check('phrase-only keeps the how-to-recover paragraph', phraseOnly.indexOf('Forgot your') !== -1);
check('phrase-only describes dead-box restore', phraseOnly.indexOf('If the box is gone') !== -1);
check('password-only omits the phrase line', pwOnly.indexOf('Recovery phrase:') === -1);
check('password-only drops the how-to-recover paragraph', pwOnly.indexOf('Forgot your') === -1);
check('password-only does not promise dead-box restore via phrase', pwOnly.indexOf('If the box is gone') === -1);
check('both carries the password', both.indexOf('Master password:  ' + PW) !== -1);
check('both carries the phrase', both.indexOf('Recovery phrase:  ' + PHRASE) !== -1);
check('phraseUnchanged states the phrase still works',
      changed.indexOf('Recovery phrase:  unchanged -- this change did not affect it.') !== -1);
// An owner who regenerated their phrase has a live phrase on a LATER sheet, so
// pointing them at "the sheet from setup" would aim them at a retired secret.
check('phraseUnchanged names no particular sheet', changed.indexOf('setup') === -1);
check('phraseUnchanged never prints a phrase', changed.indexOf(PHRASE) === -1);
check('phraseUnchanged drops the how-to-recover paragraph', changed.indexOf('Forgot your') === -1);
check('timestamp is hand-formatted, not locale-formatted',
      both.indexOf('Generated: 2026-08-20 09:05') !== -1);

// A sheet whose two adjacent lines disagree about the phrase is the one thing it
// must never be, so the options are mutually exclusive rather than additive.
var conflicted = sheet({ password: PW, phrase: PHRASE, phraseUnchanged: true });
check('a real phrase wins over the unchanged note',
      conflicted.indexOf(PHRASE) !== -1 && conflicted.indexOf('unchanged --') === -1);

// --- 5-6: the file is printable anywhere --------------------------------
var all = [both, phraseOnly, pwOnly, changed];
check('body is pure ASCII', all.every(function (t) { return /^[\x20-\x7e\r\n]*$/.test(t); }));
check('every newline is CRLF', all.every(function (t) { return !/[^\r]\n/.test(t); }));

// --- 7: filename --------------------------------------------------------
var fname = credsSheetFilename(DATE);
check('filename has second resolution', fname === 'homebrain-recovery-2026-08-20T09-05-00.txt');
check('filename shape', /^homebrain-recovery-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}\.txt$/.test(fname));
// The repeat that actually happens is a second click after the first save went
// unnoticed -- both land in the same minute.
check('two clicks in one minute get different names',
      credsSheetFilename(new Date(2026, 7, 20, 9, 5, 1)) !== fname);
check('filename leaks no secret', fname.indexOf(PW) === -1 && fname.indexOf('homebrain.local') === -1);

// --- member sheet -------------------------------------------------------
var MEMBER_PW = 'correct-horse-battery-staple-copper-wren';
var member = buildMemberSheet({
    name: 'Alex',
    password: MEMBER_PW,
    date: DATE,
    files: { url: 'https://nc.example.house', user: 'alex' },
    vault: { url: 'https://vault.example.house', email: 'alex@homebrain.local' },
    home: { url: 'https://ha.example.house', user: 'alex' },
});
var filesOnly = buildMemberSheet({
    name: 'Alex',
    password: MEMBER_PW,
    date: DATE,
    files: { url: 'https://nc.example.house', user: 'alex' },
});
check('member sheet carries the password', member.indexOf('Password:  ' + MEMBER_PW) !== -1);
check('member sheet names them', member.indexOf('HomeBrain -- Alex') !== -1);
check('member sheet lists files', member.indexOf('Files   https://nc.example.house') !== -1);
check('member sheet lists vault email', member.indexOf('alex@homebrain.local') !== -1);
check('member sheet lists home', member.indexOf('Home    https://ha.example.house') !== -1);
check('files-only omits vault line', filesOnly.indexOf('Vault') === -1);
check('member sheet is pure ASCII', /^[\x20-\x7e\r\n]*$/.test(member));
check('member sheet newlines are CRLF', !/[^\r]\n/.test(member));
check('member sheet tells them to ask the owner', member.indexOf('Ask the owner') !== -1);
check('member sheet says vault items survive a reset',
      member.indexOf('Saved vault items survive that reset') !== -1);
var mname = memberSheetFilename('Alex', DATE);
check('member filename has second resolution',
      mname === 'homebrain-alex-2026-08-20T09-05-00.txt');
check('member filename leaks no password', mname.indexOf(MEMBER_PW) === -1);

// --- 8: approved recovery-sheet wording ----------------------------------
// Original handover golden, updated for managed owner vault recovery.
function legacyBuild(handoverCreds) {
    const lines = [
        'HomeBrain — recovery sheet',
        `Generated: PINNED`,
        `Device:    homebrain.local`,
        '',
    ];
    if (handoverCreds.password) lines.push(`Master password:  ${handoverCreds.password}`);
    lines.push('See Household for the owner login in each service. Phone QR pairing requires a non-admin member.');
    if (handoverCreds.phrase) lines.push(`Recovery phrase:  ${handoverCreds.phrase}`);
    lines.push(
        '',
        'Keep this offline — print it, or put it on a USB stick. Anyone holding',
        'it can reset administrative access to this device and open encrypted',
        'backups made after backup-unlock was enabled.',
        '',
    );
    if (handoverCreds.phrase) lines.push(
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
    return lines.join('\n');
}

// Compare everything but the timestamp line, which changed format on purpose.
function comparable(text) {
    var lines = text.replace(/\r\n/g, '\n').replace(/—/g, '--').split('\n');
    lines.splice(1, 1);
    return lines.join('\n');
}

[['handover (both)', both, { password: PW, phrase: PHRASE }],
 ['phrase reveal', phraseOnly, { phrase: PHRASE }],
 ['wordlist-missing handover', pwOnly, { password: PW }]].forEach(function (c) {
    check('approved recovery sheet wording — ' + c[0],
          comparable(c[1]) === comparable(legacyBuild(c[2])));
});

// --- 8b: phone setup sheet for remote access ------------------------------
var PU = { nextcloud: 'https://hb.t.ts.net', vault: 'https://hb.t.ts.net:8443',
           homeassistant: 'https://hb.t.ts.net:10000', dashboard: 'https://hb.t.ts.net:4443' };
var when = new Date(2026, 10, 14, 9, 5, 7);
var priv = buildPhoneSheet({ name: 'hb.t.ts.net', urls: PU, short: ['http://hb/', 'http://hb/nc/'], home: ['hb.local', 'nc-hb.local'], isPublic: false, lockOn: true, date: when });
var pub = buildPhoneSheet({ name: 'hb.t.ts.net', urls: PU, isPublic: true, lockOn: false, date: when });
check('phone sheet is ASCII and CRLF', /^[\x00-\x7f]*$/.test(priv) && /^[\x00-\x7f]*$/.test(pub)
      && priv.indexOf('\r\n') > 0 && priv.replace(/\r\n/g, '').indexOf('\n') === -1);
check('phone sheet lists all four addresses', [priv, pub].every(function (t) {
    return Object.keys(PU).every(function (k) { return t.indexOf(PU[k]) !== -1; }); }));
check('private: the Tailscale step comes before any address',
      priv.indexOf('Install the Tailscale app') !== -1
      && priv.indexOf('Install the Tailscale app') < priv.indexOf(PU.nextcloud));
check('public: the apps are not told to install anything first',
      pub.indexOf('nothing extra on the phone') !== -1
      && pub.indexOf('Install the Tailscale app') > pub.indexOf(PU.dashboard));
check('short addresses are listed when the box has them',
      priv.indexOf('\r\n   hb/nc/\r\n') !== -1 && pub.indexOf('Short addresses') === -1);
check('the names at home are listed', priv.indexOf('\r\n   nc-hb.local\r\n') !== -1);
check('lock on: the approval step is on the sheet', priv.indexOf('Approve') !== -1);
check('lock off: no approval step', pub.indexOf('Approve') === -1);
check('phone sheet filename', phoneSheetFilename(when) === 'homebrain-phone-setup-2026-11-14T09-05-07.txt');
var ms = { name: 'Alex', password: 'pw', date: when, files: { url: PU.nextcloud, user: 'alex' } };
check('member sheet mentions Tailscale only when the apps are private',
      buildMemberSheet(ms).indexOf('Tailscale') === -1
      && buildMemberSheet(Object.assign({ needsMeshApp: true }, ms)).indexOf('Tailscale') !== -1);

// --- 9: saveCredsSheet's contract with the DOM ---------------------------
// Not a browser test — it cannot be, there is no browser here. It pins the two
// fixes from RECOVERY_SHEET.md F5.1/F5.2, which are otherwise unverifiable:
// the anchor must be in the document when clicked, and the object URL must NOT
// be revoked in the same task as the click.
// One ordered log, not a set of counters: counters would still pass if append
// and click were swapped, which is precisely the defect being guarded against.
var log = [], el = null, revoked = [], deferred = [], blob = null;
var Blob = function (parts, opts) { this.parts = parts; this.type = opts && opts.type; };
var URL = {
    createObjectURL: function (b) { blob = b; log.push('create'); return 'blob:test'; },
    revokeObjectURL: function (u) { revoked.push(u); log.push('revoke'); },
};
var document = {
    createElement: function () {
        el = { click: function () { log.push('click'); }, remove: function () { log.push('remove'); } };
        return el;
    },
    body: { appendChild: function (e) { log.push(e === el ? 'append' : 'append-wrong'); } },
};
var setTimeout = function (fn) { deferred.push(fn); };

saveCredsSheet(both, fname);

check('blob carries the sheet text', blob.parts[0] === both);
check('blob declares its charset', blob.type === 'text/plain;charset=utf-8');
check('anchor gets the filename', el.download === fname && el.href === 'blob:test');
check('append, then click, then remove — in that order',
      log.join(',') === 'create,append,click,remove');
check('object URL is not revoked in the click task', revoked.length === 0 && deferred.length === 1);
deferred[0]();
check('object URL is revoked once deferred',
      revoked[0] === 'blob:test' && log.join(',') === 'create,append,click,remove,revoke');

console.log(failures ? '\n' + failures + ' FAILED' : '\nall passed');
exit(failures ? 1 : 0);
