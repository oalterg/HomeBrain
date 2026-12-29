/**
 * Lends the agent's browser to a person, for a sign-in or an "I am human" box.
 *
 * All sessions share one X display without a window manager, so one person at a
 * time has it. While it is lent, everybody else's windows sit off screen and
 * scripts/mcp-browser.py keeps the other agents out. src/browser_view.py shows
 * the display to whoever holds the link. State is in memory: it ends with the
 * browser, like the logins.
 *
 *   GET    /handover                          who has it: { userId, token, until } or {}
 *   PUT    /handover  { userId, tabId, token } lend userId's session, with this tab in front
 *   POST   /handover/view   { width, height } fit the windows to the holder's screen
 *   POST   /handover/enter  { userId }        an agent wants its browser: ends its own
 *                                             handover, 423 during somebody else's
 *   DELETE /handover        the person is done
 */
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

const LEND_MINUTES = 30;
const LOGIN_MINUTES = 1440; // keep a signed-in session this long after its last use
const OFF_SCREEN = 4000;
const MIN = { width: 500, height: 400 }; // Firefox makes no smaller window
const MAX = { width: 1600, height: 1000 };
const PASSWORDS = 'input[type=password], input[autocomplete$="-password"]';

const run = promisify(execFile);
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
const within = (ms, promise) => Promise.race([promise, sleep(ms)]).catch(() => undefined);
const clamp = (value, min, max) => Math.round(Math.min(max, Math.max(min, Number(value) || min)));

export function register(app, ctx) {
  const { sessions, events, config, log, normalizeUserId, findTab } = ctx;
  const signedIn = new Set();
  let display = '';
  let lent = null;

  events.on('browser:launched', (e) => { display = e.display; });
  events.on('session:destroyed', ({ userId }) => {
    signedIn.delete(userId);
    if (lent?.userId === userId) serial(end).catch(() => {});
  });

  const x = async (...args) => {
    const { stdout } = await run('xdotool', args, { env: { PATH: process.env.PATH, DISPLAY: display }, timeout: 5000 });
    return stdout.split('\n').filter(Boolean);
  };
  // Bottom to top, as X stacks them. The first one is the empty background.
  const windows = async () => (await x('search', '--onlyvisible', '--maxdepth', '1', '--name', '')).slice(1);
  /** The lent session's pages, the one in front last. */
  const pages = () => {
    const all = sessions.get(lent?.userId)?.context.pages() ?? [];
    return all.sort((a, b) => (a === lent.front) - (b === lent.front));
  };

  // A pop-up can close at any moment, so these two do not throw.
  const move = (id, left, top) => x('windowmove', id, String(left), String(top)).catch(() => {});
  const geometry = async (id) => Object.fromEntries((await x('getwindowgeometry', '--shell', id).catch(() => []))
    .map((line) => line.split('=')).map(([key, value]) => [key, Number(value)]));

  /** Which X window shows which page. Playwright does not say, so every window
   *  goes to a place of its own, and each page tells where it is. Camoufox
   *  makes up screenX, but mozInnerScreenX is real. Tabs can share a window. */
  async function locate(ids) {
    for (const [i, id] of ids.entries()) await move(id, OFF_SCREEN + 10 * i, 0);
    const at = new Map();
    for (const page of pages()) {
      await within(3000, page.bringToFront());
      for (let i = 0; i < 20 && !at.has(page); i++) {
        const place = await within(3000, page.evaluate(() => mozInnerScreenX));
        const id = ids[(Math.round(place) - OFF_SCREEN) / 10];
        if (id) at.set(page, id); else await sleep(100);
      }
    }
    return at;
  }

  /** Show the lent session's windows in the size of the person's screen, the
   *  front page on top, and leave everybody else's off screen. */
  async function arrange() {
    const { before, view } = lent;
    const ids = await windows();
    for (const id of ids) if (!before.has(id)) before.set(id, await geometry(id));
    lent.at = await locate(ids);
    for (const [page, id] of lent.at) {
      await move(id, 0, 0);
      await x('windowraise', id).catch(() => {});
      if (view) await resize(page, id, view);
    }
  }

  /** Give a window this size through its page: Camoufox pins the page to its
   *  first size. For five seconds a new window springs back, hence the loop. */
  async function resize(page, id, { width, height }) {
    await within(3000, page.bringToFront()); // a tab behind another has no size
    for (let i = 0; i < 20; i++) {
      const top = await within(3000, page.evaluate(() => mozInnerScreenY));
      if (top === undefined || page.isClosed()) return;
      const bars = Math.round(top) - (await geometry(id)).Y;
      await within(5000, page.setViewportSize({ width, height: height - bars }));
      await sleep(300);
      const now = await geometry(id);
      if (now.WIDTH === width && now.HEIGHT === height) return;
    }
    log('warn', 'browser handover: the window keeps its size', { width, height });
  }

  /** Run fn on the password fields of every frame. */
  async function passwords(page, fn, arg) {
    const found = await Promise.all(page.frames().map((frame) =>
      within(3000, frame.locator(PASSWORDS).evaluateAll(fn, arg))));
    return found.flat().filter(Boolean);
  }

  async function begin(userId, front, token) {
    lent = { userId, front, token, until: Date.now() + LEND_MINUTES * 60_000, before: new Map(), at: new Map(), known: [], view: null };
    for (const page of pages()) lent.known.push(...await passwords(page, (els) => els.map((el) => el.value)));
    lent.timer = setTimeout(() => serial(end).catch(() => {}), LEND_MINUTES * 60_000);
    // A pop-up, such as "Sign in with Google", has to fit the screen too.
    lent.onPage = async (page) => {
      // After a pop-up, the keyboard goes to the page behind it.
      page.once('close', () => within(3000, pages().at(-1)?.bringToFront()));
      await sleep(500);
      await serial(async () => {
        if (!lent || page.isClosed()) return;
        lent.front = page;
        await arrange();
      }).catch(() => {});
    };
    sessions.get(userId).context.on('page', lent.onPage);
    await keep(userId, LEND_MINUTES);
    await arrange();
  }

  async function end() {
    if (!lent) return;
    const { userId, timer, onPage, before, at, known, view } = lent;
    clearTimeout(timer);
    sessions.get(userId)?.context.off('page', onPage);
    // The person's picture ends before anybody else's window comes back.
    await run('pkill', ['-KILL', 'x11vnc']).catch(() => {});
    if (view) {
      // The agent reads these pages next. A password that the person typed and
      // did not send stays out of its sight; one the agent typed may stay.
      for (const page of pages()) {
        await passwords(page, (els, agents) => els.forEach((el) => {
          if (el.value && !agents.includes(el.value)) {
            el.value = '';
            el.dispatchEvent(new Event('input', { bubbles: true }));
          }
        }), known);
      }
    }
    try {
      if (view) {
        for (const page of pages()) {
          const id = at.get(page);
          if (id) await resize(page, id, { width: before.get(id).WIDTH, height: before.get(id).HEIGHT });
        }
      }
      for (const id of await windows()) {
        if (before.has(id)) await move(id, before.get(id).X, before.get(id).Y);
      }
    } finally {
      lent = null;
    }
    if (sessions.has(userId)) {
      if (view) signedIn.add(userId);
      await keep(userId, signedIn.has(userId) ? LOGIN_MINUTES : 1);
    }
    log('info', 'browser handover ended', { userId });
  }

  async function keep(userId, minutes) {
    await fetch(`http://127.0.0.1:${config.port}/sessions/${encodeURIComponent(userId)}/keepalive`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${config.accessKey}` },
      body: JSON.stringify({ minutes }),
    });
  }

  let queue = Promise.resolve();
  const serial = (fn) => {
    const result = queue.then(fn);
    queue = result.catch((err) => log('error', 'browser handover failed', { error: err.message }));
    return result;
  };
  const route = (fn) => async (req, res) => {
    try {
      await serial(() => fn(req, res));
      if (!res.headersSent) res.json({ ok: true });
    } catch (err) {
      if (!res.headersSent) res.status(500).json({ error: err.message });
    }
  };

  app.get('/handover', (_req, res) => {
    res.json(lent ? { userId: lent.userId, token: lent.token, until: lent.until } : {});
  });

  app.put('/handover', route(async (req, res) => {
    const userId = normalizeUserId(req.body?.userId);
    if (lent && lent.userId !== userId) return res.status(423).json({ error: 'in use' });
    const session = sessions.get(userId);
    const tab = session && findTab(session, req.body.tabId);
    if (!tab) return res.status(404).json({ error: 'no such tab' });
    await end();
    await begin(userId, tab.tabState.page, String(req.body.token));
    res.json({ minutes: LEND_MINUTES });
  }));

  app.post('/handover/view', route(async (req, res) => {
    if (!lent) return res.status(404).json({ error: 'not lent' });
    lent.view = { width: clamp(req.body?.width, MIN.width, MAX.width), height: clamp(req.body?.height, MIN.height, MAX.height) };
    await arrange();
    res.json({ display, ...lent.view });
  }));

  app.post('/handover/enter', route(async (req, res) => {
    const userId = normalizeUserId(req.body?.userId);
    if (lent && lent.userId !== userId) return res.status(423).json({ error: 'in use', until: lent.until });
    await end();
    if (signedIn.has(userId)) await keep(userId, LOGIN_MINUTES);
  }));

  app.delete('/handover', route(end));
}
