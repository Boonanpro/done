package app.done.dan.voice;

import java.nio.ByteBuffer;
import java.nio.ByteOrder;

public class DanSpeechTurnTest {
  private static void require(boolean condition, String why) {
    if (!condition) throw new AssertionError(why);
  }
  private static ByteBuffer block(float value) {
    ByteBuffer frame = ByteBuffer.allocateDirect(160 * 4).order(ByteOrder.nativeOrder());
    for (int i = 0; i < 160; i++) frame.putFloat(i * 4, value);
    return frame;
  }
  private static void feed(DanSpeechTurn turn, int frames, float value) {
    ByteBuffer frame = block(value);
    for (int i = 0; i < frames; i++) turn.capture(frame, 160);
  }
  private static float rendered(DanSpeechTurn.Playout output, float value) {
    ByteBuffer frame = block(value);
    output.process(1, 160, frame);
    return frame.getFloat(0);
  }
  public static void main(String[] args) {
    int[] ticket = {-1};
    DanSpeechTurn turn = new DanSpeechTurn((revision, pcm) -> {
      ticket[0] = revision;
      require(pcm.length <= 256000 && pcm.length >= 9600, "bounded PCM");
    });
    DanSpeechTurn.Playout out = new DanSpeechTurn.Playout();
    out.turn = turn;
    out.initialize(16000, 1);
    require(rendered(out, 500) == 500, "idle call can speak");
    feed(turn, 30, 4000);
    feed(turn, 40, 0);
    int prior = ticket[0];
    require(prior >= 0 && turn.waiting(), "request must wait during a pause");
    for (int i = 0; i < 10; i++) rendered(out, 0);
    require(rendered(out, 700) == 0, "early answer must be silent");
    feed(turn, 20, 4000);
    turn.finished(prior, true);
    require(rendered(out, 0) == 0, "discard the interrupted reply");
    feed(turn, 30, 0);
    require(ticket[0] != prior, "the correction has a fresh decision");
    turn.finished(ticket[0], true);
    for (int i = 0; i < 10; i++) rendered(out, 0);
    require(rendered(out, 800) == 0, "hold the first syllable of the valid reply");
    feed(turn, 100, 0);
    require(!turn.waiting() && rendered(out, 0) == 800, "play the complete valid reply after the owner finishes");
    feed(turn, 30, 4000);
    feed(turn, 259, 0);
    require(turn.waiting(), "unavailable decision does not interrupt early");
    feed(turn, 1, 0);
    require(!turn.waiting(), "unavailable decision must not leave the call silent");
    turn.mute(true);
    int beforeMute = ticket[0];
    feed(turn, 50, 4000); feed(turn, 40, 0);
    require(!turn.waiting() && ticket[0] == beforeMute, "a muted microphone is never classified");
    System.out.println("Android: pause, correction, complete audible reply, mute and classifier timeout passed");
  }
}
