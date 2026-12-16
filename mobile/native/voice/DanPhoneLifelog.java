package app.done.dan.voice;

import android.Manifest;
import android.app.AppOpsManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.media.AudioDeviceCallback;
import android.media.AudioDeviceInfo;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import android.os.Process;
import androidx.core.content.ContextCompat;
import io.github.jaredmdobson.concentus.OpusApplication;
import io.github.jaredmdobson.concentus.OpusEncoder;
import io.github.jaredmdobson.concentus.OpusSignal;
import java.io.File;
import java.util.Arrays;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Until the pin can be worn every day (2026-10-12): the phone's own microphone feeds the same always-on recording
 * (DanPinLifelog) in the pin's own shape — 10 ms Opus frames, 16 kHz mono, wrapped as Omi packets
 * ([index lo, index hi, sub] + frame) — so the speech cutting, the .dpo files, the uploads and the PC side stay as
 * they are. It records only while the owner's switch (設定「スマホで記録」) is on, no pin is linked (the pin takes over
 * the moment its link is ready, DanPinLink) and no call holds the audio (DanAudioLease: phone calls and the pin
 * relay). It captures inside the standing pin foreground service (DanVoiceCallService PIN, microphone type), so
 * the screen may be off and the phone in a pocket; a partial wake lock keeps the CPU up between frames.
 *
 * While the owner's PineBuds are connected (2026-12-08, 本人「PineBudsをつないでいる間はずっとイヤホンのマイクで録る」),
 * the capture takes the earbuds' microphone instead (Bluetooth SCO, as a call does), so the phone can stay in a
 * pocket while the owner talks walking. Meanwhile music in the earbuds plays at call quality — the owner chose that.
 * Any call (the phone's, LINE's, Dan's own) gets the earbuds back: in a call mode the capture returns to the phone
 * microphone and lets the call's own route stand. The route is decided again whenever the earbuds come or go or
 * the audio mode changes.
 */
public final class DanPhoneLifelog {
  private static final String TAG = "DanPinBle";
  private static final int RATE = 16000, FRAME = 160;          // 10 ms, the pin's frame length
  private static final int BITRATE = 32_000, COMPLEXITY = 5;   // the pin's bitrate (firmware config.h); complexity for a phone CPU
  private static volatile DanPhoneLifelog instance;

  private final Context context;
  private final Handler main = new Handler(Looper.getMainLooper());
  private final AtomicReference<Thread> worker = new AtomicReference<>();
  private int captureThreads;  // includes retiring workers until their AudioRecord and SCO route are released
  private volatile boolean pinReady, callActive, injecting, external;
  private OpusEncoder externalEncoder;   // the earbuds' call copy (DanBudsCallCopy), one call at a time
  private final byte[] externalOut = new byte[1275];
  private volatile String state = "off";
  private volatile long frames;   // frames handed over since the app started (diagnostics)
  private volatile long lastInputAt = -1;
  private volatile AudioRecord activeInput;
  private volatile boolean viaBuds;   // the running capture takes the earbuds' microphone
  private final Object routeLock = new Object();
  private Thread routeOwner;          // the capture thread whose request holds the earbuds' route (guarded by routeLock)
  // Music or a video playing (2026-12-08 本人「イヤホンをつなぐとインスタとかYouTubeの音量を変えられない」): while the
  // earbuds' call route is held, Android plays media over it at call quality and the volume keys move the call volume.
  // So the capture lets the earbuds go while media plays and takes them back after 3 s of quiet.
  private volatile boolean mediaOn;
  private long mediaQuietSince;       // main thread
  private final Runnable mediaCheck = this::checkMedia;
  private int index;              // packet index, counted as the pin counts
  /** Told the moment the microphone's permission changes (kept as a field: AppOpsManager holds it by identity). */
  private final AppOpsManager.OnOpChangedListener permissionWatch = (op, pkg) -> refresh("permission changed");

  private DanPhoneLifelog(Context ctx) {
    context = ctx.getApplicationContext();
    pinReady = DanPinLink.INSTANCE.current() != null;
    callActive = DanAudioLease.active();
    // The microphone's permission is known the moment it changes (taken away or given back in Settings, the privacy
    // toggle, an adb/appops change), not at the next event: the RECORD_AUDIO app op is what every such change moves,
    // and AppOpsManager calls back on each move (API 19+). Until 2026-10-12 a revoke went unnoticed: the microphone
    // kept delivering silence, the notification kept saying 記録中.
    AppOpsManager ops = (AppOpsManager) context.getSystemService(Context.APP_OPS_SERVICE);
    ops.startWatchingMode(AppOpsManager.OPSTR_RECORD_AUDIO, context.getPackageName(), permissionWatch);
    // The earbuds connecting or leaving, and calls beginning or ending, move the capture between the earbuds'
    // microphone and the phone's.
    if (Build.VERSION.SDK_INT >= 31) {
      AudioManager am = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
      am.registerAudioDeviceCallback(new AudioDeviceCallback() {
        @Override public void onAudioDevicesAdded(AudioDeviceInfo[] added) { if (touchesBuds(added)) reroute("earbuds came"); }
        @Override public void onAudioDevicesRemoved(AudioDeviceInfo[] removed) { if (touchesBuds(removed)) reroute("earbuds left"); }
      }, main);
      am.addOnModeChangedListener(context.getMainExecutor(), mode -> reroute("audio mode " + mode));
      am.registerAudioPlaybackCallback(new AudioManager.AudioPlaybackCallback() {
        @Override public void onPlaybackConfigChanged(java.util.List<android.media.AudioPlaybackConfiguration> configs) { checkMediaSoon(300); }
      }, main);
      checkMediaSoon(0);
    }
  }

  private void checkMediaSoon(long delayMs) {
    main.removeCallbacks(mediaCheck);
    main.postDelayed(mediaCheck, delayMs);
  }

  /** Main thread: is music or a video playing? Starting gives the earbuds back at once; stopping waits 3 s of quiet. */
  private void checkMedia() {
    AudioManager am = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
    if (am.isMusicActive()) {
      mediaQuietSince = 0;
      if (!mediaOn) { mediaOn = true; android.util.Log.i(TAG, "phone lifelog: media playing"); reroute("media playing"); }
      checkMediaSoon(10_000);   // a stop is told by the callback; this only guards a missed one
      return;
    }
    if (!mediaOn) return;
    long now = SystemClock.elapsedRealtime();
    if (mediaQuietSince == 0) mediaQuietSince = now;
    if (now - mediaQuietSince >= 3_000) {
      mediaOn = false;
      mediaQuietSince = 0;
      android.util.Log.i(TAG, "phone lifelog: media stopped");
      reroute("media stopped");
      DanVoiceCallService.refreshNotification();
    } else {
      checkMediaSoon(1_000);
    }
  }

  /** The owner's earbuds: PineBuds (Dan's firmware keeps the name PineBuds Pro). */
  private static boolean isBuds(AudioDeviceInfo d) {
    if (d == null) return false;
    int t = d.getType();
    if (t != AudioDeviceInfo.TYPE_BLUETOOTH_SCO && t != AudioDeviceInfo.TYPE_BLUETOOTH_A2DP) return false;
    CharSequence name = d.getProductName();
    return name != null && name.toString().toLowerCase(java.util.Locale.ROOT).contains("pinebuds");
  }

  private static boolean touchesBuds(AudioDeviceInfo[] list) {
    if (list != null) for (AudioDeviceInfo d : list) if (isBuds(d)) return true;
    return false;
  }

  /** Main thread: the right microphone may have changed; a running capture starts over on the right one. */
  private void reroute(String why) {
    boolean want = wantBuds();
    if (worker.get() == null || want == viaBuds) return;
    android.util.Log.i(TAG, "phone lifelog: microphone change (" + why + ") to " + (want ? "earbuds" : "phone"));
    synchronized (this) { stop(); }
    refresh(why);
  }

  /** The earbuds' microphone is wanted: they are connected for calls and no call is on. */
  private boolean wantBuds() {
    if (Build.VERSION.SDK_INT < 31) return false;
    AudioManager am = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
    return !mediaOn && am.getMode() == AudioManager.MODE_NORMAL && budsLink(am) != null;
  }

  /** The earbuds as a call device (Bluetooth SCO), or null. */
  static AudioDeviceInfo budsLink(AudioManager am) {
    if (Build.VERSION.SDK_INT < 31) return null;
    for (AudioDeviceInfo d : am.getAvailableCommunicationDevices()) if (d.getType() == AudioDeviceInfo.TYPE_BLUETOOTH_SCO && isBuds(d)) return d;
    return null;
  }

  /** The earbuds' microphone as an input device (same address as the call device), or null. */
  static AudioDeviceInfo budsInput(AudioManager am, AudioDeviceInfo link) {
    for (AudioDeviceInfo d : am.getDevices(AudioManager.GET_DEVICES_INPUTS)) {
      if (d.getType() == AudioDeviceInfo.TYPE_BLUETOOTH_SCO && (link == null || link.getAddress().equals(d.getAddress()))) return d;
    }
    return null;
  }

  /** Capture thread: asks Android for the earbuds' call route; true when granted. */
  private boolean takeBuds(Thread me) {
    if (Build.VERSION.SDK_INT < 31) return false;
    AudioManager am = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
    if (mediaOn || am.getMode() != AudioManager.MODE_NORMAL) return false;
    AudioDeviceInfo link = budsLink(am);
    if (link == null) return false;
    synchronized (routeLock) {
      boolean ok;
      try { ok = am.setCommunicationDevice(link); } catch (Exception e) { ok = false; }
      if (ok) routeOwner = me;
      android.util.Log.i(TAG, "phone lifelog: earbuds' microphone " + (ok ? "taken" : "refused") + " (" + link.getProductName() + ")");
      return ok;
    }
  }

  /** Capture thread: gives the earbuds' route back, unless a newer capture already holds it. */
  private void releaseBuds(Thread me) {
    if (Build.VERSION.SDK_INT < 31) return;
    synchronized (routeLock) {
      if (routeOwner != me) return;
      routeOwner = null;
      try { ((AudioManager) context.getSystemService(Context.AUDIO_SERVICE)).clearCommunicationDevice(); } catch (Exception ignored) {}
      android.util.Log.i(TAG, "phone lifelog: earbuds' microphone given back");
    }
  }

  /**
   * The microphone's permission as it is set now: the runtime permission, and the RECORD_AUDIO app op's own mode
   * (allow / foreground / ignore). The privacy toggle and an appops change show up in the op, not in the permission.
   * The RAW mode is the setting itself; the evaluated one would also say "ignored" merely because the app is in the
   * background, which is not a permission matter (the foreground service's microphone type settles that).
   */
  @SuppressWarnings("deprecation")
  public static boolean permitted(Context context) {
    if (ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) return false;
    AppOpsManager ops = (AppOpsManager) context.getSystemService(Context.APP_OPS_SERVICE);
    int mode = Build.VERSION.SDK_INT >= 29
        ? ops.unsafeCheckOpRawNoThrow(AppOpsManager.OPSTR_RECORD_AUDIO, Process.myUid(), context.getPackageName())
        : ops.checkOpNoThrow(AppOpsManager.OPSTR_RECORD_AUDIO, Process.myUid(), context.getPackageName());
    return mode == AppOpsManager.MODE_ALLOWED || mode == AppOpsManager.MODE_FOREGROUND || mode == AppOpsManager.MODE_DEFAULT;
  }

  public static DanPhoneLifelog get(Context ctx) {
    DanPhoneLifelog i = instance;
    if (i == null) synchronized (DanPhoneLifelog.class) { i = instance; if (i == null) instance = i = new DanPhoneLifelog(ctx); }
    return i;
  }

  private static SharedPreferences prefs(Context ctx) { return ctx.getSharedPreferences("dan_pin", Context.MODE_PRIVATE); }

  /** The owner's switch, as saved. */
  public static boolean isEnabled(Context ctx) { return prefs(ctx).getBoolean("phone_record", false); }

  /** The owner's switch. [apiBase] (when given) is where the segments go, as startPinLink remembers it. */
  public static void setEnabled(Context ctx, boolean on, String apiBase) {
    prefs(ctx).edit().putBoolean("phone_record", on).apply();
    if (apiBase != null && !apiBase.isEmpty()) DanPinLink.INSTANCE.rememberApi(ctx, apiBase);
    DanPhoneLifelog self = get(ctx);
    DanLifelogResume.schedule(ctx);
    if (on) self.ensureService();
    self.refresh(on ? "switch on" : "switch off");
  }

  /** At app start or sign-in: carry on if the switch is on (the service is brought back; the pin link has its own). */
  public static void resume(Context ctx, String apiBase) {
    if (!isEnabled(ctx)) return;
    if (apiBase != null && !apiBase.isEmpty()) DanPinLink.INSTANCE.rememberApi(ctx, apiBase);
    DanPhoneLifelog self = get(ctx);
    DanLifelogResume.schedule(ctx);
    self.ensureService();
    if (self.worker.get() != null && !flowing() && !paused(ctx) && permitted(ctx)) {
      self.recover();
    } else {
      self.refresh("resume");
    }
  }

  /** Quiet frames count too. A thread stuck in read(), or muted by Android, is not evidence of capture. */
  public static boolean flowing() {
    DanPhoneLifelog i = instance;
    if (i == null || i.worker.get() == null) return false;
    AudioRecord input = i.activeInput;
    long last = i.lastInputAt;
    if (input == null || last < 0 || SystemClock.elapsedRealtime() - last > 15_000) return false;
    if (Build.VERSION.SDK_INT >= 29) {
      try {
        android.media.AudioRecordingConfiguration config = input.getActiveRecordingConfiguration();
        if (config != null && config.isClientSilenced()) return false;
      } catch (RuntimeException unavailable) { return false; }
    }
    return true;
  }

  public static boolean paused(Context ctx) {
    DanPhoneLifelog i = instance;
    return (i != null && (i.pinReady || i.callActive || i.external || i.injecting))
        || DanPinLink.INSTANCE.current() != null || DanAudioLease.active()
        || ((AudioManager) ctx.getSystemService(Context.AUDIO_SERVICE)).getMode() != AudioManager.MODE_NORMAL;
  }

  /** One replacement at most while a previous AudioRecord is still releasing. */
  public synchronized void recover() {
    if (!isEnabled(context) || paused(context) || !permitted(context) || flowing() || captureThreads > 1) return;
    android.util.Log.i(TAG, "phone lifelog: no microphone data, retrying");
    stop();
    refresh("missing microphone data");
  }

  /** True while a capture worker exists. Use flowing() for a progress check. */
  public static boolean capturing() { DanPhoneLifelog i = instance; return i != null && i.worker.get() != null; }
  /** off / no_permission / pin / call / test_input / recording — for the notification, logs and the adb hook. */
  public static String status() { DanPhoneLifelog i = instance; return i == null ? "off" : i.state; }
  /** True while the capture takes the earbuds' microphone. */
  public static boolean viaEarbuds() { DanPhoneLifelog i = instance; return i != null && i.worker.get() != null && i.viaBuds; }
  /** True while the earbuds are connected but let go because music or a video is playing. */
  public static boolean earbudsYieldedToMedia() {
    DanPhoneLifelog i = instance;
    if (i == null || i.worker.get() == null || i.viaBuds || !i.mediaOn || Build.VERSION.SDK_INT < 31) return false;
    return budsLink((AudioManager) i.context.getSystemService(Context.AUDIO_SERVICE)) != null;
  }
  public static long framesHanded() { DanPhoneLifelog i = instance; return i == null ? 0 : i.frames; }

  /** DanPinLink: the pin's link became ready (true) or dropped (false). Any thread. */
  public static void pinChanged(boolean ready) {
    DanPhoneLifelog i = instance;
    if (i != null) { i.pinReady = ready; i.refresh(ready ? "pin ready" : "pin gone"); }
  }

  /** DanAudioLease: a call (phone or relay) took the audio (true) or gave it back (false). Any thread. */
  public static void leaseChanged(boolean active) {
    DanPhoneLifelog i = instance;
    if (i != null) { i.callActive = active; i.refresh(active ? "call" : "call ended"); }
  }

  /**
   * DanBudsCallCopy: the earbuds began (true) or stopped (false) copying a call's two voices. Meanwhile the phone
   * microphone pauses (Android gives it only silence during a call) and the copy is recorded in its place.
   */
  public static void externalChanged(Context ctx, boolean active) {
    DanPhoneLifelog i = get(ctx);
    synchronized (i) { i.external = active; i.externalEncoder = null; }
    i.refresh(active ? "buds call copy" : "buds call copy ended");
  }

  /** DanBudsCallCopy: one 10 ms frame (16 kHz mono) of the call, both voices mixed. Recorded only with the switch on. */
  public static void offerExternal(Context ctx, short[] pcm) {
    DanPhoneLifelog i = get(ctx);
    if (!isEnabled(ctx) || i.pinReady) return;
    synchronized (i) {
      if (!i.external) return;
      try {
        DanPinLifelog sink = DanPinLifelog.get(i.context);
        if (sink == null) return;
        if (i.externalEncoder == null) i.externalEncoder = encoder();
        i.hand(i.externalEncoder, sink, pcm, i.externalOut);
      } catch (Exception e) {
        android.util.Log.w(TAG, "phone lifelog: buds frame not recorded: " + e);
      }
    }
  }

  /** The standing service (DanVoiceCallService PIN). Started from the screen, Android grants the microphone type. */
  private void ensureService() {
    try {
      Intent intent = new Intent(context, DanVoiceCallService.class).setAction("PIN");
      if (DanVoiceCallService.getPinMode()) context.startService(intent); else ContextCompat.startForegroundService(context, intent);
    } catch (Exception e) { android.util.Log.w(TAG, "phone lifelog: service not started: " + e); }
  }

  /** Decides from the switch, the pin, the calls and the permission; starts or stops the capture. Any thread. */
  public synchronized void refresh(String why) {
    boolean enabled = isEnabled(context);
    boolean permitted = DanPhoneLifelog.permitted(context);
    boolean want = enabled && !pinReady && !callActive && !injecting && !external && permitted;
    String next = !enabled ? "off" : !permitted ? "no_permission" : pinReady ? "pin" : callActive ? "call" : injecting ? "test_input" : external ? "buds_call" : "recording";
    if (want && worker.get() == null) start();
    else if (!want) stop();
    if (!next.equals(state)) {
      state = next;
      android.util.Log.i(TAG, "phone lifelog: " + next + " (" + why + ")");
      DanVoiceCallService.refreshNotification();
    }
    if (!enabled || pinReady || callActive || external || injecting) DanLifelogResume.withdraw(context);
  }

  private void start() {
    Thread t = new Thread(this::run, "DanPhoneLifelog");
    t.setDaemon(true);
    lastInputAt = -1;
    activeInput = null;
    captureThreads++;
    worker.set(t);
    t.start();
  }

  /** The draft screen must not open its microphone while an interrupted capture still owns the route. */
  public synchronized void awaitMicrophoneRelease() throws InterruptedException {
    long deadline = SystemClock.elapsedRealtime() + 3000;
    while (captureThreads > 0) {
      long remaining = deadline - SystemClock.elapsedRealtime();
      if (remaining <= 0) throw new IllegalStateException("microphone release timed out");
      wait(remaining);
    }
  }

  private void stop() {
    Thread t = worker.getAndSet(null);
    if (t != null) t.interrupt();
  }

  private static OpusEncoder encoder() throws Exception {
    OpusEncoder e = new OpusEncoder(RATE, 1, OpusApplication.OPUS_APPLICATION_VOIP);
    e.setBitrate(BITRATE);
    e.setUseVBR(true);
    e.setUseConstrainedVBR(false);
    e.setComplexity(COMPLEXITY);
    e.setSignalType(OpusSignal.OPUS_SIGNAL_VOICE);
    return e;
  }

  /** One 10 ms frame, encoded and handed over as the pin hands its own. */
  private void hand(OpusEncoder encoder, DanPinLifelog sink, short[] pcm, byte[] out) throws Exception {
    int n = encoder.encode(pcm, 0, FRAME, out, 0, out.length);
    if (n <= 0) return;
    byte[] packet = new byte[3 + n];
    packet[0] = (byte) index; packet[1] = (byte) (index >> 8); packet[2] = 0;
    index = (index + 1) & 0xFFFF;
    System.arraycopy(out, 0, packet, 3, n);
    sink.offer(packet);
    frames++;
  }

  private void run() {
    Thread me = Thread.currentThread();
    AudioRecord record = null;
    PowerManager.WakeLock lock = null;
    long handed = frames;
    try {
      DanPinLifelog sink = DanPinLifelog.get(context);
      if (sink == null) throw new IllegalStateException("lifelog unavailable");
      OpusEncoder encoder = encoder();
      int min = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
      // 1 s of buffer: a GC pause or a busy moment must not drop audio
      boolean buds = takeBuds(me);
      viaBuds = buds;
      // The earbuds' microphone comes over the call link, which Android routes to the voice-communication source.
      record = new AudioRecord(buds ? MediaRecorder.AudioSource.VOICE_COMMUNICATION : MediaRecorder.AudioSource.VOICE_RECOGNITION,
          RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, Math.max(min, RATE * 2));
      if (record.getState() != AudioRecord.STATE_INITIALIZED) throw new IllegalStateException("microphone not available");
      if (buds) {
        AudioManager am = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
        AudioDeviceInfo in = budsInput(am, budsLink(am));
        if (in != null) record.setPreferredDevice(in);
      }
      PowerManager pm = (PowerManager) context.getSystemService(Context.POWER_SERVICE);
      lock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Dan:PhoneLifelog");
      lock.acquire();
      record.startRecording();
      if (record.getRecordingState() != AudioRecord.RECORDSTATE_RECORDING) throw new IllegalStateException("microphone did not start");
      synchronized (this) {
        if (worker.get() != me) return;
        activeInput = record;
      }
      android.util.Log.i(TAG, "phone lifelog: microphone open (" + (buds ? "earbuds" : "phone") + ")");
      DanVoiceCallService.refreshNotification();
      short[] pcm = new short[FRAME];
      byte[] out = new byte[1275];
      int at = 0;
      while (worker.get() == me && !me.isInterrupted()) {
        int n = record.read(pcm, at, FRAME - at);
        if (n < 0) throw new IllegalStateException("microphone read " + n);
        at += n;
        if (at < FRAME) continue;
        at = 0;
        if (worker.get() != me) break;
        hand(encoder, sink, pcm, out);
        if (activeInput == record) {
          boolean first = lastInputAt < 0;
          lastInputAt = SystemClock.elapsedRealtime();
          if (first) main.post(() -> {
            if (flowing()) DanLifelogResume.withdraw(context);
          });
        }
      }
    } catch (Exception e) {
      android.util.Log.w(TAG, "phone lifelog: stopped: " + e);
      // A failure with no visible cause (the microphone busy or not available) can only be tried again after a while.
      // A permission taken away is seen by the watcher the moment it happens; if the failure was that, settle the
      // state now, not in 30 s.
      main.postDelayed(() -> refresh("retry"), permitted(context) ? 30_000 : 0);
    } finally {
      if (record != null) { try { record.stop(); } catch (Exception ignored) {} record.release(); }
      releaseBuds(me);
      Thread now = worker.get();
      if (now == me || now == null) viaBuds = false;   // a newer capture keeps its own
      if (lock != null && lock.isHeld()) lock.release();
      synchronized (this) {
        if (worker.compareAndSet(me, null)) activeInput = null;
        captureThreads--;
        notifyAll();
      }
      android.util.Log.i(TAG, "phone lifelog: microphone closed after " + (frames - handed) + " frames");
      DanVoiceCallService.refreshNotification();   // the capture ended (also on its own): the notification must not say 記録中
    }
  }

  /**
   * Developer test over adb (PIN_SELFTEST --es phone_wav <path> [--ei speed N]): a 16 kHz mono WAV in place of the
   * microphone, through the very same encoder and hand-over, at [speed] × real time (0 = as fast as possible). The
   * microphone pauses meanwhile. Two seconds of silence follow so the last segment closes.
   */
  public void inject(String path, int speed) {
    Thread t = new Thread(() -> {
      injecting = true;
      refresh("test input");
      try {
        short[] all = readWav(new File(path));
        DanPinLifelog sink = DanPinLifelog.get(context);
        if (sink == null) throw new IllegalStateException("lifelog unavailable");
        OpusEncoder encoder = encoder();
        short[] pcm = new short[FRAME];
        byte[] out = new byte[1275];
        long began = System.nanoTime(), next = began;
        int count = all.length / FRAME + 200;
        for (int f = 0; f < count; f++) {
          int i = f * FRAME;
          if (i + FRAME <= all.length) System.arraycopy(all, i, pcm, 0, FRAME); else Arrays.fill(pcm, (short) 0);
          hand(encoder, sink, pcm, out);
          if (speed > 0) {
            next += 10_000_000L / speed;
            long wait = next - System.nanoTime();
            if (wait > 0) Thread.sleep(wait / 1_000_000L, (int) (wait % 1_000_000L));
          }
        }
        android.util.Log.i(TAG, "phone lifelog: test input done frames=" + count + " in " + (System.nanoTime() - began) / 1_000_000 + " ms");
      } catch (Exception e) {
        android.util.Log.w(TAG, "phone lifelog: test input failed: " + e);
      } finally {
        injecting = false;
        refresh("test input done");
      }
    }, "DanPhoneLifelogTest");
    t.setDaemon(true);
    t.start();
  }

  /** 16-bit mono PCM of a plain WAV file (the 16 kHz mono test input). */
  private static short[] readWav(File file) throws Exception {
    byte[] bytes = java.nio.file.Files.readAllBytes(file.toPath());
    int at = 12;
    while (at + 8 <= bytes.length) {
      int size = (bytes[at + 4] & 255) | ((bytes[at + 5] & 255) << 8) | ((bytes[at + 6] & 255) << 16) | ((bytes[at + 7] & 255) << 24);
      if (bytes[at] == 'd' && bytes[at + 1] == 'a' && bytes[at + 2] == 't' && bytes[at + 3] == 'a') {
        int n = Math.min(size, bytes.length - at - 8) / 2;
        short[] pcm = new short[n];
        for (int i = 0; i < n; i++) pcm[i] = (short) ((bytes[at + 8 + i * 2] & 255) | (bytes[at + 9 + i * 2] << 8));
        return pcm;
      }
      at += 8 + size + (size & 1);
    }
    throw new IllegalStateException("no data chunk");
  }
}
