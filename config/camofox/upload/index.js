/**
 * Puts files into a page's upload field, for browser.upload in
 * scripts/mcp-browser.py. The server's own /upload always takes the first file
 * field of the page, and only files from a folder on its disk. Here the files
 * come with the request and are never written down.
 *
 *   POST /tabs/:tabId/files  { userId, ref?, selector?, files: [{ name, type, data }] }
 *
 * data is base64. The body is sent as application/octet-stream, because the
 * server refuses JSON of more than 100 KB before a plugin sees it. Without ref
 * and selector, the page's only file field is meant.
 */
import express from 'express';

const CHOOSER_MS = 10_000;

export function register(app, ctx) {
  const { sessions, normalizeUserId, findTab, withUserLimit } = ctx;

  /** As refToLocator in server.js, which plugins cannot reach. */
  function locate(page, { role, name, nth, frameName, frameUrl }) {
    const frame = (frameName && page.frame({ name: frameName }))
      || (frameUrl && page.frames().find((f) => f.url() === frameUrl))
      || page;
    return frame.getByRole(role, { name, exact: true }).nth(nth);
  }

  async function attach({ page, refs }, { ref, selector }, files) {
    const known = ref && refs.get(ref);
    if (ref && !known) throw new Error(`${ref} is not on the page. Take a new browser.snapshot.`);
    if (!ref && !selector) {
      const fields = page.locator('input[type=file]');
      if (await fields.count() !== 1) throw new Error('Give the ref of the upload field or of its button.');
      return fields.setInputFiles(files);
    }
    const target = known ? locate(page, known) : page.locator(selector).first();
    if (await target.evaluate((el) => el.matches('input[type=file]'))) return target.setInputFiles(files);
    // A button or label: it opens the file dialog, which Playwright answers.
    const [chooser] = await Promise.all([
      page.waitForEvent('filechooser', { timeout: CHOOSER_MS }).catch(() => null),
      target.click({ timeout: CHOOSER_MS }),
    ]);
    if (!chooser) throw new Error('That did not open a file dialog. Give the ref of the upload field or of its button.');
    return chooser.setFiles(files);
  }

  app.post('/tabs/:tabId/files', express.raw({ type: '*/*', limit: '70mb' }), async (req, res) => {
    try {
      const { files, ...body } = JSON.parse(req.body);
      const userId = normalizeUserId(body.userId);
      const session = sessions.get(userId);
      const found = session && findTab(session, req.params.tabId);
      if (!found) return res.status(404).json({ error: 'Tab not found' });
      session.lastAccess = Date.now();
      found.tabState.toolCalls++;
      await withUserLimit(userId, () => attach(found.tabState, body, files.map(({ name, type, data }) => (
        { name, mimeType: type, buffer: Buffer.from(data, 'base64') }))));
      res.json({ ok: true });
    } catch (err) {
      res.status(400).json({ error: err.message.split('\n')[0] });
    }
  });
}
