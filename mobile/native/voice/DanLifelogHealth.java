package app.done.dan.voice;

/** Main thread. A quiet microphone still supplies frames. No speech segment is required. */
public final class DanLifelogHealth {
  public enum Action { NONE, CLEAR, RETRY, RESUME, PERMISSION }
  private long failedAt = -1, lastRetry = -1;
  private Action notice = Action.NONE;

  public Action check(long now, boolean enabled, boolean paused, boolean service,
                      boolean micType, boolean permission, boolean flowing) {
    if (!enabled || paused || (service && micType && permission && flowing)) {
      failedAt = lastRetry = -1;
      boolean clear = notice != Action.NONE;
      notice = Action.NONE;
      return clear ? Action.CLEAR : Action.NONE;
    }
    if (failedAt < 0) failedAt = now;
    // No service at the independent alarm: Android needs a visible activity to restore the microphone.
    if (!service || now - failedAt >= 90_000) {
      Action needed = permission ? Action.RESUME : Action.PERMISSION;
      if (notice != needed) {
        notice = needed;
        return needed;
      }
    }
    if (service && micType && permission && (lastRetry < 0 || now - lastRetry >= 60_000)) {
      lastRetry = now;
      return Action.RETRY;
    }
    return Action.NONE;
  }
}
