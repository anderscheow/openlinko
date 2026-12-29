package id.jaylabb.ambient;

/**
 * Compares what the lamp reports with what we last asked for and says what to repair. A difference must show up in two
 * reads in a row (the feedback lags a write). A repair that does not stick is tried a few times, then only once a
 * minute, so we never flicker against the car.
 */
final class Guard {
    static final int COLOR = 0, BRI = 1, ON = 2, LINK = 3;
    static final int TRIES = 4;
    static final long SETTLE = 1500, REST = 60_000;

    private final int[] bad = new int[4], tries = new int[4];
    private final long[] next = new long[4];

    /** True when this channel should be written again now. known = the car gave a usable value and we are not mid-write. */
    boolean check(int ch, boolean known, boolean ok, long t) {
        if (!known) { bad[ch] = 0; return false; }
        if (ok) { bad[ch] = 0; tries[ch] = 0; next[ch] = 0; return false; }
        if (++bad[ch] < 2 || t < next[ch]) return false;
        bad[ch] = 0;
        tries[ch]++;
        next[ch] = t + (tries[ch] >= TRIES ? REST : SETTLE);
        return true;
    }

    int tries(int ch) { return tries[ch]; }

    void reset() {
        for (int i = 0; i < 4; i++) { bad[i] = 0; tries[i] = 0; next[i] = 0; }
    }
}
