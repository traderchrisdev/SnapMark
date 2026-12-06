package com.snapmark;

import android.app.ActivityManager;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.PixelFormat;
import android.graphics.Rect;
import android.graphics.RectF;
import android.graphics.drawable.GradientDrawable;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.Settings;
import android.util.DisplayMetrics;
import android.util.Log;
import android.view.Display;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.Surface;
import android.view.View;
import android.view.WindowManager;
import android.widget.ImageView;

import androidx.annotation.NonNull;

import com.facebook.react.bridge.Arguments;
import com.facebook.react.bridge.Promise;
import com.facebook.react.bridge.ReactApplicationContext;
import com.facebook.react.bridge.ReactContextBaseJavaModule;
import com.facebook.react.bridge.ReactMethod;
import com.facebook.react.bridge.ReadableArray;
import com.facebook.react.bridge.ReadableMap;
import com.facebook.react.bridge.WritableArray;
import com.facebook.react.bridge.WritableMap;
import com.facebook.react.modules.core.DeviceEventManagerModule;

import java.io.BufferedOutputStream;
import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.DataOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.lang.reflect.Method;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.zip.CRC32;
import java.util.zip.Deflater;
import java.util.zip.DeflaterOutputStream;

/**
 * SnapMark's native side: the floating capture button, screen capture, and bringing NOTE to the
 * front from any app (SPIKES.md §1l). PluginHost runs as the system uid (R58), so none of this
 * needs a permission prompt; keep this surface small.
 *
 * The overlay technique (TYPE_APPLICATION_OVERLAY from PluginHost; orphaned bubbles found through
 * WindowManagerGlobal) follows SuperDashboard (github.com/AgP42/SuperDashboard, MIT).
 */
public class SnapMarkNativeModule extends ReactContextBaseJavaModule {
    private static final String NAME = "SnapMarkNative";
    private static final String TAP_EVENT = "snapmarkBubbleTap";
    private static final String TAG = "SnapMark";
    private static final String BUBBLE_TAG = "SNAPMARK_BUBBLE";
    private static final String NOTE_PKG = "com.ratta.supernote.note";
    /** Time for the compositor to drop the bubble before the capture (150 ms keeps it out, R60). */
    private static final int HIDE_MS = 150;
    private static final Pattern RESUMED = Pattern.compile("mResumedActivity: ActivityRecord\\{\\S+ u\\d+ (\\S+)/(\\S+)");
    /** Button: a 22 dp icon in a 5 dp margin, ~5 mm across on a 300 dpi panel. */
    private static final int ICON_DP = 22;
    private static final int PAD_DP = 5;
    /** Where the user last dragged the button, kept across PluginHost restarts and plugin updates. */
    private static final String PREFS = "snapmark_bubble";
    /** Movement (dp) that turns a touch into a drag. A fingertip wobbles more than the pen nib. */
    private static final int PEN_SLOP_DP = 8;
    private static final int FINGER_SLOP_DP = 16;
    /**
     * Default spot: inside NOTE's file-name box at the bottom right, one of the areas where NOTE keeps
     * the pen from writing (the box is x 1042..1792, y 2444..2560 on the Manta: 68 dp from the right,
     * 62 dp high). Elsewhere over a page, a pen tap on the button also leaves a dot of ink below it.
     */
    private static final int DOCK_RIGHT_DP = 68;
    private static final int DOCK_BAR_DP = 62;

    // One bubble per process. Taps go to the newest React context (a plugin reload makes a new one).
    private static ReactApplicationContext currentContext;
    private static WindowManager wm;
    private static View overlayView;
    private static WindowManager.LayoutParams overlayParams;
    private static int lastX = -1, lastY = -1;

    private final Handler main = new Handler(Looper.getMainLooper());
    private int startX, startY;
    private float startRawX, startRawY;
    private boolean dragging;
    private int slop;
    private float moved;

    public SnapMarkNativeModule(ReactApplicationContext context) {
        super(context);
        currentContext = context;
    }

    @NonNull
    @Override
    public String getName() {
        return NAME;
    }

    // ---- Floating button ----------------------------------------------------------------------

    @ReactMethod
    public void showBubble(Promise promise) {
        main.post(() -> {
            try {
                Context ctx = getReactApplicationContext();
                if (!Settings.canDrawOverlays(ctx)) {
                    promise.reject("E_NO_OVERLAY", "PluginHost may not draw over other apps");
                    return;
                }
                removeOverlay();
                clearTaggedBubbles();
                wm = (WindowManager) ctx.getSystemService(Context.WINDOW_SERVICE);

                ImageView panel = new ImageView(ctx);
                panel.setTag(BUBBLE_TAG);
                panel.setImageBitmap(viewfinderIcon(dp(ICON_DP)));
                panel.setScaleType(ImageView.ScaleType.CENTER);
                panel.setPadding(dp(PAD_DP), dp(PAD_DP), dp(PAD_DP), dp(PAD_DP));
                GradientDrawable bg = new GradientDrawable();
                bg.setColor(Color.WHITE);
                bg.setCornerRadius(dp(10));
                bg.setStroke(Math.max(2, dp(1)), Color.BLACK);
                panel.setBackground(bg);

                // TRANSLUCENT, not OPAQUE: e-ink compositors fill an opaque window's rounded corners black.
                overlayParams = new WindowManager.LayoutParams(
                        WindowManager.LayoutParams.WRAP_CONTENT,
                        WindowManager.LayoutParams.WRAP_CONTENT,
                        WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                        WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE | WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL,
                        PixelFormat.TRANSLUCENT);
                overlayParams.gravity = Gravity.TOP | Gravity.START;
                if (lastX < 0) {
                    SharedPreferences prefs = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
                    lastX = prefs.getInt("x", -1);
                    lastY = prefs.getInt("y", -1);
                }
                int size = dp(ICON_DP + 2 * PAD_DP);
                // A saved spot is kept on screen (it may be from the other orientation).
                int dockX = screenW() - dp(DOCK_RIGHT_DP) - size - dp(4);
                int dockY = screenH() - (dp(DOCK_BAR_DP) + size) / 2;
                overlayParams.x = clamp(lastX >= 0 ? lastX : dockX, 0, Math.max(0, screenW() - size));
                overlayParams.y = clamp(lastY >= 0 ? lastY : dockY, 0, Math.max(0, screenH() - size));

                // Tap = capture, drag = move. No long-press: slow e-ink taps would trigger it.
                panel.setOnTouchListener((v, ev) -> {
                    switch (ev.getAction()) {
                        case MotionEvent.ACTION_DOWN:
                            startX = overlayParams.x;
                            startY = overlayParams.y;
                            startRawX = ev.getRawX();
                            startRawY = ev.getRawY();
                            dragging = false;
                            moved = 0;
                            slop = dp(ev.getToolType(0) == MotionEvent.TOOL_TYPE_FINGER ? FINGER_SLOP_DP : PEN_SLOP_DP);
                            return true;
                        case MotionEvent.ACTION_MOVE: {
                            float dx = ev.getRawX() - startRawX, dy = ev.getRawY() - startRawY;
                            moved = Math.max(moved, Math.max(Math.abs(dx), Math.abs(dy)));
                            if (!dragging && moved > slop) dragging = true;
                            if (dragging) {
                                overlayParams.x = clamp(startX + (int) dx, 0, Math.max(0, screenW() - v.getWidth()));
                                overlayParams.y = clamp(startY + (int) dy, 0, Math.max(0, screenH() - v.getHeight()));
                                lastX = overlayParams.x;
                                lastY = overlayParams.y;
                                try { wm.updateViewLayout(overlayView, overlayParams); } catch (Exception ignored) {}
                            }
                            return true;
                        }
                        case MotionEvent.ACTION_UP:
                            Log.i(TAG, "bubble " + (dragging ? "dragged" : "tapped") + " by " + toolName(ev.getToolType(0))
                                    + " (moved " + Math.round(moved) + " px, slop " + slop + ")");
                            if (dragging) {
                                savePosition();
                            } else {
                                onTap();
                            }
                            return true;
                        case MotionEvent.ACTION_CANCEL:
                            Log.i(TAG, "bubble touch cancelled (" + toolName(ev.getToolType(0)) + ", moved " + Math.round(moved) + " px)");
                            return true;
                        default:
                            return false;
                    }
                });

                overlayView = panel;
                wm.addView(overlayView, overlayParams);
                promise.resolve(true);
            } catch (Exception e) {
                promise.reject("E_SHOW_BUBBLE", e.toString(), e);
            }
        });
    }

    @ReactMethod
    public void hideBubble(Promise promise) {
        main.post(() -> {
            removeOverlay();
            promise.resolve(true);
        });
    }

    /** Remove every SnapMark bubble in this process, including orphans from a previous plugin version. */
    @ReactMethod
    public void clearAllBubbles(Promise promise) {
        main.post(() -> promise.resolve(clearTaggedBubbles()));
    }

    private static String toolName(int toolType) {
        switch (toolType) {
            case MotionEvent.TOOL_TYPE_FINGER: return "finger";
            case MotionEvent.TOOL_TYPE_STYLUS: return "pen";
            case MotionEvent.TOOL_TYPE_ERASER: return "pen eraser";
            default: return "tool " + toolType;
        }
    }

    private void savePosition() {
        getReactApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .edit().putInt("x", lastX).putInt("y", lastY).apply();
    }

    private void onTap() {
        ReactApplicationContext ctx = currentContext;
        if (ctx == null || !ctx.hasActiveReactInstance()) {
            // The plugin is gone (disabled or uninstalled): the bubble has nobody to talk to.
            Log.i(TAG, "bubble tap without a live plugin: removing the bubble");
            removeOverlay();
            return;
        }
        ctx.getJSModule(DeviceEventManagerModule.RCTDeviceEventEmitter.class).emit(TAP_EVENT, Arguments.createMap());
    }

    private void removeOverlay() {
        if (overlayView != null && wm != null) {
            try { wm.removeView(overlayView); } catch (Exception ignored) {}
        }
        overlayView = null;
    }

    @SuppressWarnings("unchecked")
    private int clearTaggedBubbles() {
        int removed = 0;
        try {
            Class<?> wmg = Class.forName("android.view.WindowManagerGlobal");
            Object inst = wmg.getMethod("getInstance").invoke(null);
            java.lang.reflect.Field f = wmg.getDeclaredField("mViews");
            f.setAccessible(true);
            List<View> views = (List<View>) f.get(inst);
            WindowManager w = (WindowManager) getReactApplicationContext().getSystemService(Context.WINDOW_SERVICE);
            for (View v : new ArrayList<>(views)) {
                if (v != null && BUBBLE_TAG.equals(v.getTag())) {
                    try { w.removeViewImmediate(v); removed++; } catch (Exception ignored) {}
                }
            }
        } catch (Throwable t) {
            Log.w(TAG, "clearTaggedBubbles: " + t);
        }
        if (removed > 0) overlayView = null;
        return removed;
    }

    /** Take the bubble off screen (true) or put it back (false), waiting for the main thread. */
    private void setBubbleHidden(boolean hidden) throws InterruptedException {
        CountDownLatch done = new CountDownLatch(1);
        main.post(() -> {
            try {
                if (overlayView != null && wm != null) {
                    if (hidden) {
                        wm.removeViewImmediate(overlayView);
                    } else if (overlayView.getParent() == null) {
                        wm.addView(overlayView, overlayParams);
                    }
                }
            } catch (Exception e) {
                Log.w(TAG, "setBubbleHidden(" + hidden + "): " + e);
            } finally {
                done.countDown();
            }
        });
        done.await(2, TimeUnit.SECONDS);
    }

    // ---- Screen capture ------------------------------------------------------------------------

    /**
     * Capture the screen (without the bubble), shrink it into the part of the page that NOTE's
     * toolbars leave free (insets in dp), and write an 8-bit gray PNG to outPath.
     */
    @ReactMethod
    public void captureScreen(String outPath, ReadableMap insetsDp, Promise promise) {
        new Thread(() -> {
            boolean hidden = false;
            try {
                long t0 = SystemClock.uptimeMillis();
                if (overlayView != null) {
                    setBubbleHidden(true);
                    hidden = true;
                    Thread.sleep(HIDE_MS);
                }
                long s0 = SystemClock.uptimeMillis();
                Bitmap shot = screenshot();
                long shotMs = SystemClock.uptimeMillis() - s0;
                if (hidden) {
                    setBubbleHidden(false);
                    hidden = false;
                }
                Bitmap soft = shot.getConfig() == Bitmap.Config.HARDWARE ? shot.copy(Bitmap.Config.ARGB_8888, false) : shot;
                if (soft != shot) shot.recycle();
                WritableMap m = fitAndWrite(soft, new File(outPath), insetsDp);
                m.putDouble("shotMs", shotMs);
                m.putDouble("totalMs", SystemClock.uptimeMillis() - t0);
                promise.resolve(m);
            } catch (Throwable e) {
                Log.e(TAG, "captureScreen failed", e);
                promise.reject("E_CAPTURE", e.toString(), e);
            } finally {
                if (hidden) {
                    try { setBubbleHidden(false); } catch (InterruptedException ignored) {}
                }
            }
        }).start();
    }

    /** The same shrink-and-write for an existing image (native screenshots in "Annotate screenshot"). */
    @ReactMethod
    public void fitImage(String srcPath, String outPath, ReadableMap insetsDp, Promise promise) {
        new Thread(() -> {
            try {
                long t0 = SystemClock.uptimeMillis();
                BitmapFactory.Options o = new BitmapFactory.Options();
                o.inPreferredConfig = Bitmap.Config.ARGB_8888;
                o.inMutable = false;
                Bitmap src = BitmapFactory.decodeFile(srcPath, o);
                if (src == null) throw new IOException("cannot decode " + srcPath);
                WritableMap m = fitAndWrite(src, new File(outPath), insetsDp);
                m.putDouble("totalMs", SystemClock.uptimeMillis() - t0);
                promise.resolve(m);
            } catch (Throwable e) {
                Log.e(TAG, "fitImage failed", e);
                promise.reject("E_FIT_IMAGE", e.toString(), e);
            }
        }).start();
    }

    /**
     * "Choose a region": the `crop` part of srcPath (px) drawn into `dst` (px) of a white page the size
     * of the source, written as a gray PNG. The placement is worked out in JS (core/region.ts).
     */
    @ReactMethod
    public void cropInto(String srcPath, String outPath, ReadableMap crop, ReadableMap dst, Promise promise) {
        new Thread(() -> {
            try {
                long t0 = SystemClock.uptimeMillis();
                BitmapFactory.Options o = new BitmapFactory.Options();
                o.inPreferredConfig = Bitmap.Config.ARGB_8888;
                Bitmap src = BitmapFactory.decodeFile(srcPath, o);
                if (src == null) throw new IOException("cannot decode " + srcPath);
                int w = src.getWidth(), h = src.getHeight();
                Bitmap page = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
                Canvas cv = new Canvas(page);
                cv.drawColor(Color.WHITE);
                cv.drawBitmap(src,
                        new Rect(crop.getInt("left"), crop.getInt("top"), crop.getInt("right"), crop.getInt("bottom")),
                        new RectF(dst.getInt("left"), dst.getInt("top"), dst.getInt("right"), dst.getInt("bottom")),
                        new Paint(Paint.FILTER_BITMAP_FLAG | Paint.ANTI_ALIAS_FLAG));
                src.recycle();
                long e0 = SystemClock.uptimeMillis();
                writeGrayPng(page, new File(outPath));
                page.recycle();
                WritableMap m = Arguments.createMap();
                m.putInt("width", w);
                m.putInt("height", h);
                m.putDouble("encodeMs", SystemClock.uptimeMillis() - e0);
                m.putDouble("totalMs", SystemClock.uptimeMillis() - t0);
                promise.resolve(m);
            } catch (Throwable e) {
                Log.e(TAG, "cropInto failed", e);
                promise.reject("E_CROP", e.toString(), e);
            }
        }).start();
    }

    /** Just the `crop` part of an image, as an image of that size (to paste into a note). */
    @ReactMethod
    public void cutOut(String srcPath, String outPath, ReadableMap crop, Promise promise) {
        new Thread(() -> {
            try {
                BitmapFactory.Options o = new BitmapFactory.Options();
                o.inPreferredConfig = Bitmap.Config.ARGB_8888;
                Bitmap src = BitmapFactory.decodeFile(srcPath, o);
                if (src == null) throw new IOException("cannot decode " + srcPath);
                int l = Math.max(0, crop.getInt("left")), t = Math.max(0, crop.getInt("top"));
                int r = Math.min(src.getWidth(), crop.getInt("right")), b = Math.min(src.getHeight(), crop.getInt("bottom"));
                if (r - l < 1 || b - t < 1) throw new IOException("empty crop");
                Bitmap cut = Bitmap.createBitmap(src, l, t, r - l, b - t);
                if (cut != src) src.recycle();
                writeGrayPng(cut, new File(outPath));
                WritableMap m = Arguments.createMap();
                m.putInt("width", cut.getWidth());
                m.putInt("height", cut.getHeight());
                cut.recycle();
                promise.resolve(m);
            } catch (Throwable e) {
                Log.e(TAG, "cutOut failed", e);
                promise.reject("E_CUT", e.toString(), e);
            }
        }).start();
    }

    /**
     * The lowest row of a rendered note page that has something on it, or -1 if it's empty. With a
     * template image, only what differs from it counts (lined paper isn't content); without one, anything
     * not white does. A row counts once a few pixels differ, so specks and anti-aliasing don't.
     */
    @ReactMethod
    public void contentBottom(String pagePath, String templatePath, Promise promise) {
        new Thread(() -> {
            try {
                Bitmap page = BitmapFactory.decodeFile(pagePath);
                if (page == null) throw new IOException("cannot decode " + pagePath);
                Bitmap tpl = templatePath == null ? null : BitmapFactory.decodeFile(templatePath);
                int w = page.getWidth(), h = page.getHeight();
                if (tpl != null && (tpl.getWidth() != w || tpl.getHeight() != h)) {
                    Bitmap scaled = Bitmap.createScaledBitmap(tpl, w, h, true);
                    if (scaled != tpl) tpl.recycle();
                    tpl = scaled;
                }
                int[] row = new int[w], ref = new int[w];
                int bottom = -1;
                for (int y = h - 1; y >= 0 && bottom < 0; y--) {
                    page.getPixels(row, 0, w, 0, y, w, 1);
                    if (tpl != null) tpl.getPixels(ref, 0, w, 0, y, w, 1);
                    int hits = 0;
                    for (int x = 0; x < w; x++) {
                        int v = luma(row[x]);
                        int base = tpl != null ? luma(ref[x]) : 255;
                        if (Math.abs(v - base) > 64 && ++hits >= 3) {
                            bottom = y;
                            break;
                        }
                    }
                }
                page.recycle();
                if (tpl != null) tpl.recycle();
                promise.resolve(bottom);
            } catch (Throwable e) {
                Log.e(TAG, "contentBottom failed", e);
                promise.reject("E_CONTENT", e.toString(), e);
            }
        }).start();
    }

    /** Transparent pixels count as white (the page shows through them). */
    private static int luma(int c) {
        int a = (c >>> 24) & 0xff;
        int r = (c >> 16) & 0xff, g = (c >> 8) & 0xff, b = c & 0xff;
        int l = (r * 299 + g * 587 + b * 114) / 1000;
        return (l * a + 255 * (255 - a)) / 255;
    }

    /**
     * One look at a rendered page for the underlines and the backlink (R79). For each band
     * {left,right,y,maxDy} (px): the lowest row of the text line at y, found by walking down from y
     * through rows that have dark pixels between left and right (gaps of up to 2 rows allowed), or -1
     * when there is no text within maxDy. For each zone {left,top,right,bottom}: how many dark pixels
     * it has, so JS can tell a blank margin from text.
     */
    @ReactMethod
    public void inspectRender(String path, ReadableArray bands, ReadableArray zones, Promise promise) {
        new Thread(() -> {
            try {
                Bitmap bm = BitmapFactory.decodeFile(path);
                if (bm == null) throw new IOException("cannot decode " + path);
                int w = bm.getWidth(), h = bm.getHeight();
                WritableArray bottoms = Arguments.createArray();
                for (int i = 0; i < bands.size(); i++) {
                    ReadableMap b = bands.getMap(i);
                    int l = Math.max(0, b.getInt("left")), r = Math.min(w - 1, b.getInt("right"));
                    int y = Math.min(h - 1, Math.max(0, b.getInt("y"))), maxDy = b.getInt("maxDy");
                    bottoms.pushInt(l < r ? textLineBottom(bm, l, r, y, maxDy) : -1);
                }
                WritableArray ink = Arguments.createArray();
                for (int i = 0; i < zones.size(); i++) {
                    ReadableMap z = zones.getMap(i);
                    int l = Math.max(0, z.getInt("left")), t = Math.max(0, z.getInt("top"));
                    int r = Math.min(w, z.getInt("right")), bt = Math.min(h, z.getInt("bottom"));
                    int count = 0;
                    if (l < r && t < bt) {
                        int[] row = new int[r - l];
                        for (int yy = t; yy < bt; yy++) {
                            bm.getPixels(row, 0, r - l, l, yy, r - l, 1);
                            for (int c : row) if (luma(c) < DARK) count++;
                        }
                    }
                    ink.pushInt(count);
                }
                bm.recycle();
                WritableMap m = Arguments.createMap();
                m.putArray("lineBottoms", bottoms);
                m.putArray("zoneInk", ink);
                promise.resolve(m);
            } catch (Throwable e) {
                Log.e(TAG, "inspectRender failed", e);
                promise.reject("E_INSPECT", e.toString(), e);
            }
        }).start();
    }

    private static final int DARK = 128;
    /** Rows of a text line may be separated by a blank row or two (an "i" dot, a descender tail). */
    private static final int LINE_GAP = 3;
    /** Rows above the band centre to look at when the centre itself is blank. */
    private static final int LOOK_UP = 8;

    /**
     * Below a line's dark core, its descenders end in grey anti-aliased tips; counting those keeps the
     * underline off them on small text (a Nomad, R83).
     */
    private static final int TAIL = 200;

    private static boolean rowHasText(Bitmap bm, int[] row, int l, int r, int y) {
        return rowHasText(bm, row, l, r, y, DARK);
    }

    private static boolean rowHasText(Bitmap bm, int[] row, int l, int r, int y, int threshold) {
        bm.getPixels(row, 0, r - l + 1, l, y, r - l + 1, 1);
        int dark = 0;
        for (int c : row) if (luma(c) < threshold && ++dark >= 2) return true;
        return false;
    }

    private static int textLineBottom(Bitmap bm, int l, int r, int y, int maxDy) {
        int h = bm.getHeight();
        int[] row = new int[r - l + 1];
        // Find the line: at the centre, else the nearest text row just above or below it.
        int start = -1;
        for (int d = 0; d <= LOOK_UP && start < 0; d++) {
            if (y + d < h && rowHasText(bm, row, l, r, y + d)) start = y + d;
            else if (d > 0 && y - d >= 0 && rowHasText(bm, row, l, r, y - d)) start = y - d;
        }
        if (start < 0) return -1;
        int bottom = start, blank = 0;
        for (int yy = start + 1; yy < h && yy <= y + maxDy; yy++) {
            if (rowHasText(bm, row, l, r, yy, TAIL)) { bottom = yy; blank = 0; }
            else if (++blank >= LINE_GAP) break;
        }
        return bottom;
    }

    /** `src` fitted (aspect kept) and centred on a white `width` x `height` image `out`. */
    @ReactMethod
    public void letterbox(String srcPath, String outPath, int width, int height, Promise promise) {
        new Thread(() -> {
            try {
                Bitmap src = BitmapFactory.decodeFile(srcPath);
                if (src == null) throw new IOException("cannot decode " + srcPath);
                float scale = Math.min(width / (float) src.getWidth(), height / (float) src.getHeight());
                float w = src.getWidth() * scale, h = src.getHeight() * scale;
                float l = (width - w) / 2f, t = (height - h) / 2f;
                Bitmap page = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888);
                Canvas cv = new Canvas(page);
                cv.drawColor(Color.WHITE);
                cv.drawBitmap(src, null, new RectF(l, t, l + w, t + h), new Paint(Paint.FILTER_BITMAP_FLAG | Paint.ANTI_ALIAS_FLAG));
                src.recycle();
                writeGrayPng(page, new File(outPath));
                page.recycle();
                promise.resolve(true);
            } catch (Throwable e) {
                Log.e(TAG, "letterbox failed", e);
                promise.reject("E_LETTERBOX", e.toString(), e);
            }
        }).start();
    }

    /**
     * The text lines of a page render, top to bottom (searchable snaps): runs of rows with at least
     * `minDark` dark pixels across the whole width (a frame's thin sides don't count), joined over gaps
     * of up to 2 blank rows. Each is {top, bottom}.
     */
    @ReactMethod
    public void textBands(String path, int minDark, Promise promise) {
        new Thread(() -> {
            try {
                Bitmap bm = BitmapFactory.decodeFile(path);
                if (bm == null) throw new IOException("cannot decode " + path);
                int w = bm.getWidth(), h = bm.getHeight();
                int[] row = new int[w];
                WritableArray out = Arguments.createArray();
                int top = -1, last = -1;
                for (int y = 0; y < h; y++) {
                    bm.getPixels(row, 0, w, 0, y, w, 1);
                    int dark = 0;
                    for (int c : row) if (luma(c) < DARK) dark++;
                    if (dark >= minDark) {
                        if (top < 0) top = y;
                        last = y;
                    } else if (top >= 0 && y - last > 2) {
                        WritableMap b = Arguments.createMap();
                        b.putInt("top", top);
                        b.putInt("bottom", last);
                        out.pushMap(b);
                        top = -1;
                    }
                }
                if (top >= 0) {
                    WritableMap b = Arguments.createMap();
                    b.putInt("top", top);
                    b.putInt("bottom", last);
                    out.pushMap(b);
                }
                bm.recycle();
                promise.resolve(out);
            } catch (Throwable e) {
                Log.e(TAG, "textBands failed", e);
                promise.reject("E_BANDS", e.toString(), e);
            }
        }).start();
    }

    /** The display's rotation (Surface.ROTATION_*: 0 portrait, 1 or 3 sideways, 2 upside down). */
    @ReactMethod
    public void displayRotation(Promise promise) {
        try {
            WindowManager w = (WindowManager) getReactApplicationContext().getSystemService(Context.WINDOW_SERVICE);
            promise.resolve(w.getDefaultDisplay().getRotation());
        } catch (Throwable e) {
            promise.reject("E_ROTATION", e.toString(), e);
        }
    }

    /**
     * How far DOC has scrolled a page it shows zoomed to the width of a sideways screen (R83): the
     * scroll (in screen px) at which the screen capture's rows of dark pixels best match the render's.
     * `m`: scale and left/top (screen px -> render px at scroll 0), maxScroll, and the screen band
     * to compare (x0..x1, y0..y1; away from the toolbars and the floating button).
     */
    @ReactMethod
    public void findScroll(String capturePath, String renderPath, ReadableMap m, Promise promise) {
        new Thread(() -> {
            try {
                Bitmap cap = BitmapFactory.decodeFile(capturePath);
                Bitmap ren = BitmapFactory.decodeFile(renderPath);
                if (cap == null || ren == null) throw new IOException("cannot decode the capture or the render");
                double k = m.getDouble("scale"), left = m.getDouble("left"), top = m.getDouble("top");
                int maxScroll = Math.max(0, m.getInt("maxScroll"));
                int x0 = Math.max(0, m.getInt("x0")), x1 = Math.min(cap.getWidth(), m.getInt("x1"));
                int y0 = Math.max(0, m.getInt("y0")), y1 = Math.min(cap.getHeight(), m.getInt("y1"));
                int rx0 = (int) Math.max(0, Math.round(left + x0 * k)), rx1 = (int) Math.min(ren.getWidth(), Math.round(left + x1 * k));
                if (x0 >= x1 || y0 >= y1 || rx0 >= rx1) throw new IOException("empty band");
                double[] capRows = darkRows(cap, x0, x1, y0, y1);
                double[] renRows = darkRows(ren, rx0, rx1, 0, ren.getHeight());
                cap.recycle();
                ren.recycle();
                int best = 0;
                double bestScore = Double.MAX_VALUE, zeroScore = 0;
                for (int s = 0; s <= maxScroll; s++) {
                    double score = 0;
                    for (int y = y0; y < y1; y++) {
                        int r = (int) Math.round(top + (y + s) * k);
                        double d = r >= 0 && r < renRows.length ? renRows[r] : 0;
                        score += Math.abs(capRows[y - y0] - d);
                    }
                    if (s == 0) zeroScore = score;
                    if (score < bestScore) { bestScore = score; best = s; }
                }
                WritableMap out = Arguments.createMap();
                out.putInt("scroll", best);
                out.putDouble("score", bestScore / (y1 - y0));
                out.putDouble("scoreAtZero", zeroScore / (y1 - y0));
                promise.resolve(out);
            } catch (Throwable e) {
                Log.e(TAG, "findScroll failed", e);
                promise.reject("E_SCROLL", e.toString(), e);
            }
        }).start();
    }

    /** The share of dark pixels in each row y0..y1 of the columns x0..x1. */
    private static double[] darkRows(Bitmap bm, int x0, int x1, int y0, int y1) {
        double[] out = new double[y1 - y0];
        int[] row = new int[x1 - x0];
        for (int y = y0; y < y1; y++) {
            bm.getPixels(row, 0, x1 - x0, x0, y, x1 - x0, 1);
            int dark = 0;
            for (int c : row) if (luma(c) < DARK) dark++;
            out[y - y0] = dark / (double) (x1 - x0);
        }
        return out;
    }

    /** An image file's pixel size, without decoding it. */
    @ReactMethod
    public void imageSize(String path, Promise promise) {
        BitmapFactory.Options o = new BitmapFactory.Options();
        o.inJustDecodeBounds = true;
        BitmapFactory.decodeFile(path, o);
        if (o.outWidth <= 0) {
            promise.reject("E_IMAGE", "cannot read " + path);
            return;
        }
        WritableMap m = Arguments.createMap();
        m.putInt("width", o.outWidth);
        m.putInt("height", o.outHeight);
        promise.resolve(m);
    }

    /** A PDF page's own size in points (to tell a landscape page, R81), from Android's PdfRenderer. */
    @ReactMethod
    public void pdfPageSize(String path, int page, Promise promise) {
        // Android 8's PdfRenderer (pdfium) can crash the whole process on some PDFs (SIGSEGV while
        // loading a page), which no catch stops: an A5X restarted SnapMark on every PDF snap (R92).
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.P) {
            promise.reject("E_PDF", "PdfRenderer is not used on Android " + Build.VERSION.RELEASE + " (it can crash there)");
            return;
        }
        new Thread(() -> {
            try (android.os.ParcelFileDescriptor fd = android.os.ParcelFileDescriptor.open(new File(path), android.os.ParcelFileDescriptor.MODE_READ_ONLY);
                 android.graphics.pdf.PdfRenderer pdf = new android.graphics.pdf.PdfRenderer(fd)) {
                if (page < 0 || page >= pdf.getPageCount()) throw new IOException("no page " + page);
                try (android.graphics.pdf.PdfRenderer.Page p = pdf.openPage(page)) {
                    WritableMap m = Arguments.createMap();
                    m.putInt("width", p.getWidth());
                    m.putInt("height", p.getHeight());
                    promise.resolve(m);
                }
            } catch (Throwable e) {
                Log.e(TAG, "pdfPageSize failed", e);
                promise.reject("E_PDF", e.toString(), e);
            }
        }).start();
    }

    /** Writes a UTF-8 text file (the log the user can share). Overwrites. */
    @ReactMethod
    public void writeText(String path, String text, Promise promise) {
        try {
            File f = new File(path);
            File parent = f.getParentFile();
            if (parent != null && !parent.exists()) parent.mkdirs();
            try (FileOutputStream out = new FileOutputStream(f)) {
                out.write(text.getBytes(StandardCharsets.UTF_8));
            }
            promise.resolve(true);
        } catch (Throwable e) {
            Log.e(TAG, "writeText failed", e);
            promise.reject("E_WRITE", e.toString(), e);
        }
    }

    // The log, also kept in a file, so a crash that ends the process (and the in-memory log with it)
    // still leaves its last lines: the first line after a start moves the old file to "previous".
    private static final Object LOG_LOCK = new Object();
    private static boolean logRotated = false;
    private static int logLines = 0;
    /** A long session starts a new file after this many lines (the old one becomes "previous"). */
    private static final int LOG_MAX_LINES = 3000;

    private File logFile(String name) {
        return new File(getReactApplicationContext().getFilesDir(), name);
    }

    private void rotateLog() {
        File prev = logFile("snapmark-log-previous.txt");
        prev.delete();
        logFile("snapmark-log.txt").renameTo(prev);
        logLines = 0;
    }

    /** Appends one log line to the log file. */
    @ReactMethod
    public void appendLog(String line) {
        synchronized (LOG_LOCK) {
            try {
                if (!logRotated || logLines >= LOG_MAX_LINES) {
                    rotateLog();
                    logRotated = true;
                }
                try (FileOutputStream out = new FileOutputStream(logFile("snapmark-log.txt"), true)) {
                    out.write((line + "\n").getBytes(StandardCharsets.UTF_8));
                }
                logLines++;
            } catch (Throwable e) {
                Log.w(TAG, "appendLog failed", e);
            }
        }
    }

    /** The previous log file's text ("" if none): the end of the session before this one. */
    @ReactMethod
    public void previousLog(Promise promise) {
        synchronized (LOG_LOCK) {
            try {
                File prev = logFile("snapmark-log-previous.txt");
                if (!logRotated) {
                    // Nothing logged yet in this process: the current file is still the last session's.
                    prev = logFile("snapmark-log.txt");
                }
                if (!prev.exists()) {
                    promise.resolve("");
                    return;
                }
                byte[] data = java.nio.file.Files.readAllBytes(prev.toPath());
                promise.resolve(new String(data, StandardCharsets.UTF_8));
            } catch (Throwable e) {
                promise.reject("E_READ", e.toString(), e);
            }
        }
    }

    /** Reads a UTF-8 text file (the capture queue's records). */
    @ReactMethod
    public void readText(String path, Promise promise) {
        try {
            byte[] data = java.nio.file.Files.readAllBytes(new File(path).toPath());
            promise.resolve(new String(data, StandardCharsets.UTF_8));
        } catch (Throwable e) {
            promise.reject("E_READ", e.toString(), e);
        }
    }

    /**
     * A file's size and modification time as "size:mtime" ("" if it doesn't exist): it changes while
     * Notes writes the file, so SnapMark can wait for that to end before editing it (R93).
     */
    @ReactMethod
    public void fileStamp(String path, Promise promise) {
        File file = new File(path);
        promise.resolve(file.exists() ? file.length() + ":" + file.lastModified() : "");
    }

    /** A white image of the given size (the background of a page added for a paste). */
    @ReactMethod
    public void whitePng(String outPath, int width, int height, Promise promise) {
        new Thread(() -> {
            try {
                Bitmap b = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888);
                b.eraseColor(Color.WHITE);
                writeGrayPng(b, new File(outPath));
                b.recycle();
                promise.resolve(true);
            } catch (Throwable e) {
                Log.e(TAG, "whitePng failed", e);
                promise.reject("E_WHITE", e.toString(), e);
            }
        }).start();
    }

    /** Recycles src. */
    private WritableMap fitAndWrite(Bitmap src, File out, ReadableMap insetsDp) throws IOException {
        long k0 = SystemClock.uptimeMillis();
        int w = src.getWidth(), h = src.getHeight();
        int l = dp(insetsDp.getInt("left")), t = dp(insetsDp.getInt("top"));
        int r = dp(insetsDp.getInt("right")), b = dp(insetsDp.getInt("bottom"));
        float scale = Math.min((w - l - r) / (float) w, (h - t - b) / (float) h);
        Bitmap page = src;
        if (scale < 1f || l > 0 || t > 0) {
            page = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
            Canvas cv = new Canvas(page);
            cv.drawColor(Color.WHITE);
            cv.drawBitmap(src, null, new RectF(l, t, l + w * scale, t + h * scale),
                    new Paint(Paint.FILTER_BITMAP_FLAG | Paint.ANTI_ALIAS_FLAG));
            src.recycle();
        }
        long composeMs = SystemClock.uptimeMillis() - k0;
        long e0 = SystemClock.uptimeMillis();
        File parent = out.getParentFile();
        if (parent != null && !parent.exists()) parent.mkdirs();
        writeGrayPng(page, out);
        page.recycle();
        WritableMap m = Arguments.createMap();
        m.putInt("width", w);
        m.putInt("height", h);
        m.putDouble("scale", scale);
        m.putDouble("composeMs", composeMs);
        m.putDouble("encodeMs", SystemClock.uptimeMillis() - e0);
        return m;
    }

    /**
     * As SystemUI does: Android 8 (the A5X and A6X), SurfaceControl.screenshot(w, h) in the display's
     * natural orientation, turned upright; 9-11, screenshot(crop, w, h, rotation); 12+, captureDisplay.
     */
    private Bitmap screenshot() throws Exception {
        Class<?> sc = Class.forName("android.view.SurfaceControl");
        Display display = ((WindowManager) getReactApplicationContext().getSystemService(Context.WINDOW_SERVICE)).getDefaultDisplay();
        DisplayMetrics real = new DisplayMetrics();
        display.getRealMetrics(real);
        int rotation = display.getRotation();
        Bitmap b;
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.P) {
            boolean turned = rotation == Surface.ROTATION_90 || rotation == Surface.ROTATION_270;
            int w = turned ? real.heightPixels : real.widthPixels;
            int h = turned ? real.widthPixels : real.heightPixels;
            b = (Bitmap) sc.getMethod("screenshot", int.class, int.class).invoke(null, w, h);
            if (b != null && rotation != Surface.ROTATION_0) {
                Bitmap upright = Bitmap.createBitmap(real.widthPixels, real.heightPixels, Bitmap.Config.ARGB_8888);
                Canvas c = new Canvas(upright);
                c.translate(upright.getWidth() / 2f, upright.getHeight() / 2f);
                c.rotate(360f - rotation * 90f);
                c.translate(-w / 2f, -h / 2f);
                c.drawBitmap(b, 0, 0, null);
                b.recycle();
                b = upright;
            }
        } else {
            try {
                Method shot = sc.getMethod("screenshot", Rect.class, int.class, int.class, int.class);
                b = (Bitmap) shot.invoke(null, new Rect(0, 0, real.widthPixels, real.heightPixels),
                        real.widthPixels, real.heightPixels, rotation);
            } catch (NoSuchMethodException e) {
                Object token = sc.getMethod("getInternalDisplayToken").invoke(null);
                Class<?> argsClass = Class.forName("android.view.SurfaceControl$DisplayCaptureArgs");
                Class<?> builderClass = Class.forName("android.view.SurfaceControl$DisplayCaptureArgs$Builder");
                Object builder = builderClass.getConstructor(IBinder.class).newInstance(token);
                Object args = builderClass.getMethod("build").invoke(builder);
                Object buffer = sc.getMethod("captureDisplay", argsClass).invoke(null, args);
                b = buffer == null ? null : (Bitmap) buffer.getClass().getMethod("asBitmap").invoke(buffer);
            }
        }
        if (b == null) throw new IllegalStateException("screenshot returned nothing");
        return b;
    }

    /**
     * 8-bit grayscale PNG, no row filters, fastest deflate: ~0.35 s for a 1920x2560 screen, against
     * ~1.4 s for Bitmap.compress of the ARGB bitmap (R61). E-ink is gray anyway; NOTE accepts it.
     */
    private static void writeGrayPng(Bitmap b, File out) throws IOException {
        int w = b.getWidth(), h = b.getHeight();
        int[] row = new int[w];
        byte[] line = new byte[w + 1];
        Deflater def = new Deflater(Deflater.BEST_SPEED);
        ByteArrayOutputStream idat = new ByteArrayOutputStream(w * h / 4);
        try (DeflaterOutputStream dos = new DeflaterOutputStream(idat, def, 64 * 1024)) {
            for (int y = 0; y < h; y++) {
                b.getPixels(row, 0, w, 0, y, w, 1);
                line[0] = 0; // filter type None
                for (int x = 0; x < w; x++) {
                    int c = row[x];
                    line[x + 1] = (byte) ((((c >> 16) & 0xff) * 77 + ((c >> 8) & 0xff) * 150 + (c & 0xff) * 29) >> 8);
                }
                dos.write(line);
            }
        } finally {
            def.end();
        }
        try (DataOutputStream os = new DataOutputStream(new BufferedOutputStream(new FileOutputStream(out), 64 * 1024))) {
            os.write(new byte[]{(byte) 0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'});
            ByteBuffer ihdr = ByteBuffer.allocate(13);
            ihdr.putInt(w).putInt(h).put((byte) 8).put((byte) 0).put((byte) 0).put((byte) 0).put((byte) 0);
            pngChunk(os, "IHDR", ihdr.array());
            pngChunk(os, "IDAT", idat.toByteArray());
            pngChunk(os, "IEND", new byte[0]);
        }
    }

    private static void pngChunk(DataOutputStream os, String type, byte[] data) throws IOException {
        byte[] t = type.getBytes(StandardCharsets.US_ASCII);
        CRC32 crc = new CRC32();
        crc.update(t);
        crc.update(data);
        os.writeInt(data.length);
        os.write(t);
        os.write(data);
        os.writeInt((int) crc.getValue());
    }

    // ---- Pen after a plugin screen ---------------------------------------------------------------

    /**
     * While a plugin screen is shown, NOTE and DOC switch the pen's drawing off for the whole screen,
     * and closePluginView doesn't always switch it back on (SuperDashboard's findings). PluginHost's
     * showPluginView(0) does: it makes NOTE recompute its pen-off areas. That overload isn't in the SDK,
     * so it's called by reflection. Resolves false if this firmware doesn't have it.
     */
    @ReactMethod
    @SuppressWarnings("deprecation")
    public void releasePenLock(Promise promise) {
        main.post(() -> {
            try {
                Object pm = getReactApplicationContext().getCatalystInstance().getNativeModule("NativePluginManager");
                if (pm == null) {
                    promise.resolve(false);
                    return;
                }
                Object app = pm.getClass().getMethod("getPluginApp").invoke(pm);
                if (app != null) {
                    for (Method m : app.getClass().getMethods()) {
                        Class<?>[] ps = m.getParameterTypes();
                        if (m.getName().equals("showPluginView") && ps.length == 1 && (ps[0] == int.class || ps[0] == Integer.class)) {
                            m.invoke(app, 0);
                            promise.resolve(true);
                            return;
                        }
                    }
                }
                promise.resolve(false);
            } catch (Throwable t) {
                Log.w(TAG, "releasePenLock: " + t);
                promise.reject("E_PEN_LOCK", t.toString(), t);
            }
        });
    }

    // ---- Apps in front -------------------------------------------------------------------------

    /** The app in front: {pkg, activity, label, taskId}. taskId is -1 if only dumpsys could tell. */
    @ReactMethod
    public void foreground(Promise promise) {
        new Thread(() -> {
            WritableMap m = Arguments.createMap();
            ActivityManager.RunningTaskInfo top = topTask();
            if (top != null && top.topActivity != null) {
                m.putString("pkg", top.topActivity.getPackageName());
                m.putString("activity", top.topActivity.getClassName());
                m.putInt("taskId", top.id);
            } else {
                String[] resumed = dumpsysResumed();
                m.putString("pkg", resumed == null ? "" : resumed[0]);
                m.putString("activity", resumed == null ? "" : resumed[1]);
                m.putInt("taskId", -1);
            }
            m.putString("label", appLabel(m.getString("pkg")));
            promise.resolve(m);
        }).start();
    }

    /** Bring NOTE's running task to the front, with whatever note it had open. False if NOTE has none. */
    @ReactMethod
    public void bringNoteToFront(Promise promise) {
        try {
            for (ActivityManager.RunningTaskInfo t : activityManager().getRunningTasks(50)) {
                if (t.baseActivity != null && NOTE_PKG.equals(t.baseActivity.getPackageName())) {
                    activityManager().moveTaskToFront(t.id, 0);
                    promise.resolve(true);
                    return;
                }
            }
            promise.resolve(false);
        } catch (Exception e) {
            promise.reject("E_NOTE_TO_FRONT", e.toString(), e);
        }
    }

    /** Back to the app the user was in (after a snap with "Stay here"). */
    @ReactMethod
    public void moveTaskToFront(int taskId, Promise promise) {
        try {
            activityManager().moveTaskToFront(taskId, 0);
            promise.resolve(true);
        } catch (Exception e) {
            promise.reject("E_TASK_TO_FRONT", e.toString(), e);
        }
    }

    /** Open the first of `paths` that exists in NOTE (when NOTE has no task to bring back). Resolves it, or null. */
    @ReactMethod
    public void openFirstNote(ReadableArray paths, Promise promise) {
        try {
            for (int i = 0; i < paths.size(); i++) {
                String path = paths.getString(i);
                if (path == null || !new File(path).isFile()) continue;
                Intent intent = new Intent(Intent.ACTION_VIEW); // without ACTION_VIEW the file_path extra is ignored
                intent.setComponent(new ComponentName(NOTE_PKG, NOTE_PKG + ".view.NoteInsidePagesActivity"));
                intent.putExtra("file_path", path);
                intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                getReactApplicationContext().startActivity(intent);
                promise.resolve(path);
                return;
            }
            promise.resolve(null);
        } catch (Exception e) {
            promise.reject("E_OPEN_NOTE", e.toString(), e);
        }
    }

    /**
     * Poll until `pkg` is in front. Resolves the ms waited, or -1 on timeout. "In front" means its
     * activity is resumed: after moveTaskToFront the task list says so ~150 ms earlier, while the
     * previous app still gets the SDK's calls (run 0.11.0: createNote refused with 102 by DOC).
     */
    @ReactMethod
    public void waitForForeground(String pkg, int timeoutMs, Promise promise) {
        new Thread(() -> {
            long t0 = SystemClock.uptimeMillis();
            while (SystemClock.uptimeMillis() - t0 < timeoutMs) {
                String[] resumed = dumpsysResumed();
                String front = resumed != null ? resumed[0] : null;
                if (front == null) {
                    ActivityManager.RunningTaskInfo top = topTask();
                    front = top != null && top.topActivity != null ? top.topActivity.getPackageName() : null;
                }
                if (pkg.equals(front)) {
                    promise.resolve((double) (SystemClock.uptimeMillis() - t0));
                    return;
                }
                SystemClock.sleep(50);
            }
            promise.resolve(-1.0);
        }).start();
    }

    /** Resolve after ms. JS timers stall while another app is in front (R34); native ones don't. */
    @ReactMethod
    public void sleep(int ms, Promise promise) {
        main.postDelayed(() -> promise.resolve(true), ms);
    }

    /** The app's name as the launcher shows it ("" if unknown). */
    private String appLabel(String pkg) {
        if (pkg == null || pkg.isEmpty()) return "";
        try {
            PackageManager pm = getReactApplicationContext().getPackageManager();
            return pm.getApplicationLabel(pm.getApplicationInfo(pkg, 0)).toString();
        } catch (Exception e) {
            return "";
        }
    }

    private ActivityManager activityManager() {
        return (ActivityManager) getReactApplicationContext().getSystemService(Context.ACTIVITY_SERVICE);
    }

    /** getRunningTasks sees every app from PluginHost (system uid, R63). */
    private ActivityManager.RunningTaskInfo topTask() {
        try {
            List<ActivityManager.RunningTaskInfo> tasks = activityManager().getRunningTasks(1);
            return tasks.isEmpty() ? null : tasks.get(0);
        } catch (Exception e) {
            Log.w(TAG, "getRunningTasks: " + e);
            return null;
        }
    }

    /** Fallback: SuperDashboard's way, ~50 ms. {package, activity} or null. */
    private static String[] dumpsysResumed() {
        Process p = null;
        try {
            p = new ProcessBuilder("dumpsys", "activity", "activities").start();
            try (BufferedReader r = new BufferedReader(new InputStreamReader(p.getInputStream()))) {
                String line;
                while ((line = r.readLine()) != null) {
                    Matcher mt = RESUMED.matcher(line);
                    if (mt.find()) return new String[]{mt.group(1), mt.group(2)};
                }
            }
            return null;
        } catch (Exception e) {
            return null;
        } finally {
            if (p != null) p.destroy();
        }
    }

    // ---- Helpers ---------------------------------------------------------------------------------

    private int screenW() {
        return getReactApplicationContext().getResources().getDisplayMetrics().widthPixels;
    }

    private int screenH() {
        return getReactApplicationContext().getResources().getDisplayMetrics().heightPixels;
    }

    private static int clamp(int v, int lo, int hi) {
        return Math.max(lo, Math.min(hi, v));
    }

    private int dp(int v) {
        return Math.round(v * getReactApplicationContext().getResources().getDisplayMetrics().density);
    }

    /** Viewfinder corners around a dot: "capture the screen". Drawn in code (resources load unreliably in PluginHost). */
    private static Bitmap viewfinderIcon(int size) {
        Bitmap bmp = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888);
        Canvas cv = new Canvas(bmp);
        Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);
        p.setColor(Color.BLACK);
        p.setStyle(Paint.Style.STROKE);
        p.setStrokeWidth(size / 12f);
        p.setStrokeCap(Paint.Cap.ROUND);
        p.setStrokeJoin(Paint.Join.ROUND);
        float a = size * 0.1f, b = size * 0.9f, arm = size * 0.28f;
        float[][] corners = {{a, a, 1, 1}, {b, a, -1, 1}, {a, b, 1, -1}, {b, b, -1, -1}};
        for (float[] c : corners) {
            Path path = new Path();
            path.moveTo(c[0], c[1] + c[3] * arm);
            path.lineTo(c[0], c[1]);
            path.lineTo(c[0] + c[2] * arm, c[1]);
            cv.drawPath(path, p);
        }
        p.setStyle(Paint.Style.FILL);
        cv.drawCircle(size / 2f, size / 2f, size * 0.12f, p);
        return bmp;
    }
}
