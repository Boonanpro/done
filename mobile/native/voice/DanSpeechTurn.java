package app.done.dan.voice;

import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.FloatBuffer;
import org.webrtc.ExternalAudioProcessingFactory;

/** One phone-owned call. Capture after echo cancellation, and hold only Dan's playout. */
final class DanSpeechTurn {
  interface Classifier { void check(int revision, byte[] pcm); }
  private final Classifier classifier;
  private final short[] history = new short[8 * 16000];
  private int position, size, voiced, quiet, releaseAfter = 260;
  private volatile boolean held, paused, muted;
  private volatile int revision;

  DanSpeechTurn(Classifier classifier) { this.classifier = classifier; }
  boolean waiting() { return held; }
  boolean current(int id) { return !muted && held && revision == id; }
  synchronized void finished(int id, boolean confident) {
    if (confident && current(id)) releaseAfter = 130;
  }
  synchronized void mute(boolean value) {
    muted = value;
    revision++;
    held = paused = false;
    size = voiced = quiet = 0;
  }

  // WebRTC processes one 10 ms block per call, in FloatS16 units.
  synchronized void capture(ByteBuffer buffer, int frames) {
    if (muted || frames < 160) return;
    FloatBuffer samples = buffer.duplicate().order(ByteOrder.nativeOrder()).asFloatBuffer();
    if (samples.remaining() < frames) return;
    double energy = 0;
    for (int i = 0; i < 160; i++) {
      int begin = i * frames / 160, end = (i + 1) * frames / 160;
      float sum = 0;
      for (int j = begin; j < end; j++) sum += samples.get(j);
      short v = (short)Math.max(-32768, Math.min(32767, sum / (end - begin)));
      history[position] = v;
      position = (position + 1) % history.length;
      energy += (double)v * v;
    }
    size = Math.min(history.length, size + 160);
    if (energy / 160 > 196.608 * 196.608) {
      if (++voiced == 4) {
        if (!held || quiet >= 8) revision++;
        held = true;
        paused = false;
        quiet = 0;
        releaseAfter = 260;
      }
      return;
    }
    voiced = 0;
    if (!held) { size = Math.min(size, 1920); return; }
    quiet++;
    paused = quiet >= 8;
    if (quiet == 30) {
      byte[] pcm = new byte[size * 2];
      int first = (position + history.length - size) % history.length;
      for (int i = 0; i < size; i++) {
        short sample = history[(first + i) % history.length];
        pcm[2*i] = (byte)sample;
        pcm[2*i + 1] = (byte)(sample >> 8);
      }
      classifier.check(revision, pcm);
    }
    if (quiet >= releaseAfter) {
      held = paused = false;
      size = quiet = 0;
    }
  }

  /** Only the render audio thread accesses the queue. The microphone stays live while output waits. */
  static final class Playout implements ExternalAudioProcessingFactory.AudioProcessing {
    volatile DanSpeechTurn turn;
    private DanSpeechTurn previous;
    private float[] queue;
    private int head, count, lastRevision, recentSpeech, hangover;
    private boolean capturing;
    public void initialize(int rate, int channels) { reset(rate); }
    public void reset(int rate) { queue = new float[rate * 3]; head = count = recentSpeech = 0; hangover = rate * 80 / 1000; }
    public void process(int bands, int frames, ByteBuffer buffer) {
      DanSpeechTurn t = turn;
      if (t == null || queue == null) { previous = null; return; }
      int id = t.revision;
      if (previous != t || lastRevision != id) {
        previous = t; lastRevision = id; head = count = 0; capturing = false;
      }
      boolean holding = t.held, listen = t.paused;
      FloatBuffer block = buffer.duplicate().order(ByteOrder.nativeOrder()).asFloatBuffer();
      for (int i = 0; i < Math.min(frames, block.remaining()); i++) {
        float sample = block.get(i);
        if (holding) {
          if (listen && recentSpeech == 0 && Math.abs(sample) > 32) capturing = true;
          if (capturing && count < queue.length) append(sample);
          block.put(i, 0);
        } else if (count > 0) {
          float output = queue[head];
          head = (head + 1) % queue.length; count--;
          block.put(i, output);
          if (Math.abs(sample) > 3 || Math.abs(output) > 3) append(sample);
        }
        recentSpeech = Math.abs(sample) > 32 ? hangover : Math.max(0, recentSpeech - 1);
      }
    }
    private void append(float value) {
      queue[(head + count) % queue.length] = value;
      count++;
    }
  }
}
