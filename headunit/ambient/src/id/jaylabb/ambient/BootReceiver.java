package id.jaylabb.ambient;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** Restart the service after an update (and after boot, so a running effect can come back later). */
public class BootReceiver extends BroadcastReceiver {
    @Override public void onReceive(Context c, Intent i) {
        c.startForegroundService(new Intent(c, AmbientService.class));
    }
}
