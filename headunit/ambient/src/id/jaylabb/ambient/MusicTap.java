package id.jaylabb.ambient;

import android.media.audiofx.Visualizer;

/** Listens to the output mix (audio session 0) and hands bass, total energy and centroid to a sink, ~20x/s. */
final class MusicTap implements Visualizer.OnDataCaptureListener {
    interface Sink { void frame(float bass, float total, float centHz, long t); }

    private Visualizer v;
    private Sink sink;
    volatile int frames, rateMilliHz;

    /** Call on a thread with a Looper (main). Returns null when OK, else the error. */
    String start(Sink s) {
        stop();
        sink = s;
        try {
            v = new Visualizer(0);
            v.setEnabled(false);
            int[] range = Visualizer.getCaptureSizeRange();
            v.setCaptureSize(Math.max(range[0], Math.min(range[1], 1024)));
            v.setScalingMode(Visualizer.SCALING_MODE_NORMALIZED);
            rateMilliHz = Visualizer.getMaxCaptureRate();
            v.setDataCaptureListener(this, rateMilliHz, false, true);
            v.setEnabled(true);
            return null;
        } catch (Throwable e) {
            stop();
            return e.toString();
        }
    }

    void stop() {
        if (v != null) {
            try { v.setEnabled(false); } catch (Throwable ignored) { }
            try { v.release(); } catch (Throwable ignored) { }
        }
        v = null;
    }

    @Override public void onWaveFormDataCapture(Visualizer vis, byte[] w, int rate) { }

    @Override public void onFftDataCapture(Visualizer vis, byte[] fft, int samplingMilliHz) {
        int n = fft.length / 2;
        float binHz = samplingMilliHz / 1000f / fft.length;
        float bass = 0, total = 0, weighted = 0;
        for (int k = 1; k < n; k++) {
            float re = fft[2 * k], im = fft[2 * k + 1];
            float m = re * re + im * im;
            float f = k * binHz;
            if (f >= 35 && f <= 160) bass += m;
            if (f >= 35 && f <= 12000) { total += m; weighted += m * f; }
        }
        frames++;
        if (sink != null) sink.frame(bass, total, total > 0 ? weighted / total : 0, android.os.SystemClock.elapsedRealtime());
    }
}
