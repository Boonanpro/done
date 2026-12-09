package app.done.dan.voice;

import android.annotation.SuppressLint;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothHeadset;
import android.bluetooth.BluetoothManager;
import android.bluetooth.BluetoothProfile;
import android.bluetooth.BluetoothSocket;
import android.content.Context;
import android.media.AudioManager;
import android.os.Handler;
import android.os.Looper;
import android.os.ParcelUuid;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.util.List;
import java.util.UUID;

/**
 * The owner's earbuds (PineBuds Pro with Dan's firmware, 2026-11-30) copy both voices of a call — the far end the
 * bud plays and the near end it sends — over their own Bluetooth serial channel. Android gives no app the audio of
 * a LINE or phone call, but the bud has both, so the copy needs no button and nobody is told.
 *
 * While the phone is in a call (audio mode IN_CALL or IN_COMMUNICATION) and a headset that offers the Dan call copy
 * service is connected, this opens that channel, keeps the raw stream in files/budcall/ (for checking), mixes the
 * two voices into one 16 kHz mono track and hands it to the always-on recording (DanPhoneLifelog.offerExternal), so
 * the call is cut, uploaded and written out like every other conversation. The phone microphone pauses meanwhile:
 * during a call Android gives it only silence anyway.
 *
 * Wire format: see the firmware (services/tota/dan_callcopy.h). One record: "DC", kind (0 near, 1 far, 2 call start,
 * 3 call end), rate/1000, seq u16, nsamp u16, IMA ADPCM predictor i16, step index u8, dropped u8, bud ms u32, then
 * nsamp/2 bytes of IMA ADPCM (low nibble first).
 */
public final class DanBudsCallCopy {
  private static final String TAG = "DanBudsCallCopy";
  public static final UUID SERVICE = UUID.fromString("d0a7c011-ca11-4c0b-9e5d-da11ca11c0b1");
  private static volatile DanBudsCallCopy instance;

  private final Context context;
  private final Handler main = new Handler(Looper.getMainLooper());
  private final AudioManager audio;
  private volatile Thread reader;
  private volatile BluetoothSocket socket;
  private volatile boolean inCall;
  private volatile String state = "idle";
  private volatile long records, bytes;
  private final DanRecordingGap recordingGap = new DanRecordingGap();
  private long retryAt, callEndedAt;   // elapsedRealtime: next attach attempt; when the phone left the call
  private final Runnable poll = this::check;

  private DanBudsCallCopy(Context ctx) {
    context = ctx.getApplicationContext();
    audio = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
  }

  /** Starts watching for calls (idempotent). Called with the standing recording service. */
  public static void start(Context ctx) {
    DanBudsCallCopy i = instance;
    if (i == null) synchronized (DanBudsCallCopy.class) { i = instance; if (i == null) { instance = i = new DanBudsCallCopy(ctx); i.watch(); } }
  }

  /** idle / searching / connected / no_service — for logs and the adb hook. */
  public static String status() { DanBudsCallCopy i = instance; return i == null ? "off" : i.state + " records=" + i.records + " bytes=" + i.bytes; }

  private void watch() {
    if (android.os.Build.VERSION.SDK_INT >= 31) {
      audio.addOnModeChangedListener(context.getMainExecutor(), mode -> check());
    }
    main.post(poll);
  }

  private static boolean callMode(int mode) {
    return mode == AudioManager.MODE_IN_CALL || mode == AudioManager.MODE_IN_COMMUNICATION
        || (android.os.Build.VERSION.SDK_INT >= 33 && mode == AudioManager.MODE_CALL_REDIRECT)
        || (android.os.Build.VERSION.SDK_INT >= 33 && mode == AudioManager.MODE_COMMUNICATION_REDIRECT);
  }

  /** Main thread: on a call, make sure a reader is attached; after the call, make sure it ends. */
  private synchronized void check() {
    main.removeCallbacks(poll);
    long now = android.os.SystemClock.elapsedRealtime();
    boolean call = callMode(audio.getMode()) && (!DanAudioLease.active() || DanAudioLease.current("draft") != null);   // Dan's own calls are recorded by Dan
    if (call && !inCall) { android.util.Log.i(TAG, "call began (mode " + audio.getMode() + ")"); retryAt = 0; }
    if (!call && inCall) { android.util.Log.i(TAG, "call ended (mode " + audio.getMode() + ")"); callEndedAt = now; }
    recordingGap.check(context, call, DanPhoneLifelog.isEnabled(context), now);
    inCall = call;
    if (call && reader == null && now >= retryAt) {
      Thread t = new Thread(this::run, "DanBudsCallCopy");
      t.setDaemon(true);
      reader = t;
      t.start();
    }
    // The call is over but the bud never sent its end record: close the link after 5 s, or the always-on
    // recording would stay paused for the bud.
    if (!call && reader != null && now - callEndedAt > 5_000) {
      android.util.Log.i(TAG, "call over without the bud's end record: closing");
      reader = null;
      BluetoothSocket s = socket;
      if (s != null) { try { s.close(); } catch (Exception ignored) {} }
    }
    // in a call or still attached: look again soon; otherwise rarely
    main.postDelayed(poll, call || reader != null ? 2_000 : 10_000);
  }

  @SuppressLint("MissingPermission")
  private BluetoothDevice findBud() throws Exception {
    BluetoothManager bm = (BluetoothManager) context.getSystemService(Context.BLUETOOTH_SERVICE);
    BluetoothAdapter adapter = bm == null ? null : bm.getAdapter();
    if (adapter == null || !adapter.isEnabled()) return null;
    final BluetoothHeadset[] headset = {null};
    final Object lock = new Object();
    adapter.getProfileProxy(context, new BluetoothProfile.ServiceListener() {
      @Override public void onServiceConnected(int profile, BluetoothProfile proxy) {
        synchronized (lock) { headset[0] = (BluetoothHeadset) proxy; lock.notifyAll(); }
      }
      @Override public void onServiceDisconnected(int profile) {}
    }, BluetoothProfile.HEADSET);
    synchronized (lock) { if (headset[0] == null) lock.wait(2_000); }
    if (headset[0] == null) return null;
    try {
      List<BluetoothDevice> connected = headset[0].getConnectedDevices();
      for (BluetoothDevice d : connected) {
        ParcelUuid[] uuids = d.getUuids();
        if (uuids != null) for (ParcelUuid u : uuids) if (SERVICE.equals(u.getUuid())) return d;
      }
      // the service list may be from before the bud got Dan's firmware: ask the bud again for next time
      for (BluetoothDevice d : connected) {
        String name = d.getName();
        if (name != null && name.toLowerCase().contains("pinebuds")) { d.fetchUuidsWithSdp(); return d; }
      }
      return null;
    } finally {
      adapter.closeProfileProxy(BluetoothProfile.HEADSET, headset[0]);
    }
  }

  @SuppressLint("MissingPermission")
  private void run() {
    Thread me = Thread.currentThread();
    FileOutputStream raw = null;
    Mixer mixer = null;
    try {
      state = "searching";
      BluetoothDevice bud = findBud();
      if (bud == null) { state = "no_service"; return; }
      BluetoothSocket s = bud.createRfcommSocketToServiceRecord(SERVICE);
      socket = s;
      s.connect();
      state = "connected";
      android.util.Log.i(TAG, "connected to " + bud.getName());
      File dir = new File(context.getFilesDir(), "budcall");
      dir.mkdirs();
      raw = new FileOutputStream(new File(dir, System.currentTimeMillis() + ".dcc"));
      mixer = new Mixer();
      DanPhoneLifelog.externalChanged(context, true);
      InputStream in = s.getInputStream();
      Parser parser = new Parser(mixer);
      byte[] buf = new byte[2048];
      while (reader == me) {
        int n = in.read(buf);
        if (n < 0) break;
        raw.write(buf, 0, n);
        bytes += n;
        parser.feed(buf, n);
        if (parser.ended && !inCall) break;   // the bud said the call ended and the phone agrees
      }
    } catch (Exception e) {
      android.util.Log.w(TAG, "stopped: " + e);
      if ("searching".equals(state)) state = "no_service";
    } finally {
      if (mixer != null) mixer.flush();
      if (raw != null) { try { raw.close(); } catch (Exception ignored) {} }
      BluetoothSocket s = socket;
      socket = null;
      if (s != null) { try { s.close(); } catch (Exception ignored) {} }
      if (mixer != null) DanPhoneLifelog.externalChanged(context, false);
      // no Dan earbuds on this call (other earbuds, the phone's own speaker): ask again only every 30 s
      synchronized (this) { retryAt = android.os.SystemClock.elapsedRealtime() + ("no_service".equals(state) ? 30_000 : 2_000); }
      if (!"no_service".equals(state)) state = "idle";
      if (reader == me) reader = null;
      android.util.Log.i(TAG, "closed records=" + records + " bytes=" + bytes);
      main.post(this::check);
    }
  }

  /** Splits the byte stream into records (resynchronising on "DC" if anything is off). */
  private final class Parser {
    private final byte[] acc = new byte[8192];
    private int len;
    private final Mixer mixer;
    private final short[] pcm = new short[1024];
    boolean ended;
    Parser(Mixer m) { mixer = m; }

    void feed(byte[] b, int n) {
      if (len + n > acc.length) len = 0;   // cannot happen with sane records; start over
      System.arraycopy(b, 0, acc, len, n);
      len += n;
      int at = 0;
      while (len - at >= 16) {
        if (acc[at] != 'D' || acc[at + 1] != 'C') { at++; continue; }
        int kind = acc[at + 2] & 255, rateK = acc[at + 3] & 255;
        int nsamp = u16(acc, at + 6);
        if (kind > 3 || nsamp > 1024 || (nsamp & 1) != 0) { at++; continue; }
        int size = 16 + nsamp / 2;
        if (len - at < size) break;
        records++;
        if (kind == 2) { ended = false; mixer.reset(); }
        else if (kind == 3) { ended = true; mixer.flush(); }
        else {
          int pred = (short) u16(acc, at + 8), index = acc[at + 10] & 255;
          int dropped = acc[at + 11] & 255;
          Adpcm.decode(acc, at + 16, nsamp, pred, index, pcm);
          mixer.add(kind, pcm, nsamp, rateK, dropped);
        }
        at += size;
      }
      System.arraycopy(acc, at, acc, 0, len - at);
      len -= at;
    }
  }

  private static int u16(byte[] b, int at) { return (b[at] & 255) | ((b[at + 1] & 255) << 8); }

  static final class Adpcm {
    static final int[] STEP = {
        7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97,
        107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
        876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428,
        4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350,
        22385, 24623, 27086, 29794, 32767};
    static final int[] INDEX = {-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8};

    static void decode(byte[] src, int at, int nsamp, int pred, int index, short[] out) {
      if (index < 0) index = 0; else if (index > 88) index = 88;
      for (int i = 0; i < nsamp; i++) {
        int b = src[at + (i >> 1)] & 255;
        int code = (i & 1) == 0 ? (b & 15) : (b >> 4);
        int step = STEP[index];
        int diff = step >> 3;
        if ((code & 4) != 0) diff += step;
        if ((code & 2) != 0) diff += step >> 1;
        if ((code & 1) != 0) diff += step >> 2;
        pred += (code & 8) != 0 ? -diff : diff;
        if (pred > 32767) pred = 32767; else if (pred < -32768) pred = -32768;
        index += INDEX[code];
        if (index < 0) index = 0; else if (index > 88) index = 88;
        out[i] = (short) pred;
      }
    }
  }

  /**
   * Both voices into one 16 kHz mono track, in 10 ms frames for the recording. The two arrive in step (the bud makes
   * one frame of each per call frame), so they are summed as they come; when one side runs ahead by more than
   * 200 ms the other is taken as silent.
   */
  final class Mixer {
    private final short[][] q = {new short[16000], new short[16000]};
    private final int[] n = {0, 0};
    private final short[] frame = new short[160];

    void reset() { n[0] = n[1] = 0; }

    void add(int kind, short[] pcm, int count, int rateK, int dropped) {
      short[] dst = q[kind];
      // dropped frames on the bud: keep the time with silence (15 ms frames)
      int gap = Math.min(dropped * 240, dst.length / 4);
      for (int i = 0; i < gap && n[kind] < dst.length; i++) dst[n[kind]++] = 0;
      if (rateK == 8) {
        for (int i = 0; i < count && n[kind] + 2 <= dst.length; i++) {
          short next = i + 1 < count ? pcm[i + 1] : pcm[i];
          dst[n[kind]++] = pcm[i];
          dst[n[kind]++] = (short) ((pcm[i] + next) / 2);
        }
      } else {
        for (int i = 0; i < count && n[kind] < dst.length; i++) dst[n[kind]++] = pcm[i];
      }
      drain(false);
    }

    void flush() { drain(true); }

    private void drain(boolean all) {
      while (true) {
        int a = n[0], b = n[1];
        boolean both = a >= 160 && b >= 160;
        boolean ahead = Math.max(a, b) >= 3200;   // one side 200 ms ahead: the other is silent
        boolean tail = all && (a > 0 || b > 0);
        if (!both && !ahead && !tail) return;
        for (int i = 0; i < 160; i++) {
          int s = (i < a ? q[0][i] : 0) + (i < b ? q[1][i] : 0);
          frame[i] = (short) Math.max(-32768, Math.min(32767, s));
        }
        take(0, Math.min(160, a));
        take(1, Math.min(160, b));
        if (inCall) recordingGap.frame(android.os.SystemClock.elapsedRealtime());
        DanPhoneLifelog.offerExternal(context, frame);
      }
    }

    private void take(int k, int count) {
      System.arraycopy(q[k], count, q[k], 0, n[k] - count);
      n[k] -= count;
    }
  }
}
