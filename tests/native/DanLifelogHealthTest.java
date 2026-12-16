import app.done.dan.voice.DanLifelogHealth;
import static app.done.dan.voice.DanLifelogHealth.Action.*;

class DanLifelogHealthTest {
  static void expect(Object actual, Object expected) {
    if (actual != expected) throw new AssertionError(actual + " expected " + expected);
  }
  public static void main(String[] args) {
    DanLifelogHealth health = new DanLifelogHealth();
    // Quiet room, then no frames, then automatic recovery.
    expect(health.check(0,true,false,true,true,true,true), NONE);
    expect(health.check(30000,true,false,true,true,true,false), RETRY);
    expect(health.check(60000,true,false,true,true,true,true), NONE);
    expect(health.check(120000,true,false,true,true,true,true), NONE);
    // Restarted without microphone access. No repeated notice. Call and owner's switch take priority.
    expect(health.check(150000,true,false,true,false,true,false), NONE);
    expect(health.check(240000,true,false,true,false,true,false), RESUME);
    expect(health.check(270000,true,false,true,false,true,false), NONE);
    expect(health.check(300000,true,true,true,false,true,false), CLEAR);
    expect(health.check(480000,true,true,true,true,true,false), NONE);
    expect(health.check(600000,false,false,false,false,false,false), NONE);
    expect(health.check(900000,true,false,false,false,true,false), RESUME);
    expect(health.check(910000,true,false,true,true,true,true), CLEAR);
    // Permission revoked while recording. Wait before notifying and do not try to start.
    expect(health.check(930000,true,false,true,true,false,false), NONE);
    expect(health.check(1020000,true,false,true,true,false,false), PERMISSION);
    expect(health.check(1050000,true,false,true,true,false,false), NONE);
    expect(health.check(1080000,false,false,true,true,false,false), CLEAR);
  }
}
