package app.done.dan.voice;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.Context;

/** A gap is measured from the last decoded audio, even if Bluetooth still says connected. */
public final class DanRecordingGap {
  private static final String CHANNEL = "dan_recording_gaps";
  private static final int NOTICE = 7163;
  private volatile long lastAudioAt;
  private boolean warned;
  private boolean visible;

  public void frame(long now) { lastAudioAt = now; }

  public void check(Context context, boolean call, boolean enabled, long now) {
    long last = lastAudioAt;
    boolean gap = call && enabled && last > 0 && now - last >= 6000;
    NotificationManager manager = context.getSystemService(NotificationManager.class);
    if (gap && !warned) {
      NotificationChannel channel = new NotificationChannel(CHANNEL, "通話録音の中断", NotificationManager.IMPORTANCE_HIGH);
      channel.setSound(null, null);
      manager.createNotificationChannel(channel);
      manager.notify(NOTICE, new Notification.Builder(context, CHANNEL)
          .setSmallIcon(android.R.drawable.ic_btn_speak_now).setContentTitle("この通話は今録れていません")
          .setOnlyAlertOnce(true).setAutoCancel(true).build());
      warned = visible = true;
    } else if (!gap && visible) {
      manager.cancel(NOTICE);
      visible = false;
    }
    if (!call) {
      lastAudioAt = 0;
      warned = false;
    }
  }
}
