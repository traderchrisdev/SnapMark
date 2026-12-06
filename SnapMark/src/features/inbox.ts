// Collect mode: every snap becomes the next page of one "Snaps inbox" notebook.
// insertNotePage takes a custom image as the page template, but only with NOTE in front (R26).
// The inbox is only edited while it is closed (R93). NOTE writes an open note by itself (when it comes
// back to the front, after each file-level edit, and after saveCurrentNote has already answered), and an
// edit that lands during such a write makes NOTE report "This file has been damaged" and show pages
// blank until the note is reopened. So NOTE shows the helper note while SnapMark edits the inbox.

import { samePath } from '../core/paths';
import { log } from '../platform/log';
import { Sn } from '../sdk/sn';
import { nativeDelay, saveAndSettle, waitUntilCurrent, waitUntilWritten } from '../sdk/wait';
import { ensureHopNote } from './hop';

/**
 * Get NOTE in front with the inbox closed, ready for file-level edits. NOTE switches to the helper note
 * if it has the inbox open, or always with `bringNote` (NOTE not in front yet: it may still have the
 * inbox open behind the document). Then waits until NOTE has finished writing the inbox.
 * Returns the inbox page NOTE was showing (to go back to it), or null if NOTE didn't show the inbox.
 */
export async function closeInbox(inbox: string, pluginDir: string, bringNote: boolean): Promise<number | null> {
  const current = bringNote ? null : await Sn.currentFilePath().catch(() => null);
  const isOpen = samePath(current, inbox);
  if (!isOpen && !bringNote) {
    return null;
  }
  let shown: number | null = null;
  if (isOpen) {
    shown = await Sn.currentPage().catch(() => 0);
    await saveAndSettle(inbox, 'save the inbox before closing it');
  }
  const hop = await ensureHopNote(pluginDir);
  await Sn.openFile(hop, 0);
  await waitUntilCurrent(hop);
  await waitUntilWritten(inbox);
  log(`inbox: closed it${isOpen ? ` (was on page ${(shown ?? 0) + 1})` : ''} to add a page`);
  return shown;
}

/** Append a page whose template is `template` and return its index. NOTE in front, inbox closed (closeInbox). */
export async function appendToClosedInbox(inbox: string, template: string): Promise<number> {
  const page = await Sn.noteTotalPages(inbox);
  await Sn.insertNotePage(inbox, page, template);
  return page;
}

/**
 * NOTE reloads the open note by itself 0.2-0.7 s after each file-level edit, and drops a reload
 * request that arrives while that is still running ("isLoadCurrentLayersRunning", R78). So ours waits
 * until NOTE is idle again.
 */
const QUIET_MS = 1000;
const SETTLE_MS = 600;
const RETRY_MS = 400;
const ATTEMPTS = 6;

/**
 * After file-level edits to the open note: reload it, give NOTE a moment, and (unless `page` is null)
 * show that page. reloadFile may never answer (R48), so success is checked by the page NOTE reports.
 * Also used before leaving the note ("stay here") so NOTE drops its stale copy first.
 */
/** Make NOTE re-read the open file once it is idle after our edits (fire and forget, R48). */
export async function quietReload(): Promise<void> {
  await nativeDelay(QUIET_MS);
  Sn.reloadOpenFile();
}

export async function reloadAndShow(page: number | null): Promise<boolean> {
  await quietReload();
  await nativeDelay(SETTLE_MS);
  if (page === null) {
    return true;
  }
  for (let attempt = 1; attempt <= ATTEMPTS; attempt++) {
    const jumped = await Sn.jumpToPage(page).then(
      () => true,
      () => false,
    );
    await nativeDelay(RETRY_MS);
    if (jumped && (await Sn.currentPage().catch(() => -1)) === page) {
      log(`inbox: showing page ${page + 1} (attempt ${attempt})`);
      return true;
    }
  }
  log(`inbox: could not jump to page ${page + 1}`);
  return false;
}
