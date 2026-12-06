// The helper note: a blank note NOTE can show while SnapMark edits another note at file level
// (createNote needs NOTE in front, R1; the inbox is edited while closed, R93).

import { hopNotePath, nativeHopPath, parentDir } from '../core/paths';
import { blankNoteAssetPath } from '../platform/assets';
import { fs } from '../sdk/fs';

/** The helper note is a copy of the bundled blank (it is never written to, so its shared FILE_ID is harmless). */
export async function ensureHopNote(pluginDir: string): Promise<string> {
  // A blank made on this device by createNote, once one exists (the bundled one is a Manta's, R79).
  if (await fs.exists(nativeHopPath())) {
    return nativeHopPath();
  }
  const hop = hopNotePath();
  if (!(await fs.exists(hop))) {
    await fs.makeDirs(parentDir(hop));
    await fs.copy(blankNoteAssetPath(pluginDir), hop);
  }
  return hop;
}
