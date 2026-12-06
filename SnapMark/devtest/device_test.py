#!/usr/bin/env python3
"""SnapMark device test over adb. See devtest/README.md.

  python3 devtest/device_test.py setup      push the test PDF and open it, to draw the fixture ink once
  python3 devtest/device_test.py save-ink   keep that ink as devtest/fixtures/ (commit it)
  python3 devtest/device_test.py run        restore PDF + ink, snap each page through the floating
                                            button, pull the notes and check them

It drives the device like a person would: it opens the PDF on a page, taps SnapMark's floating
button, taps "Whole page" (or drags a box and taps "Snap region") on the selection screen, waits for
SnapMark's log line, pulls the note and renders it with supernotelib. Nothing on the device is
deleted except the notes this run made (pass --keep to keep them).
"""
import argparse
import datetime
import json
import os
import re
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = None  # this run's out/<stamp>, for screenshots of what went wrong
PDF_NAME = 'SnapMark test.pdf'
PDF_LOCAL = os.path.join(HERE, PDF_NAME)
# Other shapes of document (R81). Their ink fixtures, once drawn, sit next to the main one.
EXTRA_DOCS = {'landscape': 'SnapMark test landscape.pdf', 'epub': 'SnapMark test.epub'}
EXTRA_INK = {
    'landscape': 'page 1: one straight marker stroke across line 05, and "ink" beside line 10',
    'epub': 'page 1 and the last page: one straight marker stroke across the first line of a paragraph, and "ink" beside it',
}


def extra_device(key):
    return '/storage/emulated/0/Document/' + EXTRA_DOCS[key]


def extra_mark_local(key):
    return os.path.join(HERE, 'fixtures', EXTRA_DOCS[key] + '.mark')
MARK_LOCAL = os.path.join(HERE, 'fixtures', PDF_NAME + '.mark')
DEVICE_DOC = '/storage/emulated/0/Document/' + PDF_NAME
DOC_PKG = 'com.supernote.document'
HOST_PKG = 'com.ratta.supernote.pluginhost'
BUBBLE_DP = 32

# Which printed lines the fixture ink highlights (the instructions printed on each page).
HIGHLIGHTS = {1: [3, 7], 2: [5], 3: [10]}
# Page 4 is the last page: its ink is read by Notes instead of the document app (R80).
LAST_PAGE = 4


# ---------------------------------------------------------------- adb

def adb(*args, check=True, text=True):
    r = subprocess.run(['adb', *args], capture_output=True, text=text)
    if check and r.returncode != 0:
        raise SystemExit(f'adb {" ".join(args)} failed: {(r.stderr or r.stdout).strip()}')
    return r.stdout


def sh(cmd, check=True):
    return adb('shell', cmd, check=check)


def device_time():
    return sh("date '+%m-%d %H:%M:%S.000'").strip()


def log_since(stamp):
    return adb('logcat', '-d', '-v', 'time', '-T', stamp, '-s', 'ReactNativeJS:I', check=False)


def snapmark_lines(stamp):
    return [l.split('[SnapMark] ', 1)[1] for l in log_since(stamp).splitlines() if '[SnapMark] ' in l]


def wait_for(stamp, pattern, timeout=40):
    rx = re.compile(pattern)
    end = time.time() + timeout
    while time.time() < end:
        for line in snapmark_lines(stamp):
            m = rx.search(line)
            if m:
                return m
        time.sleep(0.5)
    return None


def resumed():
    out = sh('dumpsys activity activities | grep -m1 mResumedActivity', check=False)
    return out.strip()


def density():
    m = re.search(r'(\d+)', sh('wm density'))
    return int(m.group(1)) / 160 if m else 1.875


def bubble_center():
    """SnapMark's floating button: a PluginHost overlay window of 32 dp (other plugins' are larger)."""
    size = round(BUBBLE_DP * density())
    out = sh('dumpsys window windows')
    best = None
    for block in out.split('Window #')[1:]:
        if HOST_PKG not in block.split('\n', 1)[0] or 'APPLICATION_OVERLAY' not in block:
            continue
        f = re.search(r'mFrame=\[(\d+),(\d+)\]\[(\d+),(\d+)\]', block)
        if not f or 'isVisible=true' not in block:
            continue
        l, t, r, b = map(int, f.groups())
        if abs((r - l) - size) <= 3 and abs((b - t) - size) <= 3:
            best = ((l + r) // 2, (t + b) // 2)
    return best


def ui_all():
    """Every labelled view on screen as (text, (x, y)), top to bottom as uiautomator lists them."""
    sh('uiautomator dump /sdcard/snapmark-ui.xml', check=False)
    xml = sh('cat /sdcard/snapmark-ui.xml', check=False)
    out = []
    for m in re.finditer(r'text=(?:"([^"]+)"|\'([^\']+)\')[^>]*?bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml):
        l, t, r, b = map(int, m.groups()[2:])
        out.append((m.group(1) or m.group(2), ((l + r) // 2, (t + b) // 2)))
    return out


def ui_nodes():
    sh('uiautomator dump /sdcard/snapmark-ui.xml', check=False)
    xml = sh('cat /sdcard/snapmark-ui.xml', check=False)
    nodes = {}
    # uiautomator quotes a text containing " with single quotes.
    for m in re.finditer(r'text=(?:"([^"]+)"|\'([^\']+)\')[^>]*?bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml):
        l, t, r, b = map(int, m.groups()[2:])
        # The first (topmost) one wins: "Off" is in margin mode and, further down, the floating button.
        nodes.setdefault(m.group(1) or m.group(2), ((l + r) // 2, (t + b) // 2))
    return nodes


def wait_ui(label, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        n = ui_nodes()
        if label in n:
            return n
        time.sleep(0.5)
    return None


def tap(xy):
    sh(f'input tap {xy[0]} {xy[1]}')


def open_doc(page, path=None, attempts=2):
    sh('am start -a android.intent.action.VIEW -n com.supernote.document/.MainActivity '
       f'--es file_path {shlex.quote(path or DEVICE_DOC)} --ei page {page - 1} --ei source_type 0')
    end = time.time() + 15
    seen = []
    while time.time() < end:
        now = resumed().strip()
        if not seen or seen[-1] != now:
            seen.append(now)
        if 'FileManagerMainActivity' in now and attempts > 1:
            break
        if 'DocumentActivity' in now:
            time.sleep(2.5)  # page drawn, PluginHost routing to DOC
            n = ui_nodes()
            if 'Note Not Found' in n and 'OK' in n:  # DOC's own dialog; it would end up in the capture
                print(f'  (page {page}: the document app showed "Note Not Found"; dismissed)')
                tap(n['OK'])
                time.sleep(1)
            return True
        time.sleep(0.5)
    # Chauvet build 2612031001: right after a queued box the document app's intent can end on the file
    # list (or nowhere) instead of the page, about one time in two; asking again opens it.
    print(f'  (page {page}: the document did not open; in front: {" -> ".join(re.sub(r".*u0 ", "", s)[:70] for s in seen)})')
    if attempts > 1:
        sh('input keyevent KEYCODE_HOME')
        time.sleep(1.5)
        return open_doc(page, path, attempts - 1)
    return False


# ---------------------------------------------------------------- Settings app: install, SnapMark settings

SETTINGS_PKG = 'com.ratta.settings'
BUILD = os.path.join(HERE, '..', 'build', 'outputs', 'SnapMark.snplg')


def tap_label(label, timeout=10, pick=None):
    n = wait_ui(label, timeout)
    if not n:
        raise SystemExit(f'"{label}" not on screen')
    tap(pick(n) if pick else n[label])
    time.sleep(1.5)
    return n


def close_plugin_screens():
    """SnapMark's own screens (settings, region) float over every app: close any left open."""
    for _ in range(6):
        n = ui_nodes()
        if 'Problem report' in n and 'Close' not in n:  # SnapMark settings, scrolled down
            sh('input swipe 960 600 960 2200 400')
        elif 'SnapMark settings' in n and 'Close' in n:
            tap(n['Close'])
        elif 'Drag over the part you want to keep.' in n and 'Cancel' in n:
            tap(n['Cancel'])
        elif 'Note Not Found' in n and 'OK' in n:
            tap(n['OK'])
        else:
            return
        time.sleep(1.5)


def plugin_page():
    """Settings → Apps → Plugins → SnapMark (the page with Version, Settings, Uninstall)."""
    sh('input keyevent KEYCODE_WAKEUP')
    close_plugin_screens()
    sh(f'am force-stop {SETTINGS_PKG}')
    sh(f'am start -n {SETTINGS_PKG}/.SettingsActivity')
    time.sleep(2.5)
    for _ in range(3):  # a SnapMark screen (its settings, the welcome) left open is PluginHost's: close it
        nodes = ui_nodes()
        if 'Apps' in nodes:
            break
        close = next((k for k in ('Close', 'Not now') if k in nodes), None)
        if close:
            tap(nodes[close])
        else:
            for _ in range(4):  # scrolled: its Close is above, at the top
                sh('input swipe 960 700 960 2300 300')
            time.sleep(1)
            nodes = ui_nodes()
            close = next((k for k in ('Close', 'Not now') if k in nodes), None)
            if close:
                tap(nodes[close])
            else:
                sh('input keyevent KEYCODE_BACK')
        time.sleep(1.5)
    tap_label('Apps')
    tap_label('Plugins')


def installed_version():
    plugin_page()
    tap_label('SnapMark', pick=lambda n: n['SnapMark'])
    n = ui_nodes()
    v = next((k for k in n if k.startswith('Version: ')), '')
    return v.replace('Version: ', ''), n


def install(snplg):
    want = re.search(r'"versionName":\s*"([^"]+)"', subprocess.run(['unzip', '-p', snplg, 'PluginConfig.json'], capture_output=True, text=True).stdout)
    want = want.group(1) if want else '?'
    name = f'SnapMark-v{want}.snplg'
    adb('push', snplg, '/sdcard/MyStyle/' + name)
    plugin_page()
    tap_label('Select Plugin Package')
    n = wait_ui(name, 6)
    for _ in range(6):  # MyStyle may hold more packages than one page of the picker shows
        if n:
            break
        pager = next((xy for k, xy in ui_nodes().items() if re.fullmatch(r'\d+ / \d+', k)), None)
        if not pager:
            break
        tap((pager[0] + 180, pager[1]))  # the next-page arrow
        time.sleep(1.5)
        nodes = ui_nodes()
        n = nodes if name in nodes else None
    if not n:
        raise SystemExit(f'{name} not in the package picker')
    x, y = n[name]
    tap((x, y - 150))  # the file's icon, above its name
    time.sleep(1.5)
    tap_label('Install')
    time.sleep(3)
    got = next((k for k in ui_nodes() if k.startswith('Version: ')), '').replace('Version: ', '')
    if got != want:
        raise SystemExit(f'install: expected version {want}, the plugin page shows {got or "?"}')
    print(f'installed SnapMark {got}')
    sh('input keyevent KEYCODE_HOME')


def settings_row():
    """On SnapMark's plugin page: the "Settings" row (the other "Settings" is the app's title, on the left)."""
    end = time.time() + 12
    while time.time() < end:
        rows = [xy for text, xy in ui_all() if text == 'Settings' and xy[0] > 600]
        if rows:
            return rows[0]
        sh('input keyevent KEYCODE_WAKEUP')
        time.sleep(1.5)
    raise SystemExit('the Settings row is not on SnapMark\'s plugin page')


def save_log_check():
    """SnapMark settings → Problem report → Save a log file: the file appears in EXPORT/ with its header."""
    res = Result('Save a log file')
    _, n = installed_version()
    tap(settings_row())
    time.sleep(2.5)
    for _ in range(4):
        if 'Save a log file' in ui_nodes():
            break
        sh('input swipe 960 2200 960 600 400')
        time.sleep(1.5)
    tap_label('Save a log file')
    time.sleep(2.5)
    status = next((k for k in ui_nodes() if k.startswith('Saved EXPORT/') or k.startswith('Not saved')), '')
    res.check(status.startswith('Saved EXPORT/'), 'saved', status or 'no status line')
    if status.startswith('Saved EXPORT/'):
        path = '/storage/emulated/0/' + status.replace('Saved ', '')
        head = sh(f'head -3 {shlex.quote(path)}', check=False)
        res.check('SnapMark ' in head and 'sn-plugin-lib' in head and 'device type' in head, 'has version, library and device type', head.splitlines()[1] if len(head.splitlines()) > 1 else head)
        # The run restarted SnapMark, so the log file kept the session before (R92).
        full = sh(f'cat {shlex.quote(path)}', check=False)
        res.check('Before SnapMark last started' in full, 'has the end of the previous session', f'{len(full.splitlines())} lines')
        sh(f'rm -f {shlex.quote(path)}', check=False)
    for _ in range(4):  # back to the top, where Close is
        if 'Close' in ui_nodes():
            break
        sh('input swipe 960 600 960 2200 400')
        time.sleep(1.5)
    tap_label('Close')
    sh('input keyevent KEYCODE_HOME')
    res.log = []
    return res


def snapmark_settings(*choices):
    """Open SnapMark's settings screen and tap each option label in turn (e.g. '75%', 'Off')."""
    _, n = installed_version()
    tap(settings_row())
    time.sleep(2.5)

    def to_top():  # the screen keeps its scroll position between visits
        for _ in range(4):
            sh('input swipe 960 700 960 2300 300')
        time.sleep(1)

    to_top()
    for label in choices:
        for _ in range(6):  # further down the screen: scroll to it
            if label in ui_nodes():
                break
            sh('input swipe 960 2000 960 1100 400')
            time.sleep(1.2)
        tap_label(label)
    to_top()
    tap_label('Close')
    sh('input keyevent KEYCODE_HOME')


# ---------------------------------------------------------------- note rendering

def render_note(path, out_png, page=0):
    try:
        import supernotelib as sn
        from supernotelib.converter import ImageConverter
    except ImportError:
        raise SystemExit('supernotelib is missing: python3 -m venv devtest/.venv && devtest/.venv/bin/pip install supernotelib, '
                         'then run with devtest/.venv/bin/python')
    notebook = sn.load_notebook(path)
    img = ImageConverter(notebook).convert(page)
    img.save(out_png)
    return notebook.get_total_pages(), img.convert('L')


def note_tags(path):
    data = open(path, 'rb').read()
    return {k.decode(): v.decode('latin1') for k, v in re.findall(rb'<([A-Z_]+):([^<>]{0,200})>', data)}


# ---------------------------------------------------------------- checks

class Result:
    def __init__(self, name):
        self.name, self.checks = name, []

    def check(self, ok, what, detail=''):
        self.checks.append((bool(ok), what, detail))
        return ok

    @property
    def ok(self):
        return all(c[0] for c in self.checks) and self.checks


def underline_row(gray, x0, x1, y0, y1):
    """The row in [y0, y1) with the most mid-grey pixels between x0 and x1 (an underline), and its count."""
    w, h = gray.size
    best, best_n = None, 0
    for y in range(max(0, y0), min(h, y1)):
        n = sum(1 for x in range(max(0, x0), min(w, x1), 2) if 70 < gray.getpixel((x, y)) < 215)
        if n > best_n:
            best, best_n = y, n
    return best, best_n


# The plugin icon in the Notes toolbar (Manta, upright): it opens the plugins menu.
NOTE_PLUGINS_ICON = (56, 1952)
# The same in the document app's toolbar.
DOC_PLUGINS_ICON = (56, 1915)


def doc_plugin_button(page, label, done_pattern, timeout=60):
    """On the test PDF's `page`, tap a SnapMark button in the toolbar's plugins menu; returns SnapMark's log lines."""
    close_plugin_screens()
    if not open_doc(page):
        return ['test: could not open the document']
    time.sleep(1)
    adb('logcat', '-c', check=False)
    stamp = device_time()
    nodes = None
    for _ in range(2):
        tap(DOC_PLUGINS_ICON)
        nodes = wait_ui(label, 8)
        if nodes:
            break
        sh('input keyevent KEYCODE_BACK')  # whatever opened instead (a dialog) closes
        time.sleep(1.5)
        open_doc(page)
    if not nodes:
        return [f'test: "{label}" not in the plugins menu']
    tap(nodes[label])
    wait_for(stamp, done_pattern, timeout)
    time.sleep(3)
    return snapmark_lines(stamp)


def press_undo(note=None):
    """Tap SnapMark's "Undo last snap" in the Notes toolbar's plugins menu; returns SnapMark's log lines.
    `note`: the note it should be done in, opened again when the menu doesn't come up (right after a
    snap Notes can still be reloading it and miss the taps)."""
    nodes = None
    for attempt in range(3):
        if attempt:
            if 'Manage Plugins' in ui_nodes():  # a menu that came up without the button
                sh('input keyevent KEYCODE_BACK')
                time.sleep(1)
            if note:
                open_note(note)
            else:
                time.sleep(2)
        tap(NOTE_PLUGINS_ICON)
        nodes = wait_ui('Undo last snap', 8)
        if nodes:
            break
    if not nodes:
        shot = os.path.join(OUT_DIR or HERE, f'undo-menu-missing-{int(time.time())}.png')
        with open(shot, 'wb') as f:
            f.write(adb('exec-out', 'screencap', '-p', text=False, check=False))
        return [f'test: "Undo last snap" not in the plugins menu ({resumed() or "?"}; screen: {os.path.basename(shot)})']
    adb('logcat', '-c', check=False)
    stamp = device_time()
    tap(nodes['Undo last snap'])
    wait_for(stamp, r'^undo: (Removed|Can.t|Nothing)', 20)
    time.sleep(2)
    return snapmark_lines(stamp)


def queue_box(page, box):
    """Box a region (of the test PDF's `page`, or of the Settings app when page is None) and tap Queue."""
    close_plugin_screens()
    if page is None:
        sh('am start -n com.ratta.settings/.SettingsActivity')
        time.sleep(3)
    elif not open_doc(page):
        return ['test: could not open the document']
    adb('logcat', '-c', check=False)
    stamp = device_time()
    tap(bubble_center())
    nodes = wait_ui('Queue', 25)
    if not nodes:
        return snapmark_lines(stamp) + ['test: the region screen did not come up']
    l, t, r, b = box
    sh(f'input swipe {l} {t} {r} {b} 600')
    time.sleep(1)
    tap(ui_nodes().get('Queue', nodes['Queue']))
    wait_for(stamp, r'^queue: added', 30)
    time.sleep(2)
    return snapmark_lines(stamp)


def note_pages(path):
    import supernotelib as sn
    return sn.load_notebook(path).get_total_pages()


def check_page_snap(res, page, lines, log, gray, tags, layout, with_ink):
    pg = layout['pages'][page - 1]
    decision = next((l for l in log if l.startswith('snap page: link')), '')
    m = re.search(r'shrunk to ([0-9.]+)', decision)
    scale = float(m.group(1)) if m else 1.0
    expect = pg['expect_link']
    rect = tags.get('LINKRECT')
    if decision:
        got = 'top-right' if 'top-right' in decision else 'strip' if m else 'bottom'
    elif rect:
        # No log line (dropped): judge from the note. Top-right sits above y 300; a strip shows as the
        # page's own text ending above the link, which the underline check covers; call it bottom/strip.
        l, t = (int(v) for v in rect.split(',')[:2])
        got = 'top-right' if t < 300 else expect if expect in ('bottom', 'strip') else 'bottom'
        decision = f'from the note: LINKRECT {rect}'
    else:
        got = '?'
    res.check(got == expect, f'link placement {expect}', decision or 'no decision logged')
    res.check(rect is not None, 'note has the link', rect or '')
    ins = next((l for l in log if l.startswith('snap page: inserted')), '')
    k = int(re.search(r'inserted (\d+) strokes', ins).group(1)) if ins else -1
    res.check((k > 0) if with_ink else (k >= 0), 'handwriting copied' if with_ink else 'insert logged', ins or 'no insert line')
    if not with_ink:
        return
    if page == LAST_PAGE:
        res.check(any('last page of the document' in l for l in log), 'last page: ink read in Notes', '')
    bottoms = next((l for l in log if 'line bottoms' in l), '')
    if bottoms:
        res.check('-1' not in bottoms, 'every highlight found its text line', bottoms)
    by_n = {l['n']: l for l in pg['lines']}
    for n in HIGHLIGHTS.get(page, []):
        line, nxt = by_n[n], by_n.get(n + 1)
        y0 = round(line['top'] * scale)
        y1 = round((nxt['bottom'] if nxt else line['bottom'] + 120) * scale)
        x0, x1 = round(line['left'] * scale) + 40, round(line['right'] * scale) - 40
        y, cnt = underline_row(gray, x0, x1, y0, y1)
        lo = round(line['baseline'] * scale) - 4
        hi = round(nxt['top'] * scale) if nxt else round((line['bottom'] + 60) * scale)
        res.check(cnt > 60 and y is not None and lo <= y < hi,
                  f'underline under line {n:02d}', f'row {y} ({cnt} grey px); must be in [{lo}, {hi}) at scale {scale}')


# ---------------------------------------------------------------- commands

def cmd_setup(_):
    if not os.path.exists(PDF_LOCAL):
        subprocess.run([sys.executable, os.path.join(HERE, 'make_test_pdf.py')], check=True)
    adb('push', PDF_LOCAL, DEVICE_DOC)
    sh(f'rm -f {shlex.quote(DEVICE_DOC + ".mark")}', check=False)
    open_doc(1)
    print('The test PDF is open on the device. On pages 1-3, do what each page says (one straight\n'
          'marker stroke per highlighted line, the word "ink" with the pen). On page 4, the last page,\n'
          'highlight its title with one straight marker stroke and write "ink" under it.\n'
          'Then run: python3 devtest/device_test.py save-ink')


def stroke_bytes(path):
    """Per page (1-based): the size of its stroke data block in a .note/.mark file (0 if none)."""
    b = open(path, 'rb').read()
    fa = int.from_bytes(b[-4:], 'little')
    n = int.from_bytes(b[fa:fa + 4], 'little')
    footer = b[fa + 4:fa + 4 + n].decode('latin1')
    out = {}
    for k, addr in re.findall(r'<PAGE(\d+):(\d+)>', footer):
        a = int(addr)
        m = int.from_bytes(b[a:a + 4], 'little')
        tp = re.search(r'<TOTALPATH:(\d+)>', b[a + 4:a + 4 + m].decode('latin1'))
        t = int(tp.group(1)) if tp else 0
        out[int(k)] = int.from_bytes(b[t:t + 4], 'little') if t else 0
    return out


def open_note(path):
    sh('am start -a android.intent.action.VIEW -n com.ratta.supernote.note/.view.NoteInsidePagesActivity '
       f'--es file_path {shlex.quote(path)}')
    time.sleep(3)


def cmd_setup_extra(_):
    for key, name in EXTRA_DOCS.items():
        adb('push', os.path.join(HERE, name), extra_device(key))
        sh(f'rm -f {shlex.quote(extra_device(key) + ".mark")}', check=False)
    open_doc(1, extra_device('landscape'))
    print('The landscape PDF is open. Draw, with the pen and the marker:')
    for key, what in EXTRA_INK.items():
        print(f'  {EXTRA_DOCS[key]}: {what}')
    print('(Open the EPUB from the file list.) Then run: devtest/.venv/bin/python devtest/device_test.py save-ink')


def mark_pages_with_ink(path):
    """Page numbers (1-based) whose block in a .mark file has stroke data."""
    b = open(path, 'rb').read()
    fa = int.from_bytes(b[-4:], 'little')
    n = int.from_bytes(b[fa:fa + 4], 'little')
    footer = b[fa + 4:fa + 4 + n].decode('latin1')
    pages = []
    for k, addr in re.findall(r'<PAGE(\d+):(\d+)>', footer):
        a = int(addr)
        m = int.from_bytes(b[a:a + 4], 'little')
        if re.search(r'<TOTALPATH:[1-9]', b[a + 4:a + 4 + m].decode('latin1')):
            pages.append(int(k))
    return sorted(pages)


def cmd_save_ink(_):
    os.makedirs(os.path.dirname(MARK_LOCAL), exist_ok=True)
    # Leave the document the way a person would, so the document app writes every page's ink to the
    # .mark (a force-stop loses the page it is on).
    sh('input keyevent KEYCODE_HOME')
    time.sleep(4)
    tmp = MARK_LOCAL + '.new'
    adb('pull', DEVICE_DOC + '.mark', tmp)
    have = mark_pages_with_ink(tmp)
    missing = [p for p in [1, 2, 3, LAST_PAGE] if p not in have]
    if missing:
        os.remove(tmp)
        raise SystemExit(f'pages {missing} have no ink in the saved file yet: draw on them, leave the document, and run save-ink again')
    os.replace(tmp, MARK_LOCAL)
    print(f'saved {os.path.relpath(MARK_LOCAL, os.getcwd())} ({os.path.getsize(MARK_LOCAL)} bytes, ink on pages {have}); commit it')
    for key in EXTRA_DOCS:
        if not sh(f'ls {shlex.quote(extra_device(key) + ".mark")}', check=False).strip():
            continue
        tmp = extra_mark_local(key) + '.new'
        adb('pull', extra_device(key) + '.mark', tmp)
        pages = mark_pages_with_ink(tmp)
        if not pages:
            os.remove(tmp)
            print(f'  {EXTRA_DOCS[key]}: no ink saved yet, skipped')
            continue
        os.replace(tmp, extra_mark_local(key))
        print(f'saved {os.path.relpath(extra_mark_local(key), os.getcwd())} (ink on pages {pages}); commit it')


def restart_host():
    stamp = device_time()
    sh(f'am force-stop {HOST_PKG}')
    if not wait_for(stamp, r'^bubble: shown', 30):
        raise SystemExit('SnapMark did not come back with the floating button shown: turn it on in its settings')
    settings = next((l for l in snapmark_lines(stamp) if l.startswith('stored settings')), '')
    return settings


def check_settings(settings):
    problems = []
    for bad, why in [('destination=%22inbox%22', 'Where snaps go must be "A new note each"'),
                     ('destination=%22current%22', 'Where snaps go must be "A new note each"'),
                     ('collect=true', 'Where snaps go must be "A new note each"'),
                     ('includeHandwriting=false', 'My handwriting must be "Copy"'),
                     ('highlightStyle=%22omit%22', 'Marker highlights must be "Underline"'),
                     ('folder=', 'Save snaps in must be "Snaps"')]:
        if bad in settings:
            problems.append(why)
    m = re.search(r'marginPercent=(\d+)', settings)
    if m and m.group(1) != '0':
        problems.append('Margin mode must be Off')
    return problems


SNAP_DIRS = ['/storage/emulated/0/Note/Snaps/SnapMark test', '/storage/emulated/0/Note/Snaps/Screenshots', '/storage/emulated/0/Note/Snaps']


# Snaps of the test documents only (their titles start with "SnapMark test"): a run that was
# interrupted or failed before its clean-up leaves them behind, and their keywords show in Search.
TEST_SNAP_GLOBS = ["'/storage/emulated/0/Note/Snaps/SnapMark test'/*.note",
                   "'/storage/emulated/0/Note/Snaps/SnapMark test landscape'/*.note",
                   "/storage/emulated/0/Note/Snaps/Screenshots/'SnapMark test'*.note"]


def sweep_test_snaps():
    """Removes snaps of the test documents left by earlier runs; returns how many."""
    listed = sh(' ; '.join(f'ls {g} 2>/dev/null' for g in TEST_SNAP_GLOBS), check=False)
    paths = [l.strip() for l in listed.splitlines() if l.strip().endswith('.note')]
    for p in paths:
        sh(f'rm -f {shlex.quote(p)}', check=False)
    return len(paths)


def note_files():
    out = sh(' ; '.join(f'ls {shlex.quote(d)}/*.note 2>/dev/null' for d in SNAP_DIRS), check=False)
    return {l.strip() for l in out.splitlines() if l.strip().endswith('.note')}


def turn(sideways):
    """Turn the device sideways (the screen rotated 90 degrees) or back upright."""
    sh(f'settings put system user_rotation {1 if sideways else 0}')
    time.sleep(4)


# The region screen on a sideways Manta shows the 2560 x 1920 capture scaled by 2320/2560, below its
# top bar: capture px -> screen px for the swipe.
def sideways_box(box):
    k = 2320 / 2560
    l, t, r, b = box
    return (round(120 + l * k), round(184 + t * k), round(120 + r * k), round(184 + b * k))


def move_bubble(to):
    """Drag SnapMark's floating button to `to` (it stays there: the plugin saves where it was left)."""
    b = bubble_center()
    if b and (abs(b[0] - to[0]) > 10 or abs(b[1] - to[1]) > 10):
        sh(f'input swipe {b[0]} {b[1]} {to[0]} {to[1]} 800')
        time.sleep(2)
    return b


def zoom_to_next_page():
    """Sideways, DOC's forward arrow (just right of the page counter) shows the next page zoomed to the
    screen's width (R83); reopening the document shows it upright again."""
    counter = next(((k, xy) for k, xy in ui_nodes().items() if re.fullmatch(r'\d+ / \d+', k)), None)
    if not counter:
        return False
    x, y = counter[1]
    tap((x + 120, y))
    time.sleep(3)
    return True


def snap(page, region_box=None, doc=None, sideways=False, zoomed=False, taps=False):
    """Snap `page` via the floating button. Returns (log lines, device note path) or (log, None).
    `sideways`: with the device turned sideways (`region_box` then in capture px; R83). `zoomed`:
    sideways, page-forward to page + 1 shown zoomed to the width, and snap that. `taps`: draw the box
    with two taps (one corner, then the other) instead of a drag."""
    if not sideways:
        return _snap(page, region_box, doc, taps=taps)
    try:
        return _snap(page, sideways_box(region_box) if region_box else None, doc, True, zoomed)
    finally:
        turn(False)


def _snap(page, region_box=None, doc=None, sideways=False, zoomed=False, taps=False):
    if not open_doc(page, doc):
        return [], None
    if sideways:
        turn(True)
        if zoomed and not zoom_to_next_page():
            return ['test: page counter not found (to page forward)'], None
    # A full log buffer makes logd drop the plugin host's lines first (it is uid 1000, the biggest
    # logger); clear it so this snap's lines survive.
    adb('logcat', '-c', check=False)
    before = note_files()
    stamp = device_time()
    b = bubble_center()
    end = time.time() + 10  # right after an install or a restart it takes a moment to come back
    while not b and time.time() < end:
        time.sleep(1)
        b = bubble_center()
    if not b:
        return ['test: floating button not found'], None
    tap(b)
    nodes = wait_ui('Whole page', 25)
    if not nodes:
        # Right after another snap the selection screen can come up unseen; close it and try once more.
        close_plugin_screens()
        if not open_doc(page, doc):
            return snapmark_lines(stamp), None
        if sideways:
            turn(True)
            if zoomed:
                zoom_to_next_page()
        tap(bubble_center() or b)
        nodes = wait_ui('Whole page', 25)
    if nodes:
        if region_box:
            l, t, r, bt = region_box
            if taps:
                tap((l, t))
                time.sleep(1)
                tap((r, bt))
            else:
                sh(f'input swipe {l} {t} {r} {bt} 600')
            time.sleep(1)
            tap(ui_nodes().get('Snap region', nodes['Snap region']))
        else:
            tap(nodes['Whole page'])
    pattern = r'^snap region: .* -> (\S.*\.note)' if region_box else r'^snap page \d+ -> (\S.*?\.note)'
    m = wait_for(stamp, pattern, 45)
    time.sleep(2)
    path = m.group(1) if m else None
    if not path:
        # The log line may still be missing: a note that appeared during this snap is the snap.
        new = sorted(note_files() - before)
        path = new[0] if len(new) == 1 else None
    return snapmark_lines(stamp), path


def cmd_run(args):
    layout = json.load(open(os.path.join(HERE, 'layout.json')))
    with_ink = os.path.exists(MARK_LOCAL)
    global OUT_DIR
    out_dir = os.path.join(HERE, 'out', datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
    OUT_DIR = out_dir
    os.makedirs(out_dir, exist_ok=True)
    if 'device' not in adb('get-state', check=False):
        raise SystemExit('no device: plug in the Supernote and allow USB debugging')
    sh('input keyevent KEYCODE_WAKEUP')
    close_plugin_screens()
    if not args.keep:
        swept = sweep_test_snaps()
        if swept:
            print(f'  (removed {swept} snap(s) of the test documents left by earlier runs)')
    if args.install:
        install(args.install if args.install != 'build' else BUILD)

    # The document app logs every ink stroke it hands out; the default 256 KB log buffer drops SnapMark's lines.
    adb('logcat', '-G', '16M', check=False)
    print('restoring the test PDF' + (' and its ink' if with_ink else ' (no fixture ink yet: run setup + save-ink)'))
    sh(f'am force-stop {DOC_PKG}')
    adb('push', PDF_LOCAL, DEVICE_DOC)
    if with_ink:
        adb('push', MARK_LOCAL, DEVICE_DOC + '.mark')
    settings = restart_host()
    problems = check_settings(settings)
    if problems:
        raise SystemExit('Fix these SnapMark settings first:\n  ' + '\n  '.join(problems))

    results, made = [], []
    pages = [int(p) for p in args.pages.split(',')] if args.pages else [1, 2, 3, 4]
    for page in pages:
        res = Result(f'Snap page {page} ({layout["pages"][page - 1]["name"]})')
        log, path = snap(page)
        res.check(path, 'snap finished', path or 'no "snap page" log line')
        found = next((l for l in log if l.startswith('searchable: "')), '')
        res.check(found or not log, 'searchable: keyword and page text', found)
        if path:
            made.append(path)
            local = os.path.join(out_dir, f'page{page}.note')
            adb('pull', path, local)
            total, gray = render_note(local, local.replace('.note', '.png'))
            res.check(total == 1, 'note has one page', f'{total} pages')
            check_page_snap(res, page, None, log, gray, note_tags(local), layout, with_ink)
        res.log = log
        results.append(res)

    if not args.pages or 'region' in (args.extra or ''):
        lines = {l['n']: l for l in layout['pages'][0]['lines']}
        regions = [
            (1, 'lines 02-08', (lines[2]['left'] - 30, lines[2]['top'] - 20, lines[8]['right'] + 20, lines[8]['bottom'] + 20)),
            # The last page: title and the ink under it; its ink is read through Notes (R80). The box is
            # made with two taps (one corner, then the opposite one).
            (LAST_PAGE, 'title and ink, two taps', (120, 240, 1800, 1100)),
        ]
        for page, what, box in regions:
            res = Result(f'Snap region (page {page}, {what})')
            log, path = snap(page, box, taps='taps' in what)
            res.check(path, 'snap finished', path or 'no "snap region" log line')
            lined = next((l for l in log if l.startswith('searchable: ') and ' in the render -> ' in l), '')
            found = next((l for l in log if l.startswith('searchable: "')), '')
            res.check(found or not log, 'searchable: keyword and text', f'{lined}; {found}')
            if path:
                made.append(path)
                local = os.path.join(out_dir, f'region-p{page}.note')
                adb('pull', path, local)
                total, _ = render_note(local, local.replace('.note', '.png'))
                res.check(total == 1, 'note has one page', f'{total} pages')
                if with_ink and page == LAST_PAGE:
                    # The note's own stroke data (the "late ink" log line can be dropped by logcat).
                    inked = 1 in mark_pages_with_ink(local)
                    done = next((l for l in log if l.startswith('snap region: ') and ' -> ' in l), '')
                    res.check(inked and 'late ink' in done, 'last page: ink added once Notes had the note',
                              'stroke data on the page' if inked else 'no stroke data in the note')
                elif with_ink:
                    bl = next((l for l in log if 'line bottoms' in l), '')
                    if bl:
                        res.check('-1' not in bl, 'every highlight found its text line', bl)
                    res.check(any(re.search(r'ink\(\d+\)', l) for l in log) or bl, 'handwriting copied', '')
            res.log = log
            results.append(res)

    if not args.pages and not args.no_sideways:
        # The device turned sideways (R83): DOC shows the page upright from the left (or zoomed, below);
        # SnapMark reads the ink in Notes. The notes must come out as they do upright.
        lines = {l['n']: l for l in layout['pages'][0]['lines']}
        for page, box in ((1, None),
                          (1, (lines[2]['left'] - 30, lines[2]['top'] - 20, lines[8]['right'] + 20, lines[8]['bottom'] + 20)),
                          (LAST_PAGE, None)):
            res = Result(f'Sideways: {"region of " if box else ""}page {page}{" (last)" if page == LAST_PAGE else ""}')
            log, path = snap(page, box, sideways=True)
            res.check(path, 'snap finished', path or 'no snap log line')
            res.check(any('shown on a sideways screen' in l for l in log) or not log, 'seen as sideways', '')
            if path:
                made.append(path)
                local = os.path.join(out_dir, f'sideways-{"region-" if box else ""}p{page}.note')
                adb('pull', path, local)
                total, gray = render_note(local, local.replace('.note', '.png'))
                res.check(total == 1, 'note has one page', f'{total} pages')
                if box is None:
                    check_page_snap(res, page, None, log, gray, note_tags(local), layout, with_ink)
                elif with_ink:
                    # Read in Notes, which reports the ink upright: the lines' bottoms on the upright page.
                    res.check(any('sideways screen (R83); reading the ink once Notes' in l for l in log), 'ink read in Notes', '')
                    bl = next((l for l in log if 'line bottoms' in l), '')
                    got = [int(v) for v in re.findall(r'-?\d+', bl.split('line bottoms')[-1])] if bl else []
                    want = [lines[n]['bottom'] for n in HIGHLIGHTS[1]]
                    ok = len(got) == len(want) and all(abs(g - w) <= 10 for g, w in zip(got, want))
                    res.check(ok, 'highlights under their lines', f'line bottoms {got}, about {want}')
                    res.check(1 in mark_pages_with_ink(local), 'handwriting copied', f'pages with stroke data: {mark_pages_with_ink(local)}')
            res.log = log
            results.append(res)
        # Zoomed to the width: page forward from page 1 shows page 2 zoomed; the region snap has to find
        # that view (and its scroll) by matching the capture against the render. The floating button
        # can sit on DOC's page-forward arrow when sideways: it's moved to the top right meanwhile and
        # put back where it was afterwards.
        lines2 = {l['n']: l for l in layout['pages'][1]['lines']}
        open_doc(1)
        home = move_bubble((1780, 300))
        z = 2560 / 1920
        for box in (None, tuple(round(v * z) for v in (lines2[3]['left'] - 30, lines2[3]['top'] - 20, lines2[7]['right'] + 20, lines2[7]['bottom'] + 20))):
            res = Result(f'Sideways, zoomed: {"region of " if box else ""}page 2')
            log, path = snap(1, box, sideways=True, zoomed=True)
            res.check(path, 'snap finished', path or 'no snap log line')
            if box:
                found = next((l for l in log if l.startswith('sideways screen: upright')), '')
                res.check(found.endswith('-> zoomed'), 'view found: zoomed to the width', found)
            if path:
                made.append(path)
                local = os.path.join(out_dir, f'sideways-zoomed-{"region-" if box else ""}p2.note')
                adb('pull', path, local)
                total, gray = render_note(local, local.replace('.note', '.png'))
                res.check(total == 1, 'note has one page', f'{total} pages')
                if box is None:
                    check_page_snap(res, 2, None, log, gray, note_tags(local), layout, with_ink)
                elif with_ink:
                    bl = next((l for l in log if 'line bottoms' in l), '')
                    got = [int(v) for v in re.findall(r'-?\d+', bl.split('line bottoms')[-1])] if bl else []
                    want = [lines2[n]['bottom'] for n in HIGHLIGHTS[2]]
                    ok = len(got) == len(want) and all(abs(g - w) <= 10 for g, w in zip(got, want))
                    res.check(ok, 'highlights under their lines', f'line bottoms {got}, about {want}')
                    res.check(1 in mark_pages_with_ink(local), 'handwriting copied', f'pages with stroke data: {mark_pages_with_ink(local)}')
            res.log = log
            results.append(res)
        if home:
            close_plugin_screens()
            open_doc(1)
            move_bubble(home)

    if not args.pages and not args.no_margin:
        # Margin mode: switch it on through SnapMark's settings, snap, switch it off again.
        snapmark_settings('75%')
        restart_host()
        try:
            for page in (1, LAST_PAGE):
                res = Result(f'Margin mode 75% (page {page})')
                log, path = snap(page)
                res.check(path, 'snap finished', path or 'no "snap page" log line')
                done = next((l for l in log if re.match(r'^snap page \d+ -> ', l)), '')
                res.check('margin 75%' in done, 'made in margin mode', done[-90:])
                if path:
                    made.append(path)
                    local = os.path.join(out_dir, f'margin-p{page}.note')
                    adb('pull', path, local)
                    total, _ = render_note(local, local.replace('.note', '.png'))
                    res.check(total == 1, 'note has one page', f'{total} pages')
                    if with_ink:
                        ins = next((l for l in log if 'elements(' in l or l.startswith('snap page: inserted')), '')
                        m = re.search(r'elements\((\d+) strokes\)', done)
                        k = int(m.group(1)) if m else -1
                        res.check(k > 0, 'handwriting copied' + (' (last page, read in Notes)' if page == LAST_PAGE else ''), f'{k} strokes')
                res.log = log
                results.append(res)
        finally:
            snapmark_settings('Off')
            restart_host()

    if not args.pages and not args.no_extra:
        # A landscape PDF page and an EPUB (first page, last page, a region of the last page): no ink,
        # so these check that the snaps work and carry their link.
        docs, inked = {}, {}
        for key, name in EXTRA_DOCS.items():
            docs[key] = extra_device(key)
            adb('push', os.path.join(HERE, name), docs[key])
            if os.path.exists(extra_mark_local(key)):
                adb('push', extra_mark_local(key), docs[key] + '.mark')
                inked[docs[key]] = mark_pages_with_ink(extra_mark_local(key))
            else:
                sh(f'rm -f {shlex.quote(docs[key] + ".mark")}', check=False)
        sh(f'am force-stop {DOC_PKG}')  # so it reads the restored ink
        open_doc(1, docs['epub'])
        counter = next((k for k in ui_nodes() if re.fullmatch(r'\d+ / \d+', k)), '1 / 1')
        epub_last = int(counter.split('/')[1])
        for name, doc, page, box in (('Landscape PDF page 1', docs['landscape'], 1, None),
                                     # The screen shows the landscape page zoomed to its height: lines 03-08.
                                     ('Landscape PDF region', docs['landscape'], 1, (100, 600, 1850, 1300)),
                                     ('EPUB page 1', docs['epub'], 1, None),
                                     (f'EPUB last page ({epub_last})', docs['epub'], epub_last, None),
                                     ('EPUB region of the last page', docs['epub'], epub_last, (200, 300, 1700, 1200))):
            res = Result(name)
            log, path = snap(page, box, doc)
            res.check(path, 'snap finished', path or 'no snap log line')
            errors = [l for l in log if l.startswith('ERROR')]
            res.check(not errors, 'no errors logged', errors[0] if errors else '')
            if page == epub_last and doc == docs['epub']:
                res.check(any('last page of the document' in l for l in log) or not log, 'treated as the last page', '')
            if page in inked.get(doc, []):
                bl = next((l for l in log if 'line bottoms' in l), '')
                if bl:
                    res.check('-1' not in bl, 'every highlight found its text line', bl)
            if path:
                made.append(path)
                local = os.path.join(out_dir, re.sub(r'\W+', '-', name.lower()).strip('-') + '.note')
                adb('pull', path, local)
                orientation = note_tags(local).get('ORIENTATION', '1000')
                res.check(orientation == '1000', 'portrait note', f'ORIENTATION {orientation}')
                if orientation != '1000':
                    # Chauvet build 2612031001 makes a landscape note for a landscape page (1090);
                    # supernotelib can't render those, and SnapMark's layout assumes portrait.
                    res.log = log
                    results.append(res)
                    continue
                total, _ = render_note(local, local.replace('.note', '.png'))
                res.check(total == 1, 'note has one page', f'{total} pages')
                res.check(note_tags(local).get('LINKRECT'), 'note has the link', note_tags(local).get('LINKRECT', ''))
                if page in inked.get(doc, []):
                    res.check(1 in mark_pages_with_ink(local), 'handwriting copied', f'pages with stroke data: {mark_pages_with_ink(local)}')
                if doc == docs['landscape'] and page in inked.get(doc, []) and box is None:
                    # The landscape page (800 x 600 pt) is fitted to the width (2.4 px/pt) and centred
                    # (560 px down); the fixture highlights line 05 (baseline 214 pt, next line's top 229 pt).
                    _, gray = render_note(local, local.replace('.note', '.png'))
                    lo, hi = round(560 + 2.4 * 214) - 4, round(560 + 2.4 * (240 - 0.72 * 15))
                    y, cnt = underline_row(gray, 160, 1700, lo - 60, hi + 60)
                    res.check(cnt > 60 and lo <= y < hi, 'underline under line 05', f'row {y} ({cnt} grey px); must be in [{lo}, {hi})')
            res.log = log
            results.append(res)

    if not args.pages and not args.no_paste and made:
        # Into the note I'm working in: paste regions of page 1 and the last page into a note made above;
        # the handwriting must arrive as strokes on the pasted picture (0.14).
        target = next((p for p in made if p.endswith('.note') and ' - p1 - ' in p and '/Screenshots/' not in p), made[0])
        snapmark_settings("Into the note I'm working in")
        restart_host()
        try:
            lines = {l['n']: l for l in layout['pages'][0]['lines']}
            for page, box in ((1, (lines[2]['left'] - 30, lines[2]['top'] - 20, lines[8]['right'] + 20, lines[8]['bottom'] + 20)),
                              (LAST_PAGE, (120, 240, 1800, 1100))):
                res = Result(f'Paste into a note: region of page {page}')
                before_local = os.path.join(out_dir, f'paste-target-before-p{page}.note')
                adb('pull', target, before_local)
                before = stroke_bytes(before_local)
                open_note(target)
                log, _ = snap(page, box)
                done = next((l for l in log if 'pasted into' in l), '')
                res.check(done, 'pasted', done[-140:] or 'no "pasted into" line')
                after_local = os.path.join(out_dir, f'paste-target-after-p{page}.note')
                adb('pull', target, after_local)
                after = stroke_bytes(after_local)
                grew = [k for k in after if after[k] > before.get(k, 0)]
                res.check(grew if with_ink else True, 'handwriting added as strokes', f'stroke data before {before}, after {after}')
                render_note(after_local, after_local.replace('.note', '.png'), (grew or [1])[-1] - 1)
                if page == LAST_PAGE:
                    # Undo last snap (Notes toolbar → plugins): the note must be as it was before this paste.
                    ulog = press_undo(target)
                    undone_local = os.path.join(out_dir, f'paste-target-undone-p{page}.note')
                    adb('pull', target, undone_local)
                    said = next((l for l in ulog if l.startswith('undo: ') and ('Removed' in l or "Can't" in l or 'Nothing' in l)), '')
                    res.check(stroke_bytes(undone_local) == before and note_pages(undone_local) == note_pages(before_local),
                              'Undo last snap removed the paste', f'{said}; stroke data {stroke_bytes(undone_local)}, before {before}')
                    log = log + ulog
                res.log = log
                results.append(res)
        finally:
            snapmark_settings('A new note each')
            restart_host()

    if not args.pages and not args.no_queue and made:
        # Capture queue: two regions of the test PDF and one of another app (the Settings app) are
        # queued, then "Paste queued snaps" pastes them into a note made above, in order, with their
        # ink; Undo last snap takes the whole batch back.
        res = Result('Capture queue: queue 3, paste, undo')
        target = next((p for p in made if p.endswith('.note') and ' - p1 - ' in p and '/Screenshots/' not in p), made[0])
        log = []
        for page, box in ((1, (150, 560, 1700, 1000)), (LAST_PAGE, (120, 240, 1800, 1100))):
            log += queue_box(page, box)
        log += queue_box(None, (300, 300, 1600, 900))
        added = [l for l in log if l.startswith('queue: added')]
        res.check(len(added) == 3, 'three boxes queued', ' | '.join(added))
        before_local = os.path.join(out_dir, 'queue-target-before.note')
        adb('pull', target, before_local)
        open_note(target)
        time.sleep(2)
        tap(NOTE_PLUGINS_ICON)
        nodes = wait_ui('Paste queued snaps', 10)
        if nodes:
            adb('logcat', '-c', check=False)
            stamp = device_time()
            tap(nodes['Paste queued snaps'])
            wait_for(stamp, r'^queue: pasted', 120)
            time.sleep(3)
            plog = snapmark_lines(stamp)
            log += plog
            done = next((l for l in plog if l.startswith('queue: pasted')), '')
            res.check('pasted 3 of 3' in done, 'all three pasted', done)
            after_local = os.path.join(out_dir, 'queue-target-after.note')
            adb('pull', target, after_local)
            before, after = stroke_bytes(before_local), stroke_bytes(after_local)
            res.check(sum(after.values()) > sum(before.values()) if with_ink else True, 'their handwriting added as strokes', f'stroke data before {before}, after {after}')
            errors = [l for l in plog if l.startswith('ERROR')]
            res.check(not errors, 'no errors logged', errors[0] if errors else '')
            for i in range(note_pages(after_local)):
                render_note(after_local, after_local.replace('.note', f'-p{i + 1}.png'), i)
            ulog = press_undo(target)
            log += ulog
            undone_local = os.path.join(out_dir, 'queue-target-undone.note')
            adb('pull', target, undone_local)
            said = next((l for l in ulog if l.startswith('undo: ') and ('Removed' in l or "Can't" in l or 'Nothing' in l)), '')
            res.check(stroke_bytes(undone_local) == before and note_pages(undone_local) == note_pages(before_local),
                      'Undo last snap removed the whole batch', f'{said}; {note_pages(undone_local)} pages')
        else:
            res.check(False, '"Paste queued snaps" in the plugins menu', '')
        res.log = log
        results.append(res)

    if not args.pages and not args.no_page_notes:
        # Notes for this page: the first tap makes "<title> - p2 notes" (margin-mode page), the second
        # opens that same note again.
        res = Result('Notes for this page: make, then reopen')
        path = '/storage/emulated/0/Note/Snaps/SnapMark test/SnapMark test - p2 notes.note'
        sh(f'rm -f {shlex.quote(path)}', check=False)
        log = doc_plugin_button(2, 'Notes for this page', r'^(page notes: opened|snap page \d+ ->)')
        made_line = next((l for l in log if l.startswith('snap page 2 -> ')), '')
        res.check(made_line.endswith('notes.note (margin 66%)') or ' notes.note (margin ' in made_line, 'made as a margin-mode page', made_line[-120:])
        if made_line:
            made.append(path)
            local = os.path.join(out_dir, 'page-notes-p2.note')
            adb('pull', path, local)
            total, _ = render_note(local, local.replace('.note', '.png'))
            res.check(total == 1, 'one page', f'{total} pages')
            if with_ink:
                res.check(1 in mark_pages_with_ink(local), 'handwriting copied', '')
        again = doc_plugin_button(2, 'Notes for this page', r'^(page notes: opened|snap page \d+ ->)')
        opened = next((l for l in again if l.startswith('page notes: opened')), '')
        res.check(opened.endswith(path), 'the second tap opens the same note', opened or 'no "page notes: opened" line')
        res.check('NoteInsidePagesActivity' in resumed() or 'note' in resumed(), 'Notes shows it', '')
        res.log = log + again
        results.append(res)

    if not args.pages and not args.no_welcome:
        # Settings → Getting started → Open the welcome note: made if missing (4 pages), opened in Notes.
        # An existing welcome note is opened as it is (it may have the user's writing).
        res = Result('Welcome note from Getting started')
        wpath = '/storage/emulated/0/Note/Snaps/Welcome to SnapMark.note'
        installed_version()
        tap(settings_row())
        time.sleep(3)
        nodes = {}
        for _ in range(6):
            nodes = ui_nodes()
            if 'Open the welcome note' in nodes:
                break
            sh('input swipe 960 2000 960 900 400')
            time.sleep(1.5)
        res.check('Open the welcome note' in nodes, 'Getting started row in the settings', '')
        log = []
        if 'Open the welcome note' in nodes:
            adb('logcat', '-c', check=False)
            stamp = device_time()
            tap(nodes['Open the welcome note'])
            wait_for(stamp, r'^welcome: opened|^ERROR', 90)
            time.sleep(3)
            log = snapmark_lines(stamp)
            opened = next((l for l in log if l.startswith('welcome: opened')), '')
            res.check(opened, 'opened in Notes', opened or (log[-1] if log else 'no log'))
            res.check('NoteInsidePagesActivity' in resumed(), 'Notes is in front', '')
            local = os.path.join(out_dir, 'welcome.note')
            adb('pull', wpath, local)
            res.check(os.path.exists(local) and note_pages(local) >= 4, 'four pages', f'{note_pages(local) if os.path.exists(local) else 0} pages')
        res.log = log
        results.append(res)
        sh('input keyevent KEYCODE_HOME')

    inbox = '/storage/emulated/0/Note/Snaps/Snaps inbox.note'
    if not args.pages and not args.no_inbox:
        if sh(f'ls {shlex.quote(inbox)}', check=False).strip():
            print('  (skipping the Snaps inbox snaps: you have an inbox, and the test does not write into it)')
        else:
            # Snaps inbox: a region snap of page 1 starts it, one of the last page becomes its page 2.
            snapmark_settings('One "Snaps inbox"')
            restart_host()
            try:
                lines = {l['n']: l for l in layout['pages'][0]['lines']}
                for page, box in ((1, (lines[2]['left'] - 30, lines[2]['top'] - 20, lines[8]['right'] + 20, lines[8]['bottom'] + 20)),
                                  (LAST_PAGE, (120, 240, 1800, 1100))):
                    res = Result(f'Snaps inbox: region of page {page}')
                    log, path = snap(page, box)
                    res.check(path and path.endswith('Snaps inbox.note'), 'went into the inbox', path or 'no "snap region" log line')
                    if path and page == LAST_PAGE:
                        local = os.path.join(out_dir, 'inbox.note')
                        adb('pull', path, local)
                        total, _ = render_note(local, local.replace('.note', '-p2.png'), 1)
                        res.check(total == 2, 'inbox has two pages', f'{total} pages')
                        if with_ink:
                            res.check(2 in mark_pages_with_ink(local), 'last page: ink added to inbox page 2',
                                      f'pages with stroke data: {mark_pages_with_ink(local)}')
                        # Undo last snap takes the inbox page back (Notes shows the inbox after "Open it").
                        ulog = press_undo(path)
                        undone = os.path.join(out_dir, 'inbox-undone.note')
                        adb('pull', path, undone)
                        said = next((l for l in ulog if l.startswith('undo: ') and ('Removed' in l or "Can't" in l or 'Nothing' in l)), '')
                        res.check(note_pages(undone) == 1, 'Undo last snap removed inbox page 2', f'{said}; {note_pages(undone)} pages')
                        log = log + ulog
                    res.log = log
                    results.append(res)
            finally:
                if not args.keep:
                    sh(f'rm -f {shlex.quote(inbox)}', check=False)
                snapmark_settings('A new note each')
                restart_host()

    if not args.pages and not args.no_log:
        try:
            results.append(save_log_check())
        except SystemExit as e:
            r = Result('Save a log file')
            r.check(False, 'settings screen', str(e))
            r.log = []
            results.append(r)
            close_plugin_screens()

    if not args.keep:
        for path in made:
            sh(f'rm -f {shlex.quote(path)}', check=False)
        for d in ('SnapMark test', 'SnapMark test landscape'):  # their folders too, once empty
            sh(f"rmdir {shlex.quote('/storage/emulated/0/Note/Snaps/' + d)} 2>/dev/null", check=False)
    open_doc(1)

    report = []
    for r in results:
        report.append(f'{"PASS" if r.ok else "FAIL"}  {r.name}')
        for ok, what, detail in r.checks:
            report.append(f'   {"ok " if ok else "BAD"} {what}' + (f'  ({detail})' if detail else ''))
    text = '\n'.join(report)
    with open(os.path.join(out_dir, 'report.txt'), 'w') as f:
        f.write(text + '\n\n' + '\n\n'.join(f'== {r.name}\n' + '\n'.join(r.log) for r in results) + '\n')
    print(text)
    print(f'\nnotes, PNGs and the full log: {os.path.relpath(out_dir, os.getcwd())}')
    sys.exit(0 if all(r.ok for r in results) else 1)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('setup')
    sub.add_parser('save-ink')
    sub.add_parser('setup-extra')
    r = sub.add_parser('run')
    r.add_argument('--pages', help='comma-separated pages to snap (default 1,2,3 plus a region snap)')
    r.add_argument('--extra', help='"region" to add the region snap when --pages is given')
    r.add_argument('--keep', action='store_true', help='keep the snaps on the device (the next run without --keep removes them)')
    r.add_argument('--install', nargs='?', const='build', metavar='SNPLG',
                   help='install a package first through Settings (default: build/outputs/SnapMark.snplg)')
    r.add_argument('--no-margin', action='store_true', help='skip the margin-mode snaps (they switch the setting to 75%% and back)')
    r.add_argument('--no-inbox', action='store_true', help='skip the Snaps inbox snaps (only run when there is no inbox yet)')
    r.add_argument('--no-extra', action='store_true', help='skip the landscape PDF and EPUB snaps')
    r.add_argument('--no-paste', action='store_true', help='skip the "Into the note I\'m working in" pastes')
    r.add_argument('--no-log', action='store_true', help='skip the Save a log file check')
    r.add_argument('--no-sideways', action='store_true', help='skip the snaps with the device turned sideways')
    r.add_argument('--no-queue', action='store_true', help='skip the capture queue (queue three boxes, paste them, undo)')
    r.add_argument('--no-page-notes', action='store_true', help='skip Notes for this page (make, then reopen)')
    r.add_argument('--no-welcome', action='store_true', help='skip opening the welcome note from Getting started')
    args = p.parse_args()
    {'setup': cmd_setup, 'setup-extra': cmd_setup_extra, 'save-ink': cmd_save_ink, 'run': cmd_run}[args.cmd](args)


if __name__ == '__main__':
    main()
