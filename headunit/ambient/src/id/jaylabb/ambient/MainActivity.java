package id.jaylabb.ambient;

import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.GridLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.TextView;

import java.util.ArrayList;
import java.util.List;

/** Built in code (the build has no resource step). Left: everyday control. Right: probes for the car test. */
public class MainActivity extends Activity {
    static final int BG = 0xFF0C0D10, CARD = 0xFF17191E, LINE = 0xFF2A2D35, INK = 0xFFEEF0F3,
            MUT = 0xFF8E95A1, ACC = 0xFF7CE0C3, WARN = 0xFFF2B544;

    private final Handler h = new Handler(Looper.getMainLooper());
    private float k = 1f;
    private TextView statusT, statusS, logT, musicT, glow;
    private Button autoB, lockB;
    private TextView guardT;
    private View warnRow;
    private final List<View> swatches = new ArrayList<>();
    private final List<Button> effectBtns = new ArrayList<>();
    private final List<Button> briBtns = new ArrayList<>();

    private int dp(float v) {
        return (int) TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v * k, getResources().getDisplayMetrics());
    }

    private TextView text(String s, float sp, int color, boolean bold) {
        TextView t = new TextView(this);
        t.setText(s);
        t.setTextSize(sp * k);
        t.setTextColor(color);
        t.setLineSpacing(0, 1.15f);
        if (bold) t.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
        return t;
    }

    private GradientDrawable round(int fill, int stroke, float r) {
        GradientDrawable g = new GradientDrawable();
        g.setColor(fill);
        g.setCornerRadius(dp(r));
        if (stroke != 0) g.setStroke(dp(2), stroke);
        return g;
    }

    private LinearLayout card(LinearLayout col, String title, String sub) {
        LinearLayout c = new LinearLayout(this);
        c.setOrientation(LinearLayout.VERTICAL);
        c.setPadding(dp(18), dp(16), dp(18), dp(18));
        c.setBackground(round(CARD, 0, 16));
        if (title != null) c.addView(text(title, 17, INK, true));
        if (sub != null) c.addView(text(sub, 13, MUT, false));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.topMargin = dp(14);
        col.addView(c, lp);
        return c;
    }

    private Button button(String s, View.OnClickListener l) {
        Button b = new Button(this);
        b.setText(s);
        b.setAllCaps(false);
        b.setTextSize(14 * k);
        b.setTextColor(INK);
        b.setBackground(round(0xFF22252C, 0, 12));
        b.setStateListAnimator(null);
        b.setPadding(dp(12), dp(8), dp(12), dp(8));
        b.setMinHeight(dp(46));
        b.setMinimumWidth(0);
        b.setMinWidth(0);
        b.setOnClickListener(l);
        return b;
    }

    private LinearLayout row(View... vs) {
        LinearLayout r = new LinearLayout(this);
        r.setBaselineAligned(false);           // else one- and two-line buttons shift and get clipped
        r.setGravity(Gravity.CENTER_VERTICAL);
        for (View v : vs) {
            LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
            lp.setMargins(dp(3), dp(4), dp(3), dp(4));   // equal top and bottom, or centring clips the button
            r.addView(v, lp);
        }
        return r;
    }

    private SeekBar slider(int max, int val, SeekBar.OnSeekBarChangeListener l) {
        SeekBar s = new SeekBar(this);
        s.setMax(max);
        s.setProgress(val);
        s.setOnSeekBarChangeListener(l);
        s.setMinimumHeight(dp(40));
        return s;
    }

    private abstract static class OnSlide implements SeekBar.OnSeekBarChangeListener {
        @Override public void onStartTrackingTouch(SeekBar s) { }
        @Override public void onStopTrackingTouch(SeekBar s) { }
    }

    private static AmbientService svc() { return AmbientService.I; }

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        startForegroundService(new Intent(this, AmbientService.class));
        android.util.DisplayMetrics dm = getResources().getDisplayMetrics();
        k = Math.max(1f, Math.min(2.2f, dm.widthPixels / dm.density / 900f));
        getWindow().setStatusBarColor(BG);
        getWindow().setNavigationBarColor(BG);

        LinearLayout root = new LinearLayout(this);
        root.setBackgroundColor(BG);
        root.setPadding(dp(20), dp(10), dp(20), dp(10));
        LinearLayout left = column(root, 1.25f), right = column(root, 1f);

        // ---- header + status
        String ver = "";
        try { PackageInfo pi = getPackageManager().getPackageInfo(getPackageName(), 0); ver = "v" + pi.versionName; }
        catch (Exception ignored) { }
        LinearLayout head = new LinearLayout(this);
        head.setGravity(Gravity.CENTER_VERTICAL);
        glow = new TextView(this);
        head.addView(glow, new LinearLayout.LayoutParams(dp(40), dp(40)));
        LinearLayout ht = new LinearLayout(this);
        ht.setOrientation(LinearLayout.VERTICAL);
        ht.setPadding(dp(14), 0, 0, 0);
        ht.addView(text("Ambient", 26, INK, true));
        statusT = text("", 14, MUT, false);
        ht.addView(statusT);
        head.addView(ht);
        left.addView(head);
        statusS = text(ver, 12, MUT, false);
        left.addView(statusS);
        warnRow = row(text("Link musik / drive mode aktif: warna dikunci mobil", 13, WARN, false),
                button("Matikan link", v -> { if (svc() != null) svc().unlinkModes(); }));
        warnRow.setVisibility(View.GONE);
        left.addView(warnRow);

        // ---- car start and overrides
        LinearLayout au = card(left, "Otomatis", null);
        autoB = button("", v -> { if (svc() != null) svc().setAuto(!svc().autoOn); refresh(); });
        lockB = button("", v -> { if (svc() != null) svc().setLock(!svc().lockOn); refresh(); });
        au.addView(row(autoB, lockB));
        guardT = text("", 13, MUT, false);
        guardT.setPadding(0, dp(8), 0, 0);
        au.addView(guardT);

        // ---- palette
        LinearLayout pal = card(left, "Warna", "Tap = transisi mulus · tahan = langsung loncat (kayak bawaan)");
        GridLayout g = new GridLayout(this);
        g.setColumnCount(16);
        int[] order = new int[Amb.RING.length + 2];
        System.arraycopy(Amb.RING, 0, order, 0, Amb.RING.length);
        order[Amb.RING.length] = Amb.WHITE_SOFT;
        order[Amb.RING.length + 1] = Amb.WHITE;
        for (int idx : order) {
            View sw = new View(this);
            sw.setTag(idx);
            sw.setBackground(round(0xFF000000 | Amb.rgb(idx), 0, 8));
            sw.setOnClickListener(v -> { if (svc() != null) svc().pickColor(idx); refresh(); });
            sw.setOnLongClickListener(v -> { if (svc() != null) svc().jumpColor(idx); refresh(); return true; });
            GridLayout.LayoutParams lp = new GridLayout.LayoutParams();
            lp.width = dp(38);
            lp.height = dp(38);
            lp.setMargins(dp(3), dp(3), dp(3), dp(3));
            g.addView(sw, lp);
            swatches.add(sw);
        }
        pal.addView(g);
        pal.addView(text("Kecepatan transisi", 13, MUT, false));
        AmbientService s0 = svc();
        int trans = s0 == null ? AmbientService.prefs(this).getInt("trans", 90) : s0.trans();
        pal.addView(slider(370, 400 - trans, new OnSlide() {
            @Override public void onProgressChanged(SeekBar s, int p, boolean u) { if (u && svc() != null) svc().setTrans(400 - p); }
        }));

        // ---- brightness
        LinearLayout br = card(left, "Terang", null);
        Button[] bb = new Button[7];
        for (int i = 1; i <= 5; i++) {
            final int lvl = i;
            bb[i - 1] = button(String.valueOf(i), v -> { if (svc() != null) svc().setBri(lvl); refresh(); });
            briBtns.add(bb[i - 1]);
        }
        bb[5] = button("Nyala", v -> { if (svc() != null) svc().power(true); });
        bb[6] = button("Mati", v -> { if (svc() != null) svc().power(false); });
        br.addView(row(bb));

        // ---- music
        LinearLayout mu = card(left, "Musik", "Lampu ikut ketukan lagu yang diputar di headunit. Kedip di tiap kick, warna ikut karakter lagu.");
        musicT = text("", 13, ACC, false);
        mu.addView(musicT);
        mu.addView(row(button("Mulai musik", v -> { if (svc() != null) svc().startEffect("music"); refresh(); }),
                button("Stop", v -> { if (svc() != null) svc().startEffect(null); refresh(); })));
        mu.addView(text("Kepekaan ketukan", 13, MUT, false));
        float sens = AmbientService.prefs(this).getFloat("sens", 0.5f);
        mu.addView(slider(100, Math.round(sens * 100), new OnSlide() {
            @Override public void onProgressChanged(SeekBar s, int p, boolean u) { if (u && svc() != null) svc().setSens(p / 100f); }
        }));

        // ---- effects
        LinearLayout ef = card(left, "Efek", "Jalan terus walau app ditutup. Warna dasar = warna yang kamu tap.");
        GridLayout eg = new GridLayout(this);
        eg.setColumnCount(2);
        for (Effects.Effect e : Effects.ALL) {
            Button x = button(e.name + "\n" + e.desc, v -> { if (svc() != null) svc().startEffect(e.id); refresh(); });
            x.setTag(e.id);
            x.setTextSize(13 * k);
            GridLayout.LayoutParams lp = new GridLayout.LayoutParams(GridLayout.spec(GridLayout.UNDEFINED, 1f),
                    GridLayout.spec(GridLayout.UNDEFINED, 1f));
            lp.width = 0;
            lp.setMargins(dp(3), dp(6), dp(3), 0);
            eg.addView(x, lp);
            effectBtns.add(x);
        }
        ef.addView(eg);
        ef.addView(text("Tempo", 13, MUT, false));
        float tempo = s0 == null ? AmbientService.prefs(this).getFloat("tempo", 0.5f) : s0.tempo();
        ef.addView(slider(100, Math.round(tempo * 100), new OnSlide() {
            @Override public void onProgressChanged(SeekBar s, int p, boolean u) { if (u && svc() != null) svc().setTempo(p / 100f); }
        }));
        ef.addView(row(button("Stop efek", v -> { if (svc() != null) svc().startEffect(null); refresh(); })));

        // ---- probes (right column)
        LinearLayout pr = card(right, "Tes 1 · Seberapa mulus", "Mobil parkir. Lihat lampunya sambil tes jalan.");
        pr.addView(row(button("Ukur latensi", v -> { if (svc() != null) svc().probeLatency(); }),
                button("Tes kecepatan langkah", v -> { if (svc() != null) svc().probeRate(); })));

        LinearLayout lg = card(right, "Log", "Terbaru di atas. Foto/kirim ini ke Claude setelah tes.");
        logT = text("", 12, MUT, false);
        logT.setTypeface(Typeface.MONOSPACE);
        logT.setTextIsSelectable(true);
        lg.addView(logT);

        setContentView(root);
        tick.run();
    }

    private LinearLayout column(LinearLayout root, float weight) {
        ScrollView sv = new ScrollView(this);
        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setPadding(dp(8), 0, dp(8), dp(24));
        sv.addView(col);
        root.addView(sv, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT, weight));
        return col;
    }

    private final Runnable tick = new Runnable() {
        @Override public void run() {
            refresh();
            h.postDelayed(this, 500);
        }
    };

    @Override protected void onDestroy() {
        h.removeCallbacks(tick);
        super.onDestroy();
    }

    private void toggle(Button b, String name, boolean on) {
        b.setText(name + (on ? ": aktif" : ": mati"));
        b.setBackground(round(on ? 0xFF1F3B33 : 0xFF22252C, on ? ACC : 0, 12));
    }

    private void refresh() {
        AmbientService s = svc();
        int on = AmbientService.stOn, bri = AmbientService.stBri, col = AmbientService.stColor;
        statusT.setText(AmbientService.link + "  ·  lampu " + (on == 1 ? "nyala" : on < 0 ? "?" : "mati")
                + "  ·  terang " + (bri >= 0 ? String.valueOf(bri + 1) : "?") + "/5  ·  warna " + (col > 0 ? col : "?")
                + (AmbientService.effectId != null ? "  ·  efek jalan" : ""));
        glow.setBackground(round(0xFF000000 | Amb.rgb(s != null ? s.cur() : col), 0, 20));
        warnRow.setVisibility(AmbientService.stMusic == 1 || AmbientService.stDrive == 1 ? View.VISIBLE : View.GONE);
        toggle(autoB, "Nyala saat mobil hidup", s != null && s.autoOn);
        toggle(lockB, "Kunci warna", s != null && s.lockOn);
        guardT.setText((s != null && s.lockOn ? "Warna dibalikin kalau diganti mobil atau Settings bawaan"
                : "Ikut warna dari Settings bawaan") + "  ·  override dibetulkan " + AmbientService.fixes + "x");
        int base = s == null ? -1 : s.base();
        for (View v : swatches) {
            int idx = (Integer) v.getTag();
            v.setBackground(round(0xFF000000 | Amb.rgb(idx), idx == base ? Color.WHITE : 0, 8));
        }
        String eid = AmbientService.effectId;
        for (Button x : effectBtns) x.setBackground(round(x.getTag().equals(eid) ? 0xFF1F3B33 : 0xFF22252C,
                x.getTag().equals(eid) ? ACC : 0, 12));
        int ub = s == null ? -1 : s.bri();
        for (int i = 0; i < briBtns.size(); i++)
            briBtns.get(i).setBackground(round(i + 1 == ub ? 0xFF1F3B33 : 0xFF22252C, i + 1 == ub ? ACC : 0, 12));
        boolean mOn = "music".equals(AmbientService.effectId);
        musicT.setText(mOn ? "Jalan  ·  " + AmbientService.musicInfo : "Mati");
        logT.setText(AmbientService.logText());
    }
}
