package id.jaylabb.ambient;

import java.util.HashMap;
import java.util.List;
import java.util.Map;

/** Plain-JVM checks of palette maths, scripts, parser and effects (no Android). Run by test.ps1. */
public class AmbTest {
    static int fails;

    static void ok(boolean c, String what) {
        System.out.println((c ? "PASS " : "FAIL ") + what);
        if (!c) fails++;
    }

    public static void main(String[] a) {
        // ring is a permutation of 1..62
        boolean[] seen = new boolean[65];
        for (int v : Amb.RING) seen[v] = true;
        boolean all = Amb.RING.length == 62;
        for (int i = 1; i <= 62; i++) all &= seen[i];
        ok(all, "ring = 1..62 once each");

        // presets from the stock app land where the stock app sends them
        ok(Amb.RING[0] == 3 && Amb.rgb(3) == 0xFF0B0B, "red preset = 3, #FF0B0B");
        ok(Amb.rgb(64) == 0xFFFFFF && Amb.rgb(1) == 0x00D860, "white 64, green 1");

        // shortest path, both directions, wrap
        List<Integer> p = Amb.path(3, 47);
        ok(p.size() == 3 && p.get(2) == 47, "3 -> 47 forward 3 steps " + p);
        p = Amb.path(3, 50);
        ok(p.size() == 1 && p.get(0) == 50, "3 -> 50 wraps backwards 1 step " + p);
        p = Amb.path(19, 19);
        ok(p.isEmpty(), "same colour = no steps");
        p = Amb.path(19, 64);
        ok(p.size() == 1 && p.get(0) == 64, "to white jumps");
        int maxLen = 0;
        for (int x : Amb.RING) for (int y : Amb.RING) maxLen = Math.max(maxLen, Amb.path(x, y).size());
        ok(maxLen == 31, "longest walk is half the ring (" + maxLen + ")");

        // script
        String s = Amb.script(java.util.Arrays.asList(Amb.merge(Amb.SET_ON, Amb.SET_COLOR),
                Amb.set(Amb.SET_COLOR, 5, 80), Amb.set(Amb.SET_BRI, 3, 0)));
        ok(s.contains("--set 557914148 i 557848269 i 557848250 >/dev/null") && s.contains("--set 557848250 i 5 >/dev/null 2>&1; sleep 0.080;")
                && !s.contains("sleep 0.000"), "script: merge list, sleep only when asked");
        System.out.println("   " + s);

        // parser on real lshal output (vhal_debug.txt line format)
        String out = "{.timestamp = 6998498334, .areaId = 0, .prop = 557847321, .status = AVAILABLE, .value = {.int32Values = [1]{61}, .floatValues = [0]{}, .int64Values = [0]{}, .bytes = [0]{}, .stringValue = \"\"}}\n"
                + "Could not get property 557848250. Error: ACCESS_DENIED\n"
                + "{.timestamp = 1, .areaId = 0, .prop = 557847374, .status = AVAILABLE, .value = {.int32Values = [1]{4}, .floatValues = [0]{}, .int64Values = [0]{}, .bytes = [0]{}, .stringValue = \"\"}}\n";
        Map<Integer, Integer> m = Amb.parse(out);
        ok(m.get(Amb.ST_COLOR) == 61 && m.get(Amb.ST_BRI) == 4 && m.size() == 2, "parse lshal --get " + m);

        // effects produce sane chunks: valid values, bounded length
        Effects.Ctx c = new Effects.Ctx();
        c.sensors = new HashMap<>();
        c.sensors.put(Amb.SPEED, 120);
        c.sensors.put(Amb.SOC, 7460);
        for (float tempo : new float[]{0f, 0.5f, 1f}) {
            for (Effects.Effect e : Effects.ALL) {
                c.tempo = tempo; c.cur = 19; c.base = 19;
                e.start(c);
                boolean good = true;
                long dur = 0;
                for (int n = 0; n < 40; n++) {
                    if (e.id.equals("welcome")) c.sensors.put(Amb.DOORS[0], n == 3 ? 1 : 0);
                    Effects.Chunk k = e.next(c);
                    long cd = k.waitMs;
                    for (Amb.Step st : k.steps) {
                        cd += st.after;
                        int v = st.vals[0];
                        if (st.prop == Amb.SET_COLOR && (v < 1 || v > 64)) good = false;
                        if (st.prop == Amb.SET_BRI && (v < 1 || v > 5)) good = false;
                    }
                    if (k.steps.isEmpty() && k.waitMs <= 0) good = false;   // would spin
                    dur = Math.max(dur, cd);
                }
                boolean bounded = dur <= (e.id.equals("pingpong") ? 14000 : 6000);   // the player can cut a chunk at any step
                ok(good && bounded, e.id + " tempo " + tempo + ": values ok, longest chunk " + dur + " ms");
            }
        }
        // speed effect lands on red at 120 km/h, battery on the right side
        c.cur = 19; c.tempo = 0.5f;
        Effects.Effect sp = Effects.byId("speed");
        for (int n = 0; n < 20; n++) sp.next(c);
        ok(c.cur == 3, "speed 120 km/h ends on red (" + c.cur + ")");
        Effects.Effect bt = Effects.byId("battery");
        for (int n = 0; n < 20; n++) bt.next(c);
        ok(Amb.pos(c.cur) == Math.round(Amb.pos(1) * 0.746f), "SOC 74.6% between red and green (" + c.cur + ")");

        // fades: arrive, average pace as asked, slower at the ends, never faster than the car can write
        for (int[] ab : new int[][]{{3, 2}, {19, 45}, {50, 3}, {1, 19}}) {
            List<Amb.Step> fd = Amb.fade(ab[0], ab[1], 90);
            int tot = 0, min = 9999;
            for (Amb.Step st : fd) { tot += st.after; min = Math.min(min, st.after); }
            ok(fd.get(fd.size() - 1).vals[0] == ab[1] && min >= Amb.MIN_STEP && Math.abs(tot - 90 * fd.size()) <= 0.15 * 90 * fd.size() + 10,
                    "fade " + ab[0] + " -> " + ab[1] + ": " + fd.size() + " steps, " + tot + " ms, shortest " + min);
        }
        ok(Amb.fade(5, 5, 90).isEmpty() && Amb.fade(3, 64, 90).size() == 1, "fade to itself = nothing, to white = one step");
        c.cur = 3; c.base = 19;
        Effects.HOLD.next(c);
        ok(c.cur == 19 && Effects.HOLD.next(c).steps.isEmpty(), "hold glides to base, then rests");
        c.bri = 4;
        List<Amb.Step> in = Effects.intro(c).steps;
        ok(in.get(0).vals[0] == 1 && in.get(1).prop == Amb.SET_ON && in.get(in.size() - 1).vals[0] == 4, "car start: dim, on, up to the user's level");
        c.bri = 5;

        // guard: two bad reads to act, gives up to once a minute, forgets after a good read
        Guard gd = new Guard();
        ok(!gd.check(Guard.COLOR, true, false, 0) && gd.check(Guard.COLOR, true, false, 800), "guard acts on the 2nd bad read");
        int acts = 1;
        for (long t = 1600; t < 60_000; t += 800) if (gd.check(Guard.COLOR, true, false, t)) acts++;
        ok(acts == Guard.TRIES, "a repair that never sticks: " + acts + " tries in the first minute");
        gd.check(Guard.COLOR, true, true, 60_000);
        gd.check(Guard.COLOR, true, false, 60_800);
        ok(gd.check(Guard.COLOR, true, false, 61_600), "after a good read the guard is quick again");
        gd.check(Guard.BRI, true, false, 0);
        gd.check(Guard.BRI, false, false, 800);
        ok(!gd.check(Guard.BRI, true, false, 1600), "a read during our own write does not count");

        // hue helpers
        ok(Amb.nearestHue(0) == 3 || Amb.hue(Amb.nearestHue(0)) < 15 || Amb.hue(Amb.nearestHue(0)) > 345, "hue 0 -> a red (" + Amb.nearestHue(0) + ")");
        // beat: 120 BPM kicks at 20 frames/s, then silence
        Effects.Beat bt2 = new Effects.Beat();
        Effects.Ctx mc = new Effects.Ctx();
        mc.base = 19; mc.bri = 5;
        boolean vals = true; int flashes = 0, writes = 0;
        java.util.Random r = new java.util.Random(1);
        for (int f = 0; f < 200; f++) {                 // 10 s
            long tt = f * 50L;
            float bass = (f % 10 == 0) ? 900 + r.nextInt(100) : 120 + r.nextInt(60);
            for (Amb.Step st : bt2.feed(bass, bass * 3 + 500, 2500, tt, mc)) {
                writes++;
                if (st.prop == Amb.SET_BRI && st.vals[0] == 5) flashes++;
                if (st.prop == Amb.SET_COLOR && (st.vals[0] < 1 || st.vals[0] > 62)) vals = false;
                if (st.prop == Amb.SET_BRI && (st.vals[0] < 1 || st.vals[0] > 5)) vals = false;
            }
        }
        ok(bt2.beats >= 18 && bt2.beats <= 20 && Math.abs(bt2.bpm() - 120) <= 2, "120 BPM kicks -> " + bt2.beats + " beats, " + bt2.bpm() + " BPM");
        ok(vals && flashes == bt2.beats, "every beat flashes to 5, values valid (" + writes + " writes in 10 s)");
        int quietWrites = 0;
        for (int f = 200; f < 260; f++) quietWrites += bt2.feed(0, 0, 0, f * 50L, mc).size();
        ok(bt2.bri < 5 && bt2.beats <= 20 && quietWrites < 25, "silence: no beats, dims (" + quietWrites + " writes, bri " + bt2.bri + ")");
        Effects.Beat bt3 = new Effects.Beat();
        for (int f = 0; f < 200; f++) bt3.feed(150 + r.nextInt(40), 1000, 2500, f * 50L, mc);
        ok(bt3.beats <= 2, "steady hum without kicks -> few beats (" + bt3.beats + ")");

        System.out.println(fails == 0 ? "ALL PASS" : fails + " FAILED");
        System.exit(fails == 0 ? 0 : 1);
    }
}
