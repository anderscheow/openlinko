package id.jaylabb.ambient;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.IBinder;
import android.os.SystemClock;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.security.KeyFactory;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.spec.PKCS8EncodedKeySpec;
import java.security.spec.X509EncodedKeySpec;
import java.text.SimpleDateFormat;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Date;
import java.util.LinkedList;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Owns the ADB link to the head unit's own adbd (127.0.0.1:5555). The painter thread plays jobs and effects on a running
 * clock; the keeper thread reads the lamp and the key, brings the light back when the car starts, and puts our colour
 * back when the car changes it.
 */
public class AmbientService extends Service {
    static final String CHANNEL = "amb";
    static volatile AmbientService I;

    // status for the UI
    static volatile String link = "menghubungkan";
    static volatile int stOn = -1, stBri = -1, stColor = -1, stMusic = -1, stDrive = -1;
    static volatile String effectId = null;
    static volatile String musicInfo = "";
    static volatile int key = -1, fixes = 0;
    static final LinkedList<String> LOG = new LinkedList<>();

    interface Job { void run(Car car) throws Exception; }

    private final Object lock = new Object();
    private final ArrayDeque<Job> jobs = new ArrayDeque<>();
    private final Effects.Ctx ctx = new Effects.Ctx();
    private Effects.Effect effect;
    private volatile boolean quit;
    private Thread thread;
    volatile boolean lockOn, autoOn;      // hold our colour against the car; light up at car start
    private volatile boolean want = true;  // lamp should be lit
    private volatile Car car;
    private volatile int gen;              // bumped to cut the chunk being played
    private volatile int sentColor = -1, sentBri = -1;
    private volatile long colorAt, briAt, forceUntil;
    private boolean awake;                 // keeper thread only
    private long due;                      // painter thread only
    private Thread keeper;
    private final Guard guard = new Guard();
    private final java.util.LinkedHashMap<Integer, Integer> musicQ = new java.util.LinkedHashMap<>();
    private final MusicTap tap = new MusicTap();
    private final android.os.Handler main = new android.os.Handler(android.os.Looper.getMainLooper());
    final Effects.Beat beat = new Effects.Beat();

    // ---- lifecycle -------------------------------------------------------------------------------------------

    @Override public void onCreate() {
        super.onCreate();
        I = this;
        SharedPreferences p = prefs(this);
        ctx.base = p.getInt("base", 19);
        ctx.bri = p.getInt("bri", 5);
        ctx.tempo = p.getFloat("tempo", 0.5f);
        ctx.stepMs = p.getInt("trans", 90);
        lockOn = p.getBoolean("lock", true);
        autoOn = p.getBoolean("auto", true);
        beat.sens = p.getFloat("sens", 0.5f);
        NotificationManager nm = getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel(CHANNEL, "Ambient", NotificationManager.IMPORTANCE_MIN));
        startForeground(1, new Notification.Builder(this, CHANNEL)
                .setSmallIcon(android.R.drawable.ic_menu_view)
                .setContentTitle("Ambient").setContentText("Lampu ambient siap").build());
        thread = new Thread(this::loop, "amb-car");
        String saved = p.getString("effect", null);
        if (saved != null) startEffect(saved);
        thread.start();
        keeper = new Thread(this::keep, "amb-keep");
        keeper.start();
    }

    @Override public int onStartCommand(Intent i, int flags, int id) { return START_STICKY; }

    @Override public IBinder onBind(Intent i) { return null; }

    @Override public void onDestroy() {
        quit = true;
        synchronized (lock) { lock.notifyAll(); }
        keeper.interrupt();
        main.removeCallbacks(musicWatch);
        tap.stop();
        Car c = car;
        if (c != null) c.close();
        I = null;
        super.onDestroy();
    }

    static SharedPreferences prefs(Context c) { return c.getSharedPreferences("amb", MODE_PRIVATE); }

    // ---- UI entry points -------------------------------------------------------------------------------------

    int base() { return ctx.base; }
    int bri() { return ctx.bri; }
    float tempo() { return ctx.tempo; }
    int cur() { return ctx.cur; }

    void post(Job j) {
        synchronized (lock) { jobs.add(j); lock.notifyAll(); }
    }

    /** Drop the rest of the chunk being played; the effect plans again from the colour showing now. */
    private void replan() {
        synchronized (lock) { gen++; lock.notifyAll(); }
    }

    private void setBase(int idx) {
        ctx.base = idx;
        prefs(this).edit().putInt("base", idx).apply();
    }

    /** Tap on a swatch: becomes the base colour, and whatever runs glides there. */
    void pickColor(int idx) {
        setBase(idx);
        lightUp();
        replan();
    }

    /** Same pick but one write, like the stock tap: for comparing in the car. */
    void jumpColor(int idx) {
        setBase(idx);
        lightUp();
        post(car -> car.write(Amb.set(Amb.SET_COLOR, idx, 0)));
    }

    void setBri(int lvl) {
        ctx.bri = lvl;
        prefs(this).edit().putInt("bri", lvl).apply();
        post(car -> car.write(Amb.set(Amb.SET_BRI, lvl, 0)));
    }

    void setTempo(float t) { ctx.tempo = t; prefs(this).edit().putFloat("tempo", t).apply(); replan(); }

    void setTrans(int ms) { ctx.stepMs = ms; prefs(this).edit().putInt("trans", ms).apply(); }

    int trans() { return ctx.stepMs; }

    void setLock(boolean on) { lockOn = on; prefs(this).edit().putBoolean("lock", on).apply(); }

    void setAuto(boolean on) { autoOn = on; prefs(this).edit().putBoolean("auto", on).apply(); }

    private void lightUp() {
        want = true;
        if (stOn != 1) post(car -> car.write(Amb.set(Amb.SET_ON, 1, 0)));
    }

    void startEffect(String id) {
        Effects.Effect e = "music".equals(id) ? Effects.MUSIC : Effects.byId(id);
        if (effect == Effects.MUSIC && e != Effects.MUSIC) stopMusic();
        if (e == Effects.MUSIC && effect != Effects.MUSIC) startMusic();
        synchronized (lock) {
            effect = e;
            effectId = e == null ? null : e.id;
            if (e != null) e.start(ctx);
            gen++;
            lock.notifyAll();
        }
        prefs(this).edit().putString("effect", effectId).apply();
        log(this, e == null ? "efek berhenti" : "efek: " + e.name);
        if (e != null) lightUp();
        post(car -> car.write(Amb.set(Amb.SET_BRI, ctx.bri, 0)));   // an effect may have left it elsewhere
    }

    void setSens(float v) { beat.sens = v; prefs(this).edit().putFloat("sens", v).apply(); }

    /** Own music mode: switch the stock one off (it locks the colour), allow ourselves to record, open the tap. */
    private void startMusic() {
        beat.cur = ctx.cur;
        beat.bri = -1;
        post(car -> {
            if (stMusic == 1 || stDrive == 1) unlink(car);
            String g = car.sh("pm grant " + getPackageName() + " android.permission.RECORD_AUDIO 2>&1").trim();
            if (!g.isEmpty()) log(this, "pm grant: " + g);
            main.post(() -> {
                if (effect != Effects.MUSIC) return;
                main.removeCallbacks(musicWatch);
                String err = tap.start(this::onFrame);
                log(this, err == null ? "musik: mendengarkan (" + tap.rateMilliHz / 1000 + " frame/detik)"
                        : "musik: Visualizer gagal: " + err);
                if (err == null) main.postDelayed(musicWatch, 5000);
            });
        });
    }

    private void stopMusic() {
        main.removeCallbacks(musicWatch);
        main.post(tap::stop);
        synchronized (lock) { musicQ.clear(); }
        musicInfo = "";
    }

    private long statBeats, statFrames;
    private float statMax;

    /** Every 5 s: a line in the log so a car test shows whether the tap hears anything. */
    private final Runnable musicWatch = new Runnable() {
        @Override public void run() {
            if (effect != Effects.MUSIC) return;
            int fr = tap.frames;
            log(AmbientService.this, "musik: " + (fr - statFrames) / 5 + " frame/s, puncak " + Math.round(statMax)
                    + ", ketukan +" + (beat.beats - statBeats) + (statMax < 0.5f ? "  (SUNYI: lagu diputar dari mana?)" : ""));
            statFrames = fr;
            statBeats = beat.beats;
            statMax = 0;
            main.postDelayed(this, 5000);
        }
    };

    private void onFrame(float bass, float total, float centHz, long t) {
        statMax = Math.max(statMax, total);
        List<Amb.Step> out = beat.feed(bass, total, centHz, t, ctx);
        musicInfo = beat.status;
        if (out.isEmpty()) return;
        synchronized (lock) {
            for (Amb.Step st : out) { musicQ.remove(st.prop); musicQ.put(st.prop, st.vals[0]); }
            lock.notifyAll();
        }
    }

    void unlinkModes() { post(this::unlink); }

    private void unlink(Car car) throws IOException {
        car.write(Amb.merge(Amb.SET_MUSIC, Amb.SET_DRIVE));
        car.write(Amb.set(Amb.SET_MUSIC, 2, 0));
        car.write(Amb.set(Amb.SET_DRIVE, 2, 0));
        log(this, "link musik & drive mode dimatikan");
    }

    void power(boolean on) {
        want = on;
        post(car -> car.write(Amb.set(Amb.SET_ON, on ? 1 : 2, 0)));
        replan();
    }

    // ---- probes ----------------------------------------------------------------------------------------------

    /** How long one lshal write costs: 20 writes of the colour already showing (nothing visible changes). */
    void probeLatency() {
        post(car -> {
            long t0 = SystemClock.elapsedRealtime();
            car.sh("true");
            long rt = SystemClock.elapsedRealtime() - t0;
            int c = car.read(Amb.ST_COLOR).getOrDefault(Amb.ST_COLOR, ctx.cur);
            t0 = SystemClock.elapsedRealtime();
            for (int i = 0; i < 20; i++) car.write(Amb.set(Amb.SET_COLOR, c, 0));
            long all = SystemClock.elapsedRealtime() - t0;
            log(this, "LATENSI: adb bolak-balik " + rt + " ms, 1x tulis ~" + all / 20 + " ms (20x = " + all + " ms)");
        });
    }

    /** Walk 12 ring steps at 200/100/50/0 ms, reading the colour feedback after every write, then come back. */
    void probeRate() {
        startEffect(null);
        post(car -> {
            colorAt = SystemClock.elapsedRealtime() + 60_000;   // keep the guard out of the test
            int start = car.read(Amb.ST_COLOR).getOrDefault(Amb.ST_COLOR, ctx.cur);
            int[] delays = {200, 100, 50, 0};
            for (int d : delays) {
                int sp = Amb.pos(start) < 0 ? 0 : Amb.pos(start);
                List<Integer> sent = new ArrayList<>();
                StringBuilder sc = new StringBuilder("H=" + Amb.HAL + "; ");
                for (int i = 1; i <= 12; i++) {
                    int v = Amb.ringAt(sp + i);
                    sent.add(v);
                    sc.append("lshal debug $H --set ").append(Amb.SET_COLOR).append(" i ").append(v).append(" >/dev/null 2>&1; ");
                    if (d > 0) sc.append("sleep ").append(Amb.secs(d)).append("; ");
                    sc.append("lshal debug $H --get ").append(Amb.ST_COLOR).append(" 2>&1; ");
                }
                sc.append("sleep 0.6; lshal debug $H --get ").append(Amb.ST_COLOR).append(" 2>&1");
                long t0 = SystemClock.elapsedRealtime();
                String out = car.sh(sc.toString());
                long ms = SystemClock.elapsedRealtime() - t0;
                List<Integer> fb = Amb.parseSeq(out, Amb.ST_COLOR);
                int hit = 0;
                for (int v : sent) if (fb.contains(v)) hit++;
                int last = fb.isEmpty() ? -1 : fb.get(fb.size() - 1);
                log(this, "RATE " + d + " ms: " + ms + " ms total, feedback nangkap " + hit + "/12, akhir=" + last
                        + " (target " + sent.get(11) + ")" + (last == sent.get(11) ? " OK" : " MELESET"));
                log(this, "  kirim " + sent + "  fb " + fb);
                car.write(Amb.set(Amb.SET_COLOR, start, 0));
                colorAt += 60_000;
                Thread.sleep(800);
            }
            car.write(Amb.set(Amb.SET_COLOR, start, 0));
            log(this, "RATE selesai. Lihat juga di mobil: di jeda mana warnanya masih kelihatan mulus?");
        });
    }

    // ---- painter ---------------------------------------------------------------------------------------------

    private void loop() {
        long backoff = 1000;
        while (!quit) {
            Car c = null;
            try {
                link = "menghubungkan";
                c = new Car();
                link = c.root ? "tersambung (root)" : "tersambung (su)";
                log(this, "ADB " + link + (c.piped ? "" : ", tanpa pipa"));
                backoff = 1000;
                car = c;
                paint(c);
            } catch (InterruptedException ie) {
                return;
            } catch (Exception ex) {
                if (quit) return;
                link = "putus: " + ex.getMessage();
                log(this, "ADB " + link);
            } finally {
                car = null;
                if (c != null) c.close();
            }
            try { Thread.sleep(backoff); } catch (InterruptedException ie) { return; }
            backoff = Math.min(8000, backoff * 2);     // stay eager: after boot adbd may come up later than we do
        }
    }

    private void paint(Car c) throws Exception {
        due = SystemClock.elapsedRealtime();
        while (!quit) {
            if (c.dead) throw new IOException("link tutup");
            Job j;
            Effects.Effect e;
            int g;
            synchronized (lock) {
                j = jobs.poll();
                e = effect == null ? Effects.HOLD : effect;
                g = gen;
                // key off: no writes, so the car can go to sleep. Welcome is the exception, its door opens then.
                boolean rest = !c.seen || !want || key == 0 && !"welcome".equals(e.id);
                if (j == null && rest) { lock.wait(300); continue; }
            }
            if (j != null) {
                try { j.run(c); } catch (IOException io) { throw io; }
                catch (InterruptedException ie) { throw ie; } catch (Exception ex) { log(this, "gagal: " + ex); }
                due = SystemClock.elapsedRealtime();
            } else if (e == Effects.MUSIC) {
                List<Amb.Step> s = new ArrayList<>();
                synchronized (lock) {
                    for (Map.Entry<Integer, Integer> m : musicQ.entrySet()) s.add(Amb.set(m.getKey(), m.getValue(), 0));
                    musicQ.clear();
                    if (s.isEmpty() && jobs.isEmpty() && effect == e) lock.wait(40);
                }
                for (Amb.Step st : s) c.write(st);
                due = SystemClock.elapsedRealtime();
            } else {
                play(c, e.next(ctx), g);
            }
        }
    }

    /** Plays a chunk on the running clock 'due'. A job or a new plan cuts it; the colour then stays where it got to. */
    private void play(Car c, Effects.Chunk k, int g) throws Exception {
        for (Amb.Step s : k.steps) {
            if (!waitDue(c, g)) { if (sentColor > 0) ctx.cur = sentColor; return; }
            c.write(s);
            due += s.after;
        }
        due += k.waitMs;
        waitDue(c, g);
    }

    private boolean waitDue(Car c, int g) throws InterruptedException {
        synchronized (lock) {
            while (true) {
                long now = SystemClock.elapsedRealtime(), left = due - now;
                if (gen != g || !jobs.isEmpty() || quit || c.dead) { due = now; return false; }
                if (left < -150) due = now;          // fell behind: go on from here, no burst to catch up
                if (left <= 0) return true;
                lock.wait(left);
            }
        }
    }

    // ---- keeper ----------------------------------------------------------------------------------------------

    private void keep() {
        long slept = SystemClock.elapsedRealtime() - SystemClock.uptimeMillis();
        while (!quit) {
            Car c = car;
            int pause = 500;
            if (c != null) {
                try {
                    Effects.Effect e = effect;
                    Map<Integer, Integer> m = c.read(Amb.KEY, Amb.ST_ON, Amb.ST_BRI, Amb.ST_COLOR, Amb.ST_MUSIC, Amb.ST_DRIVE);
                    if (e != null && e.sensors.length > 0) ctx.sensors = c.read(e.sensors);
                    long s = SystemClock.elapsedRealtime() - SystemClock.uptimeMillis();
                    boolean woke = s - slept > 5000;      // the head unit was suspended, not rebooted
                    if (!m.isEmpty()) slept = s;
                    if (m.containsKey(Amb.ST_COLOR) || m.containsKey(Amb.ST_ON)) {   // else the VHAL is not up yet: wait
                        look(c, m, woke);
                        c.seen = true;
                    }
                    pause = e != null && e.sensors.length > 0 ? 250 : key == 0 ? 2000 : 800;
                } catch (Exception ex) {
                    if (!quit) log(this, "baca gagal: " + ex.getMessage());
                    c.close();                            // the painter notices and reconnects
                }
            }
            try { Thread.sleep(pause); } catch (InterruptedException ie) { return; }
        }
    }

    private void look(Car c, Map<Integer, Integer> m, boolean woke) {
        stOn = m.getOrDefault(Amb.ST_ON, -1);
        stBri = m.getOrDefault(Amb.ST_BRI, -1);
        stColor = m.getOrDefault(Amb.ST_COLOR, -1);
        stMusic = m.getOrDefault(Amb.ST_MUSIC, -1);
        stDrive = m.getOrDefault(Amb.ST_DRIVE, -1);
        key = m.getOrDefault(Amb.KEY, -1);
        boolean colorOk = stColor >= 1 && stColor <= 64, briOk = stBri >= 0 && stBri <= 4;
        long now = SystemClock.elapsedRealtime();
        if (!c.seen && colorOk) ctx.cur = stColor;        // fresh link: fade from what is really showing

        boolean on = key != 0;                            // unknown counts as on
        if (on && (!awake || woke)) { awake = true; carStart(now, colorOk, briOk); return; }
        awake = on;
        if (!on) { guard.reset(); return; }

        if (stOn == 1 && !want && now > forceUntil) want = true;          // switched on from stock Settings or voice
        if (want && guard.check(Guard.ON, stOn >= 0, stOn == 1, now)) {
            if (autoOn && now < forceUntil) { fixed("lampu mati, dinyalakan"); post(car -> car.write(Amb.set(Amb.SET_ON, 1, 0))); }
            else { want = false; log(this, "lampu dimatikan dari luar app, dibiarkan sampai mobil hidup lagi"); }
        }
        if (!want) return;

        boolean colorStill = colorOk && sentColor > 0 && now - colorAt > Guard.SETTLE,
                briStill = briOk && sentBri > 0 && now - briAt > Guard.SETTLE;
        if (!lockOn) {                                    // unlocked and no effect: follow the stock Settings
            if (effect == null && now > forceUntil) {
                if (colorOk && now - colorAt > Guard.SETTLE && stColor != ctx.base && ctx.cur == ctx.base) {
                    sentColor = stColor;
                    ctx.cur = stColor;
                    setBase(stColor);
                }
                if (briStill && stBri + 1 != ctx.bri) { sentBri = ctx.bri = stBri + 1; prefs(this).edit().putInt("bri", ctx.bri).apply(); }
            }
            return;
        }
        if (guard.check(Guard.LINK, true, stMusic != 1 && stDrive != 1, now)) { fixed("link mobil aktif"); unlinkModes(); }
        if (guard.check(Guard.BRI, briStill, stBri + 1 == sentBri, now)) {
            fixed("terang " + (stBri + 1) + ", balik ke " + sentBri);
            post(car -> car.write(Amb.set(Amb.SET_BRI, sentBri, 0)));
        }
        if (guard.check(Guard.COLOR, colorStill, stColor == sentColor, now)) {
            fixed("warna " + stColor + ", balik ke " + sentColor);
            final int shown = stColor, ours = sentColor;
            // first glide back from the car's colour; if that did not hold, plain writes
            if (effect == Effects.MUSIC || guard.tries(Guard.COLOR) > 1)
                post(car -> car.write(Amb.set(Amb.SET_COLOR, ours, 0)));
            else post(car -> { ctx.cur = shown; sentColor = shown; });
        }
    }

    private void fixed(String what) {
        fixes++;
        log(this, "override: " + what);
    }

    /** Key turned on, head unit woke up, or this app came back: put the light the way the user left it. */
    private void carStart(long now, boolean colorOk, boolean briOk) {
        guard.reset();
        forceUntil = now + 60_000;                        // the car may still set its own defaults for a while
        boolean right = stOn == 1 && colorOk && stColor == ctx.base && briOk && stBri + 1 == ctx.bri;
        want = autoOn || stOn == 1;
        log(this, "mobil hidup (kunci " + key + "), lampu " + (stOn == 1 ? "nyala" : "mati") + " warna " + stColor
                + " terang " + (stBri + 1));
        if (effect == Effects.MUSIC) startMusic();        // the audio tap does not survive a suspend
        if (autoOn) post(car -> {
            Effects.Effect e = effect;
            if (e != null) e.start(ctx);
            if (right) { sentColor = ctx.cur = ctx.base; sentBri = ctx.bri; return; }
            due = SystemClock.elapsedRealtime();
            play(car, Effects.intro(ctx), gen);
            if (sentBri != ctx.bri) car.write(Amb.set(Amb.SET_BRI, ctx.bri, 0));
        });
    }

    /** Two links to adbd: a pipe that only writes, and a second one for reads, so reading never stalls a fade. */
    final class Car {
        final AdbClient pen, eye;
        final boolean root;
        boolean piped;
        volatile boolean dead, seen;

        Car() throws Exception {
            KeyPair kp = loadOrCreateKey(getFilesDir());
            eye = link(kp);
            AdbClient p = null;
            boolean r;
            try {
                r = "0".equals(eye.shell("id -u").trim());
                p = link(kp);
                try {
                    p.openPipe(r ? "sh" : "su 0 sh");
                    p.pipeRun("H=" + Amb.HAL + ";");
                    piped = true;
                } catch (IOException e) {
                    log(AmbientService.this, "pipa gagal: " + e.getMessage());
                    p.close();
                    p = null;
                }
            } catch (Exception e) {
                eye.close();
                if (p != null) p.close();
                throw e;
            }
            root = r;
            pen = p;
        }

        private AdbClient link(KeyPair kp) throws Exception {
            AdbClient c = new AdbClient("127.0.0.1", 5555, 8000);
            try { c.connect(kp, "ambient@headunit", null); } catch (Exception e) { c.close(); throw e; }
            c.timeout(15_000);
            return c;
        }

        String sh(String cmd) throws IOException {
            synchronized (eye) { return eye.shell(root ? cmd : "su 0 sh -c '" + cmd.replace("'", "'\\''") + "'"); }
        }

        /** One write, now. 'after' is the caller's business. */
        void write(Amb.Step s) throws IOException {
            if (piped) pen.pipeRun(Amb.line(s)); else sh("H=" + Amb.HAL + "; " + Amb.line(s));
            long t = SystemClock.elapsedRealtime();
            if (s.prop == Amb.SET_COLOR) { sentColor = s.vals[0]; colorAt = t; ctx.cur = s.vals[0]; }
            else if (s.prop == Amb.SET_BRI) { sentBri = s.vals[0]; briAt = t; }
        }

        Map<Integer, Integer> read(int... props) throws IOException { return Amb.parse(sh(Amb.getScript(props))); }

        void close() {
            dead = true;
            eye.close();
            if (pen != null) pen.close();
            synchronized (lock) { lock.notifyAll(); }
        }
    }

    // ---- keys and log ----------------------------------------------------------------------------------------

    static KeyPair loadOrCreateKey(File dir) throws Exception {
        File pr = new File(dir, "adbkey.pk8"), pu = new File(dir, "adbkey.x509");
        KeyFactory kf = KeyFactory.getInstance("RSA");
        if (pr.exists() && pu.exists())
            return new KeyPair(kf.generatePublic(new X509EncodedKeySpec(readAll(pu))),
                    kf.generatePrivate(new PKCS8EncodedKeySpec(readAll(pr))));
        KeyPairGenerator g = KeyPairGenerator.getInstance("RSA");
        g.initialize(2048);
        KeyPair kp = g.generateKeyPair();
        writeFile(pr, kp.getPrivate().getEncoded(), false);
        writeFile(pu, kp.getPublic().getEncoded(), false);
        return kp;
    }

    static void log(Context c, String line) {
        String l = new SimpleDateFormat("HH:mm:ss", Locale.US).format(new Date()) + "  " + line;
        synchronized (LOG) {
            LOG.add(l);
            while (LOG.size() > 300) LOG.removeFirst();
        }
        try {
            File f = new File(c.getFilesDir(), "log.txt");
            if (f.length() > 64_000) f.delete();
            writeFile(f, (l + "\n").getBytes("UTF-8"), true);
        } catch (IOException ignored) { }
    }

    static String logText() {
        StringBuilder sb = new StringBuilder();
        synchronized (LOG) { for (int i = LOG.size() - 1; i >= 0; i--) sb.append(LOG.get(i)).append('\n'); }
        return sb.toString();
    }

    static byte[] readAll(File f) throws IOException {
        byte[] b = new byte[(int) f.length()];
        try (FileInputStream in = new FileInputStream(f)) {
            int off = 0, n;
            while (off < b.length && (n = in.read(b, off, b.length - off)) > 0) off += n;
        }
        return b;
    }

    static void writeFile(File f, byte[] b, boolean append) throws IOException {
        try (FileOutputStream o = new FileOutputStream(f, append)) { o.write(b); }
    }
}
