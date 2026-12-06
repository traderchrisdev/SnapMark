// Blank-note pool in the plugin's private dir (see core/paths poolBlankPath for why).

import { nativeHopPath, parentDir, poolBlankPath } from '../core/paths';
import { logError } from '../platform/log';
import { fs } from '../sdk/fs';
import { Sn } from '../sdk/sn';

/** "style_white" is the plain system template on every device (getNoteSystemTemplates). */
export const BLANK_TEMPLATE = 'style_white';

/** A fresh blank (always portrait, see Sn.createNote), or null if the pool is empty (first snap ever). */
export async function pooledBlank(pluginDir: string): Promise<string | null> {
  const path = poolBlankPath(pluginDir, true);
  return (await fs.exists(path)) ? path : null;
}

/** NOTE must be in front (createNote is refused in DOC). Never throws: a missing blank only means a slower next snap. */
export async function refillPool(pluginDir: string): Promise<void> {
  try {
    if (!(await fs.exists(nativeHopPath()))) {
      await fs.makeDirs(parentDir(nativeHopPath()));
      await Sn.createNote(nativeHopPath(), BLANK_TEMPLATE);
    }
  } catch (e) {
    logError('make the helper note', e);
  }
  // Before 0.19.5 the pool also kept a landscape blank; on Chauvet build 2612031001 it is a real
  // landscape note (R94), so it is no longer used.
  await fs.remove(poolBlankPath(pluginDir, false)).catch(() => undefined);
  const path = poolBlankPath(pluginDir, true);
  try {
    if (!(await fs.exists(path))) {
      await fs.makeDirs(parentDir(path));
      await Sn.createNote(path, BLANK_TEMPLATE);
    }
  } catch (e) {
    logError('refill pool', e);
  }
}
