package id.jaylabb.ambient;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Random;

/**
 * Effects. Each call to next() returns a chunk of writes plus how long to wait before asking again. The service plays
 * it against a running clock, so chunks join without a seam, and can cut it short at any step.
 */
final class Effects {
    /** What an effect can see: the colour we last sent, the user's base colour and brightness, tempo 0..1, sensors. */
    static final class Ctx {
        int cur = 19, base = 19, bri = 5;
        float tempo = 0.5f;
        volatile int stepMs = 90;           // average time per colour step in a normal fade
        volatile Map<Integer, Integer> sensors;
        final Random rnd = new Random();

        int sensor(int prop, int def) {
            Integer v = sensors == null ? null : sensors.get(prop);
            return v == null ? def : v;
        }
    }

    static final class Chunk {
        final List<Amb.Step> steps = new ArrayList<>();
        int waitMs;

        Chunk color(Ctx c, int idx, int after) {
            steps.add(Amb.set(Amb.SET_COLOR, idx, after));
            c.cur = idx;
            return this;
        }

        /** The whole way to a colour as one eased fade. */
        Chunk fade(Ctx c, int target, int stepMs) {
            steps.addAll(Amb.fade(c.cur, target, stepMs));
            c.cur = target;
            return this;
        }

        Chunk bri(int level, int after) {
            steps.add(Amb.set(Amb.SET_BRI, Math.max(1, Math.min(5, level)), after));
            return this;
        }
    }

    abstract static class Effect {
        final String id, name, desc;
        final int[] sensors;

        Effect(String id, String name, String desc, int... sensors) {
            this.id = id; this.name = name; this.desc = desc; this.sensors = sensors;
        }

        void start(Ctx c) { }

        abstract Chunk next(Ctx c);
    }

    static float lerp(float a, float b, float t) { return a + (b - a) * t; }

    /** Walk toward target one ring step at a time, at most 'max' steps in this chunk. */
    static void walk(Chunk k, Ctx c, int target, int stepMs, int max) {
        List<Integer> p = Amb.path(c.cur, target);
        for (int i = 0; i < p.size() && i < max; i++) k.color(c, p.get(i), stepMs == 0 ? 0 : Amb.pace(c.cur, p.get(i), stepMs));
    }

    static int stepsFor(int stepMs) { return Math.max(1, 1100 / Math.max(1, stepMs)); }

    static final List<Effect> ALL = new ArrayList<>();

    static Effect byId(String id) {
        for (Effect e : ALL) if (e.id.equals(id)) return e;
        return null;
    }

    static {
        // Aurora: wanders slowly a few hues either side of the base colour. Subtle, never the same twice.
        ALL.add(new Effect("aurora", "Aurora", "Pelan berkelana di sekitar warna dasar") {
            int target;
            @Override void start(Ctx c) { target = c.base; }
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                int bp = Amb.pos(c.base);
                if (bp < 0) bp = Amb.pos(19);
                if (Amb.path(c.cur, Amb.ringAt(bp)).size() > 8) {      // far off (new base, car override): come home first
                    target = Amb.ringAt(bp);
                    return k.fade(c, target, c.stepMs);
                }
                if (c.cur == target || Amb.path(target, Amb.ringAt(bp)).size() > 6)
                    target = Amb.ringAt(bp + c.rnd.nextInt(13) - 6);
                walk(k, c, target, 0, 1);
                k.waitMs = (int) lerp(3200, 500, c.tempo);
                return k;
            }
        });

        // Breathe: brightness 5 -> 1 -> 5 on the base colour (the car only has 5 levels).
        ALL.add(new Effect("breathe", "Napas", "Terang-redup pelan, warna tetap") {
            // time at levels 5..1 of a cosine wave, as a share of one breath out: long at the ends, quick in the middle
            final float[] dwell = {0.46f, 0.19f, 0.16f, 0.19f, 0.46f};
            int lvl = 5, dir = -1;
            @Override void start(Ctx c) { lvl = 5; dir = -1; }
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                if (c.cur != c.base) k.fade(c, c.base, 60);
                float half = lerp(4800, 1200, c.tempo);
                for (int i = 0; i < 2; i++) {
                    lvl += dir;
                    if (lvl <= 1) { lvl = 1; dir = 1; }
                    if (lvl >= 5) { lvl = 5; dir = -1; }
                    k.bri(lvl, Math.round(half * dwell[5 - lvl]));
                }
                return k;
            }
        });

        // Rainbow: the full ring, round and round.
        ALL.add(new Effect("rainbow", "Pelangi", "Muter semua warna terus") {
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                int step = (int) lerp(450, 50, c.tempo), p = Amb.pos(c.cur);
                if (p < 0) p = 0;
                for (int i = 1; i <= stepsFor(step); i++)
                    k.color(c, Amb.ringAt(p + i), Amb.pace(Amb.ringAt(p + i - 1), Amb.ringAt(p + i), step));
                return k;
            }
        });

        // Ping-pong: base to its opposite hue and back, resting at each end.
        ALL.add(new Effect("pingpong", "Dua Arah", "Bolak-balik warna dasar dan lawannya") {
            boolean out = true;
            @Override void start(Ctx c) { out = true; }
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                int bp = Amb.pos(c.base) < 0 ? Amb.pos(19) : Amb.pos(c.base);
                int target = out ? Amb.ringAt(bp + Amb.RING.length / 2) : Amb.ringAt(bp);
                if (c.cur == target) { out = !out; k.waitMs = (int) lerp(2500, 600, c.tempo); }
                else k.fade(c, target, (int) lerp(400, 60, c.tempo));
                return k;
            }
        });

        // Candle: warm oranges with a restless flicker of hue and brightness.
        ALL.add(new Effect("candle", "Lilin", "Oranye hangat yang berkedip kayak api") {
            final int[] warm = {46, 45, 44, 43, 42, 41};
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                float t = c.tempo;
                for (int i = 0; i < 5; i++) {
                    int after = (int) lerp(260, 70, t) + c.rnd.nextInt(120);
                    if (c.rnd.nextInt(3) == 0) k.bri(3 + c.rnd.nextInt(3), after);
                    else k.color(c, warm[c.rnd.nextInt(warm.length)], after);
                }
                return k;
            }
        });

        // Speed: teal when parked, through blue and purple to red at 120 km/h.
        ALL.add(new Effect("speed", "Kecepatan", "Teal pas diam, merah makin kencang", Amb.SPEED) {
            int used = -10;                 // moves only on a change of 2 km/h, or the lamp would twitch between neighbours
            @Override void start(Ctx c) { used = -10; }
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                int kmh = Math.max(0, c.sensor(Amb.SPEED, 0));
                if (Math.abs(kmh - used) >= 2 || kmh == 0) used = kmh;
                int from = Amb.pos(19), span = Amb.RING.length - from; // 19 ... 50, then wraps to 3 (red)
                int target = Amb.ringAt(from + Math.round(span * Math.min(1f, used / 120f)));
                walk(k, c, target, 120, 8);
                k.waitMs = k.steps.isEmpty() ? 500 : 0;
                return k;
            }
        });

        // Battery: red when low, orange and yellow, green when full.
        ALL.add(new Effect("battery", "Baterai", "Merah pas SOC rendah, hijau pas penuh", Amb.SOC) {
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                float soc = Math.max(0, Math.min(10000, c.sensor(Amb.SOC, 5000))) / 10000f;
                int target = Amb.ringAt(Math.round(Amb.pos(1) * soc)); // ring 0 = red(3) ... pos(1) = green
                walk(k, c, target, 150, 8);
                k.waitMs = k.steps.isEmpty() ? 3000 : 0;
                return k;
            }
        });

        // Welcome: sits on the base colour; a door opening sends a fast rainbow sweep round the cabin, then back.
        ALL.add(new Effect("welcome", "Sambut Pintu", "Pintu dibuka: sapuan pelangi cepat", Amb.DOORS) {
            boolean wasOpen, primed;
            @Override void start(Ctx c) { primed = false; }
            @Override Chunk next(Ctx c) {
                Chunk k = new Chunk();
                boolean open = false;
                for (int d : Amb.DOORS) if (c.sensor(d, 0) != 0) open = true;
                if (primed && open && !wasOpen) {
                    k.bri(5, 0);
                    int p = Amb.pos(c.cur) < 0 ? 0 : Amb.pos(c.cur);
                    for (int i = 1; i <= Amb.RING.length; i++) k.color(c, Amb.ringAt(p + i), 35);
                    k.fade(c, c.base, 40);
                    k.bri(c.bri, 0);
                } else if (c.cur != c.base) {
                    k.fade(c, c.base, 80);
                } else {
                    k.waitMs = 600;
                }
                wasOpen = open;
                primed = true;
                return k;
            }
        });
    }

    /** No effect running: glide to the base colour and stay there. */
    static final Effect HOLD = new Effect("hold", "Diam", "") {
        @Override Chunk next(Ctx c) {
            Chunk k = new Chunk();
            if (c.cur != c.base) k.fade(c, c.base, c.stepMs); else k.waitMs = 1000;
            return k;
        }
    };

    /** Car just started: from dim up to the user's level on the base colour. */
    static Chunk intro(Ctx c) {
        Chunk k = new Chunk().bri(1, 0);
        k.steps.add(Amb.set(Amb.SET_ON, 1, 0));
        k.color(c, c.base, 350);
        for (int l = 2; l <= c.bri; l++) k.bri(l, 260);
        return k;
    }

    /** Music mode stand-in so the service loop can tell it apart; the lamp writes come from Beat, not from here. */
    static final Effect MUSIC = new Effect("music", "Musik", "Ikut ketukan lagu") {
        @Override Chunk next(Ctx c) { Chunk k = new Chunk(); k.waitMs = 20; return k; }
    };

    /**
     * Beat follower. Fed one spectrum frame at a time (about 20 per second): bass energy, total energy and the
     * spectral centroid in Hz. A kick = bass jumps well above its own recent average. On a kick the lamp flashes
     * to brightness 5 and jumps to the next colour; between kicks it sinks back. The colours come from the song:
     * bass-heavy songs sit in pink, red and purple, bright ones in blue and teal, alternating either side each beat.
     */
    static final class Beat {
        float sens = 0.5f;                  // 0..1, higher = more beats
        float avg, cent = 2000;
        long last = -100000, quietSince = -1;
        int beats, flip, bri = -1, cur = -1;
        final long[] times = new long[9];
        String status = "menunggu suara";

        List<Amb.Step> feed(float bass, float total, float centHz, long t, Ctx c) {
            List<Amb.Step> out = new ArrayList<>();
            boolean silent = total < 0.5f;
            int floor = Math.max(1, Math.min(3, c.bri));
            if (silent) {
                if (quietSince < 0) quietSince = t;
                if (t - quietSince > 1500) {                     // music stopped: dim, drift home
                    setBri(out, Math.max(1, floor - 1));
                    if (cur != c.base && (t / 300) % 2 == 0) {
                        java.util.List<Integer> p = Amb.path(cur < 0 ? c.base : cur, c.base);
                        if (!p.isEmpty()) setColor(out, p.get(0), c);
                    }
                    status = "sunyi";
                }
                return out;
            }
            quietSince = -1;
            cent = cent * 0.95f + centHz * 0.05f;
            float k = lerp(1.7f, 1.2f, sens);
            boolean kick = avg > 0 && bass > avg * k && bass > total * 0.08f && t - last > 260;
            avg = avg == 0 ? bass : avg * 0.88f + bass * 0.12f;
            if (kick) {
                System.arraycopy(times, 1, times, 0, times.length - 1);
                times[times.length - 1] = t;
                last = t;
                beats++;
                float bright = Math.max(0, Math.min(1, (cent - 700) / 3300f));
                float h = 335 - bright * 160;                     // 335 pink-red ... 175 teal
                flip++;
                h += (flip % 2 == 0 ? 28 : -28) + (flip % 8 == 0 ? 90 : 0);
                setColor(out, Amb.nearestHue(h), c);
                setBri(out, 5);
            } else if (t - last > 300) {
                setBri(out, floor);
            } else if (t - last > 120) {
                setBri(out, Math.max(floor, 4));
            }
            int bpm = bpm();
            status = "ketukan " + beats + (bpm > 0 ? "  ·  ~" + bpm + " BPM" : "") + "  ·  nada " + Math.round(cent) + " Hz";
            return out;
        }

        int bpm() {
            List<Long> iv = new ArrayList<>();
            for (int i = 1; i < times.length; i++)
                if (times[i - 1] > 0) { long d = times[i] - times[i - 1]; if (d >= 280 && d <= 1500) iv.add(d); }
            if (iv.size() < 4) return 0;
            java.util.Collections.sort(iv);
            return Math.round(60000f / iv.get(iv.size() / 2));
        }

        private void setBri(List<Amb.Step> out, int b) {
            if (b == bri) return;
            bri = b;
            out.add(Amb.set(Amb.SET_BRI, b, 0));
        }

        private void setColor(List<Amb.Step> out, int idx, Ctx c) {
            if (idx == cur) return;
            cur = idx;
            c.cur = idx;
            out.add(Amb.set(Amb.SET_COLOR, idx, 0));
        }
    }

    private Effects() { }
}
