// Thin typed wrapper over sn-plugin-lib. The SDK's .d.ts types every API as
// Promise<Object | null | undefined>; here each call is checked for APIResponse.success and
// failures become SnApiError carrying the API name and error code.

import {
  Link,
  PluginCommAPI,
  PluginDocAPI,
  PluginFileAPI,
  PluginManager,
  PluginNoteAPI,
  type Element,
} from 'sn-plugin-lib';
import type { Rect, Size, TextLinkSpec } from '../core/backlink';
import { fromEmr, toEmr, type Point } from '../core/emr';
import { CODE_NOTE_NOT_READY, errorCode, SnApiError } from './errors';

/** openFile answering 118 (no app to route to yet) is retried this long, this often. */
const OPEN_RETRY_MS = 4000;
const OPEN_RETRY_EVERY_MS = 250;

interface RawResponse<T> {
  success: boolean;
  result: T | null;
  error: { code: number; message: string } | null;
}

function isResponse(v: unknown): v is RawResponse<unknown> {
  return typeof v === 'object' && v !== null && 'success' in v;
}

function codeOf(e: unknown): number | null {
  if (typeof e === 'object' && e !== null && 'code' in e) {
    const n = Number((e as { code: unknown }).code);
    return Number.isNaN(n) ? null : n;
  }
  return null;
}

/** Await an APIResponse<T>; return result or throw SnApiError(api, code). */
export async function call<T>(api: string, pending: Promise<unknown>): Promise<T> {
  let raw: unknown;
  try {
    raw = await pending;
  } catch (e) {
    throw new SnApiError(api, codeOf(e), e instanceof Error ? e.message : String(e));
  }
  if (!isResponse(raw)) {
    throw new SnApiError(api, null, 'unexpected response shape');
  }
  if (!raw.success) {
    throw new SnApiError(api, raw.error?.code ?? null, raw.error?.message ?? 'no error message');
  }
  return raw.result as T;
}

/** For APIs whose result is a success flag: false is a failure too. */
async function callOk(api: string, pending: Promise<unknown>): Promise<void> {
  const ok = await call<boolean>(api, pending);
  if (ok !== true) {
    throw new SnApiError(api, null, `returned ${String(ok)}`);
  }
}

const TYPE_STROKE = 0;
const TYPE_PICTURE = 200;
const TYPE_TEXT = 500;
const TYPE_LINK = 600;
const RENDER_WITH_HIGHLIGHTS = 1;
const RENDER_PLAIN = 0;
const CREATE_MODE_NORMAL = 0;
const PNG_WHITE_BACKGROUND = 1;
/** insertTextLink-style status codes. */
const LINK_OK = 0;

export const Sn = {
  currentFilePath: () => call<string>('getCurrentFilePath', PluginCommAPI.getCurrentFilePath()),
  currentPage: () => call<number>('getCurrentPageNum', PluginCommAPI.getCurrentPageNum()),
  /** DOC only: page count of the open document. */
  docTotalPages: () => call<number>('getCurrentTotalPages', PluginDocAPI.getCurrentTotalPages()),
  pageSize: (path: string, page: number) => call<Size>('getPageSize', PluginFileAPI.getPageSize(path, page)),
  deviceType: () => PluginManager.getDeviceType(),
  pluginDir: async (): Promise<string> => {
    const dir = await PluginManager.getPluginDirPath();
    if (!dir) {
      throw new SnApiError('getPluginDirPath', null, 'returned nothing');
    }
    return dir;
  },

  /** DOC only. Letterboxes the page onto opaque white at exactly `size` (SPIKES.md R11). */
  renderDocPage: (page: number, pngPath: string, size: Size, keepHighlights: boolean) =>
    callOk(
      'generateCurrentDocImage',
      PluginDocAPI.generateCurrentDocImage(page, pngPath, size, keepHighlights ? RENDER_WITH_HIGHLIGHTS : RENDER_PLAIN),
    ),

  /**
   * NOTE only (102 inside DOC). The template image is embedded in the .note (SPIKES.md R21). Always a
   * portrait note: firmware before Chauvet build 2612031001 made every note portrait whatever was asked,
   * and SnapMark's layouts rely on it (a landscape page is fitted to the width, R81). That build makes a
   * landscape note when asked, which put a landscape page's ink in the wrong place (R94).
   */
  createNote: (notePath: string, template: string) =>
    callOk('createNote', PluginFileAPI.createNote({ notePath, template, mode: CREATE_MODE_NORMAL, isPortrait: true })),

  /** A note page flattened (template + all layers) onto white, at the note's own size. Reads the file: save first. */
  notePagePng: (notePath: string, page: number, pngPath: string) =>
    callOk('generateNotePng', PluginFileAPI.generateNotePng({ notePath, page, times: 1, pngPath, type: PNG_WHITE_BACKGROUND })),

  /** The page's background: `user_<name>` for an image (a snap or capture), otherwise a built-in template. */
  pageTemplate: (notePath: string, page: number) =>
    call<{ name: string; md5: string }>('getNotePageTemplate', PluginFileAPI.getNotePageTemplate(notePath, page)),

  /** The page's background as an image. */
  templatePng: (notePath: string, page: number, pngPath: string) =>
    callOk('generateNoteTemplatePng', PluginFileAPI.generateNoteTemplatePng(notePath, page, pngPath)),

  /** NOTE only (102 inside DOC). Inserts before page `page`; the template image is embedded (R26). */
  insertNotePage: (notePath: string, page: number, template: string) =>
    callOk('insertNotePage', PluginFileAPI.insertNotePage({ notePath, page, template })),

  /** NOTE only (102 inside DOC). */
  noteTotalPages: (notePath: string) => call<number>('getNoteTotalPageNum', PluginFileAPI.getNoteTotalPageNum(notePath)),

  /** Current file only. */
  jumpToPage: (page: number) => callOk('jumpToPage', PluginCommAPI.jumpToPage(page)),

  /** NOTE only: write NOTE's in-memory edits of the open note to disk before file-level edits. */
  saveOpenNote: () => callOk('saveCurrentNote', PluginNoteAPI.saveCurrentNote()),

  /** Remove elements from a page at file level, by their numInPage. */
  deleteElements: (notePath: string, page: number, numsInPage: number[]) =>
    callOk('deleteElements', PluginFileAPI.deleteElements(notePath, page, numsInPage)),

  /** NOTE only. */
  removeNotePage: (notePath: string, page: number) => callOk('removeNotePage', PluginFileAPI.removeNotePage(notePath, page)),

  /** DOC only: the text of a page of the open document, in reading order, without positions. */
  docPageText: (page: number) => call<string>('getCurrentDocText', PluginDocAPI.getCurrentDocText(page)),

  insertKeyWord: (notePath: string, page: number, keyword: string) =>
    callOk('insertKeyWord', PluginFileAPI.insertKeyWord(notePath, page, keyword)),
  keyWords: (notePath: string, page: number) =>
    call<Array<{ keyword: string; page: number; index: number }>>('getKeyWords', PluginFileAPI.getKeyWords(notePath, [page])),
  deleteKeyWord: (notePath: string, page: number, index: number) =>
    callOk('deleteKeyWord', PluginFileAPI.deleteKeyWord(notePath, page, index)),

  /** A layer on one page (ids 1-3; 0 is the main layer, -1 the background). */
  insertLayer: (notePath: string, page: number, layerId: number, name: string, visible: boolean) =>
    callOk('insertLayer', PluginFileAPI.insertLayer(notePath, page, { layerId, name, isCurrentLayer: false, isVisible: visible })),

  /**
   * Make NOTE re-read the open file after file-level edits. Fire and forget: NOTE reloads, but the
   * call sometimes never answers (SPIKES.md R48); later calls still work.
   */
  reloadOpenFile: (): void => {
    PluginCommAPI.reloadFile().then(
      () => undefined,
      () => undefined,
    );
  },

  /**
   * Resolves before PluginHost re-targets calls to the opened app: follow with waitUntilCurrent().
   * Right after SnapMark's own screen closes, PluginHost can briefly route the call to no app (118,
   * R91): retried for a few seconds, so a finished snap isn't reported as failed.
   */
  openFile: async (path: string, page: number): Promise<void> => {
    const end = Date.now() + OPEN_RETRY_MS;
    for (;;) {
      try {
        return await callOk('openFile', PluginFileAPI.openFile(path, page));
      } catch (e) {
        if (errorCode(e) !== CODE_NOTE_NOT_READY || Date.now() >= end) {
          throw e;
        }
      }
      // JS timers stall once another app is in front (R34): wait on a cheap SDK call instead.
      const until = Date.now() + OPEN_RETRY_EVERY_MS;
      while (Date.now() < until) {
        await PluginManager.getDeviceType();
      }
    }
  },

  /** 0 not encrypted, 1 encrypted and locked, 2 encrypted and unlocked for this plugin session. */
  encryptionStatus: (path: string) => call<number>('getPathEncryptionStatus', PluginFileAPI.getPathEncryptionStatus(path)),

  pageElements: (path: string, page: number) => call<Element[]>('getElements', PluginFileAPI.getElements(page, path)),

  insertElements: (path: string, page: number, elements: Element[]) =>
    callOk('insertElements', PluginFileAPI.insertElements(path, page, elements)),

  /** A text-link element for file-level insertion (links must be on the main layer). */
  newLinkElement: async (spec: TextLinkSpec, page: number): Promise<Element> => {
    const el = await call<Element>('createElement', PluginCommAPI.createElement(TYPE_LINK));
    el.pageNum = page;
    el.layerNum = 0;
    el.link = Object.assign(el.link ?? new Link(), {
      category: 0,
      X: spec.rect.left,
      Y: spec.rect.top,
      width: spec.rect.right - spec.rect.left,
      height: spec.rect.bottom - spec.rect.top,
      page,
      style: spec.style,
      linkType: spec.linkType,
      destPath: spec.destPath,
      destPage: spec.destPage,
      fontSize: spec.fontSize,
      fullText: spec.fullText,
      showText: spec.showText,
      italic: spec.isItalic,
      controlTrailNums: [],
    });
    return el;
  },

  /** A text box (plain, not editable as a frame) in `rect` (main layer). */
  newTextElement: async (text: string, fontSize: number, rect: Rect, page: number): Promise<Element> => {
    const el = await call<Element>('createElement', PluginCommAPI.createElement(TYPE_TEXT));
    el.pageNum = page;
    el.layerNum = 0;
    el.textBox = Object.assign(el.textBox ?? {}, {
      fontSize,
      fontPath: null,
      textContentFull: text,
      textRect: rect,
      textDigestData: null,
      textAlign: 0,
      textBold: 0,
      textItalics: 0,
      textFrameWidthType: 0,
      textFrameStyle: 0,
      textEditable: 0,
    });
    return el;
  },

  /** A picture element showing `picturePath` in `rect` (page px on every library version, R77; main layer). */
  newPictureElement: async (picturePath: string, rect: Rect, page: number): Promise<Element> => {
    const el = await call<Element>('createElement', PluginCommAPI.createElement(TYPE_PICTURE));
    el.pageNum = page;
    el.layerNum = 0;
    el.picture = { picturePath, rect };
    return el;
  },

  /** A stroke's points in page px (the SDK gives EMR, core/emr). */
  strokePoints: async (stroke: NonNullable<Element['stroke']>, count: number, pageSize: Size): Promise<Point[]> =>
    (await stroke.points.getRange(0, count)).map(p => fromEmr(p, pageSize)),

  /** A new stroke with its point and pressure data written native-side. */
  newStroke: async (opts: {
    page: number;
    penType: number;
    penColor: number;
    thickness: number;
    /** In page px of a page of `pageSize`. */
    points: Array<{ x: number; y: number }>;
    pageSize: Size;
    /** One value for every point, or one per point. */
    pressure: number | number[];
  }): Promise<Element> => {
    const el = await call<Element>('createElement', PluginCommAPI.createElement(TYPE_STROKE));
    if (!el.stroke) {
      throw new SnApiError('createElement', null, 'stroke element without stroke data');
    }
    el.pageNum = opts.page;
    el.layerNum = 0;
    el.thickness = opts.thickness;
    el.stroke.penType = opts.penType;
    el.stroke.penColor = opts.penColor;
    const last = opts.points.length - 1;
    await el.stroke.points.setRange(0, last, opts.points.map(p => toEmr(p, opts.pageSize)));
    const pressures = Array.isArray(opts.pressure) ? opts.pressure : opts.points.map(() => opts.pressure as number);
    await el.stroke.pressures.setRange(0, last, pressures);
    return el;
  },

  /**
   * NOTE only: a picture on the current layer of the open note's current page, at the image's own
   * pixel size, centered (SPIKES.md R38). Movable/resizable with the lasso.
   */
  insertImage: (path: string) => callOk('insertImage', PluginNoteAPI.insertImage(path)),

  /** NOTE only; current page of the open note. */
  insertTextLink: async (spec: TextLinkSpec): Promise<void> => {
    const status = await call<number | boolean>('insertTextLink', PluginNoteAPI.insertTextLink(spec));
    if (status !== LINK_OK && status !== true) {
      throw new SnApiError('insertTextLink', null, `status ${String(status)}`);
    }
  },

  /** Release native-side caches for elements we created or read. */
  recycle: (elements: ReadonlyArray<Element>) => {
    for (const e of elements) {
      PluginCommAPI.recycleElement(e.uuid);
    }
  },
};
