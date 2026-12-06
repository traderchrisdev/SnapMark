// Waiting without timers. Once our button's app leaves the foreground (any openFile that switches
// app), PluginHost pauses the plugin's RN host and setTimeout stops firing until the next button
// press, while native calls still resolve (SPIKES.md R34). So waits spin on a cheap native call.

import { PluginManager } from 'sn-plugin-lib';
import { samePath } from '../core/paths';
import { log, logError } from '../platform/log';
import { Native } from '../platform/native';
import { UserFacingError } from './errors';
import { Sn } from './sn';

export async function nativeDelay(ms: number): Promise<void> {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    await PluginManager.getDeviceType();
  }
}

/** The flip-back seen on the Manta came 230 ms after the first report. */
const STABLE_MS = 500;

/**
 * After openFile(path): wait until PluginHost reports it as the current file. That flips at the same
 * moment PluginHost starts routing calls to the opened app; before it, NOTE-only calls still go to
 * DOC and fail with 102 (SPIKES.md R37). When NOTE is switching away from another note it can report
 * the new file, then the old one, then the new one again while it loads (R77), and a file-level edit
 * made in between is half-loaded and never reloaded. So the path must hold for `stableMs` (the window
 * may run past `timeoutMs`: the deadline is for the first sighting). Returns the ms waited.
 */
export async function waitUntilCurrent(path: string, timeoutMs = 6000, everyMs = 30, stableMs = STABLE_MS): Promise<number> {
  const t0 = Date.now();
  let since: number | null = null;
  for (;;) {
    const current = await Sn.currentFilePath().catch(() => null);
    if (samePath(current, path)) {
      since ??= Date.now();
      if (Date.now() - since >= stableMs) {
        return Date.now() - t0;
      }
    } else {
      since = null;
      if (Date.now() - t0 >= timeoutMs) {
        throw new UserFacingError('The Notes app did not open in time. Please try again.');
      }
    }
    await nativeDelay(everyMs);
  }
}

/**
 * Before reloading the note after file-level edits: if NOTE flipped to another file meanwhile (a
 * flip-back longer than STABLE_MS), wait for it to settle on `path` again, or the reload is lost.
 */
export async function ensureStillCurrent(path: string): Promise<void> {
  const current = await Sn.currentFilePath().catch(() => null);
  if (!samePath(current, path)) {
    log(`NOTE moved to ${current ?? '?'} during the edit; waiting for ${path} again`);
    await waitUntilCurrent(path);
  }
}

/** NOTE's own save of a note starts up to ~0.2 s after saveCurrentNote has answered (R93). */
const WRITE_QUIET_MS = 400;
const WRITE_POLL_MS = 80;
const WRITE_TIMEOUT_MS = 5000;

/**
 * Wait until NOTE has stopped writing `path`: its size and modification time unchanged for
 * WRITE_QUIET_MS. A file-level edit (insertNotePage, insertElements...) that lands while NOTE saves
 * the same file makes NOTE report "This file has been damaged" and show pages blank (R93).
 */
export async function waitUntilWritten(path: string): Promise<void> {
  if (!Native.available) {
    await nativeDelay(WRITE_QUIET_MS);
    return;
  }
  const t0 = Date.now();
  let stamp = await Native.fileStamp(path).catch(() => '');
  let since = Date.now();
  let changes = 0;
  while (Date.now() - since < WRITE_QUIET_MS && Date.now() - t0 < WRITE_TIMEOUT_MS) {
    await nativeDelay(WRITE_POLL_MS);
    const now = await Native.fileStamp(path).catch(() => stamp);
    if (now !== stamp) {
      stamp = now;
      since = Date.now();
      changes++;
    }
  }
  if (changes) {
    log(`waited ${Date.now() - t0} ms for Notes to finish writing ${path} (${changes} change${changes === 1 ? '' : 's'})`);
  }
}

/** saveCurrentNote, then wait until NOTE has actually written `path` (it answers first, R93). */
export async function saveAndSettle(path: string, what: string): Promise<void> {
  await Sn.saveOpenNote().catch(e => logError(what, e));
  await waitUntilWritten(path);
}
