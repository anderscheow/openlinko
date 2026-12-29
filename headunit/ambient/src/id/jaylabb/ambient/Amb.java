package id.jaylabb.ambient;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Ambient light facts taken from the stock Settings app (CarAmblightClient, ColorConstants, RectColorView).
 * The car takes a colour INDEX 1..64, not RGB, and has no fade of its own: the stock drag looks smooth only
 * because it sends neighbouring indexes (in slider order) about every 200 ms. We do the same from software.
 */
final class Amb {
    static final String HAL = "android.hardware.automotive.vehicle@2.0::IVehicle/default";

    // writes (head unit -> car), write-only in the VHAL
    static final int SET_ON = 557848269;      // DVD_SETTHEATERDIMMINGSTATUS_4F8      1=on 2=off
    static final int SET_BRI = 557848267;     // DVD_SETTHEATERDIMMINGBRIGHTNESS_4F8  1..5
    static final int SET_COLOR = 557848250;   // IHU_SETTHEATERDIMMINGCOLOR_64_4F9    1..64
    static final int SET_MUSIC = 557848272;   // DVD_SETASSOCIATEDWITHMUSICMODE_4F8   1=on 2=off
    static final int SET_DRIVE = 557848273;   // DVD_SETASSOCIATEDWITHDRIVERMODE_4F8  1=on 2=off
    static final int MERGE = 557914148;       // MERGE_PROPS_INTO_SINGLE_FRAME: next writes leave in one CAN frame

    // reads (car -> head unit)
    static final int ST_ON = 557847363;       // 1=on
    static final int ST_BRI = 557847374;      // 0..4 (= set value - 1)
    static final int ST_COLOR = 557847321;    // 1..64
    static final int ST_MUSIC = 557847364;
    static final int ST_DRIVE = 557847373;
    static final int KEY = 0x21401392;        // BCM_4_KEYSTS_392: 0 off, 1 ACC, 2 on, 3 crank
    static final int SPEED = 0x214011cf;      // DISPLAYVEHICLESPEED_430
    static final int SOC = 0x214012cc;        // BMSH_SOCDISP_43B, percent * 100
    static final int[] DOORS = {0x2140139a, 0x2140139b, 0x2140139e, 0x2140139d}; // driver, passenger, rear L, rear R

    // CAN 0x283 per-zone matrix (IHU_25_AMBLIG01..14 0x21401576.., COLORADJ 0x21401586, BRIADJ 0x21401585) is
    // declared in this VHAL, but tested in the car on 20 Dec 2026: no lamp reacts. No per-zone control.

    /** Hue in degrees (0..360) of a palette index, from its preview RGB. */
    static float hue(int idx) {
        int c = rgb(idx);
        float r = ((c >> 16) & 255) / 255f, g = ((c >> 8) & 255) / 255f, b = (c & 255) / 255f;
        float max = Math.max(r, Math.max(g, b)), min = Math.min(r, Math.min(g, b)), d = max - min;
        if (d == 0) return 0;
        float h = max == r ? ((g - b) / d) % 6 : max == g ? (b - r) / d + 2 : (r - g) / d + 4;
        h *= 60;
        return h < 0 ? h + 360 : h;
    }

    /** The ring colour whose hue is nearest to h degrees. */
    static int nearestHue(float h) {
        h = ((h % 360) + 360) % 360;
        int best = RING[0];
        float bd = 999;
        for (int idx : RING) {
            float d = Math.abs(hue(idx) - h);
            d = Math.min(d, 360 - d);
            if (d < bd) { bd = d; best = idx; }
        }
        return best;
    }

    /** Preview RGB of index i is RGB[i-1] (ColorConstants.colors). Only a preview: the module decides the real tint. */
    static final int[] RGB = {
            0x00D860, 0x3131F1, 0xFF0B0B, 0x7A37B9, 0x8326F6, 0x7042CE, 0x35ACFF, 0x1DA2FF, 0x27CAFF, 0x51D4FF,
            0x65D9FF, 0x61D8FF, 0x7AEAFB, 0x1AE0DE, 0x28DADC, 0x2DDCDD, 0x2FDCDF, 0x32DAE6, 0x58F1F2, 0x4EFAC8,
            0x4FFBCB, 0x50FDC8, 0x50FAC7, 0x52FBC6, 0x0AFF5A, 0x0DE655, 0x0ED200, 0x2CD22F, 0x28D02C, 0x8EE052,
            0xAAD232, 0xADD728, 0xD4D200, 0xC4C200, 0xC8C500, 0xD2D200, 0xCCCA00, 0xC8C600, 0xD5BB00, 0xD8B400,
            0xC7A600, 0xD2960A, 0xD79114, 0xEF843E, 0xEF803E, 0xFF7575, 0xFF7B6D, 0xFF5A50, 0xFF4949, 0xF86274,
            0xF068A2, 0xE763BA, 0xDC5ABE, 0xD75AC8, 0xD25AC8, 0xC864C8, 0xBE64C8, 0xB45FC3, 0xAA5ABE, 0xBD40B3,
            0xAD21AF, 0xBA0BC5, 0xEDEDED, 0xFFFFFF};

    /** Slider order (ColorConstants.numbers) without the two whites: a hue ring red-orange-yellow-green-cyan-blue-purple-pink. */
    static final int[] RING = {3, 49, 48, 47, 46, 45, 44, 43, 42, 41, 40, 39, 38, 37, 36, 35, 34, 33, 32, 31, 30, 29, 28,
            27, 1, 26, 25, 24, 23, 22, 21, 20, 19, 18, 17, 16, 15, 14, 13, 12, 11, 10, 9, 8, 7, 2, 6, 5, 4, 62, 61, 60,
            59, 58, 57, 56, 55, 54, 53, 52, 51, 50};
    static final int WHITE_SOFT = 63, WHITE = 64;

    static int rgb(int idx) { return idx >= 1 && idx <= 64 ? RGB[idx - 1] : 0x808080; }

    static int pos(int idx) {
        for (int i = 0; i < RING.length; i++) if (RING[i] == idx) return i;
        return -1;
    }

    static int ringAt(int p) { return RING[((p % RING.length) + RING.length) % RING.length]; }

    /** Indexes to send to walk from a to b the short way round the ring (b included, a not). Whites jump. */
    static List<Integer> path(int a, int b) {
        List<Integer> out = new ArrayList<>();
        int pa = pos(a), pb = pos(b);
        if (a == b) return out;
        if (pa < 0 || pb < 0) { out.add(b); return out; }
        int n = RING.length, fwd = ((pb - pa) % n + n) % n, dir = fwd <= n / 2 ? 1 : -1, steps = dir > 0 ? fwd : n - fwd;
        for (int i = 1; i <= steps; i++) out.add(ringAt(pa + dir * i));
        return out;
    }

    /** CIE Lab of a palette index's preview colour. */
    private static double[] lab(int idx) {
        int c = rgb(idx);
        double[] l = new double[3];
        for (int i = 0; i < 3; i++) {
            double v = ((c >> (16 - 8 * i)) & 255) / 255.0;
            l[i] = v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
        }
        double x = f((0.4124 * l[0] + 0.3576 * l[1] + 0.1805 * l[2]) / 0.9505),
                y = f(0.2126 * l[0] + 0.7152 * l[1] + 0.0722 * l[2]),
                z = f((0.0193 * l[0] + 0.1192 * l[1] + 0.9505 * l[2]) / 1.089);
        return new double[]{116 * y - 16, 500 * (x - y), 200 * (y - z)};
    }

    private static double f(double t) { return t > 0.008856 ? Math.cbrt(t) : 7.787 * t + 16 / 116.0; }

    private static double dist(int a, int b) {
        double[] p = lab(a), q = lab(b);
        return Math.sqrt((p[0] - q[0]) * (p[0] - q[0]) + (p[1] - q[1]) * (p[1] - q[1]) + (p[2] - q[2]) * (p[2] - q[2]));
    }

    private static final double MEAN;
    static {
        double s = 0;
        for (int i = 0; i < RING.length; i++) s += dist(RING[i], ringAt(i + 1));
        MEAN = s / RING.length;
    }

    /**
     * How long the step a -> b deserves, 1 = average. The ring is uneven (some neighbours look the same, blue to sky
     * blue is a leap), so equal delays look like stop and go. Softened, because the RGB is only the stock preview.
     */
    static double weight(int a, int b) { return Math.max(0.5, Math.min(2.2, 0.45 + 0.55 * dist(a, b) / MEAN)); }

    static final int MIN_STEP = 40;   // one lshal write takes about 30 ms in the car

    static int pace(int a, int b, int stepMs) { return (int) Math.max(MIN_STEP, Math.round(stepMs * weight(a, b))); }

    /** Colour writes from a to b, even to the eye, leaving and arriving gently. stepMs = average time per step. */
    static List<Step> fade(int a, int b, int stepMs) {
        List<Integer> p = path(a, b);
        List<Step> out = new ArrayList<>();
        double sum = 0, acc = 0;
        double[] w = new double[p.size()];
        for (int i = 0; i < w.length; i++) { w[i] = weight(i == 0 ? a : p.get(i - 1), p.get(i)); sum += w[i]; }
        for (int i = 0; i < w.length; i++) {
            double t0 = ease(acc / sum);
            acc += w[i];
            out.add(set(SET_COLOR, p.get(i), (int) Math.max(MIN_STEP, Math.round(stepMs * w.length * (ease(acc / sum) - t0)))));
        }
        return out;
    }

    /** Time at which a share x of the way is done: half linear, half cosine ease in and out. */
    private static double ease(double x) { return 0.5 * x + 0.5 * Math.acos(1 - 2 * Math.max(0, Math.min(1, x))) / Math.PI; }

    /** One VHAL write (several values = a MERGE list), then sleep 'after' ms on the head unit. */
    static final class Step {
        final int prop; final int[] vals; final int after;
        Step(int prop, int after, int... vals) { this.prop = prop; this.after = after; this.vals = vals; }
    }

    static Step set(int prop, int v, int after) { return new Step(prop, after, v); }

    static Step merge(int... props) { return new Step(MERGE, 0, props); }

    /** One write as a shell line; $H is set when the shell opens. */
    static String line(Step s) {
        StringBuilder sb = new StringBuilder("lshal debug $H --set ").append(s.prop);
        for (int v : s.vals) sb.append(" i ").append(v);
        return sb.append(" >/dev/null 2>&1;").toString();
    }

    /** A whole sequence as ONE shell script, so the timing runs on the head unit, not over ADB. */
    static String script(List<Step> steps) {
        StringBuilder sb = new StringBuilder("H=" + HAL + "; ");
        for (Step s : steps) {
            sb.append(line(s)).append(' ');
            if (s.after > 0) sb.append("sleep ").append(secs(s.after)).append("; ");
        }
        return sb.toString();
    }

    static String secs(int ms) { return String.format(java.util.Locale.US, "%.3f", ms / 1000.0); }

    static String getScript(int... props) {
        StringBuilder sb = new StringBuilder("H=" + HAL + "; for p in");
        for (int p : props) sb.append(' ').append(p);
        return sb.append("; do lshal debug $H --get $p 2>&1; done").toString();
    }

    private static final Pattern VAL = Pattern.compile("\\.prop = (\\d+).*?int32Values = \\[1\\]\\{(-?\\d+)\\}");

    static Map<Integer, Integer> parse(String out) {
        Map<Integer, Integer> m = new HashMap<>();
        Matcher x = VAL.matcher(out);
        while (x.find()) m.put(Integer.parseInt(x.group(1)), Integer.parseInt(x.group(2)));
        return m;
    }

    /** Feedback values of one prop in the order they appear (for the rate test). */
    static List<Integer> parseSeq(String out, int prop) {
        List<Integer> l = new ArrayList<>();
        Matcher x = VAL.matcher(out);
        while (x.find()) if (Integer.parseInt(x.group(1)) == prop) l.add(Integer.parseInt(x.group(2)));
        return l;
    }

    private Amb() { }
}
