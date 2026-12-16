package app.done.dan.voice

import android.app.Activity
import android.app.AlarmManager
import android.net.Uri
import android.os.SystemClock
import android.provider.Settings
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import androidx.core.app.NotificationCompat

/**
 * After the phone was switched off (the battery ran out, 2026-11-08) or the app was updated, the phone recording
 * (DanPhoneLifelog) stayed stopped until the owner happened to open the app. Android 14+ refuses to start the
 * microphone type of a foreground service from BOOT_COMPLETED, so the receiver cannot simply start recording; it
 * posts 「録音を再開」 instead, and the tap opens [DanLifelogResumeActivity], a see-through screen that starts the
 * recording while it is on screen (which Android allows) and closes itself.
 */
object DanLifelogResume {
  const val NOTIFICATION_ID = 712
  private const val CHANNEL = "dan_lifelog_resume"

  private val health = DanLifelogHealth()

  // A non-waking, inexact alarm survives process loss. Never start a microphone from the receiver.
  @JvmStatic fun schedule(context: Context) {
    val manager = context.getSystemService(AlarmManager::class.java)
    val alarm = PendingIntent.getBroadcast(context, NOTIFICATION_ID,
      Intent(context, DanLifelogCheckReceiver::class.java), PendingIntent.FLAG_IMMUTABLE)
    if (DanPhoneLifelog.isEnabled(context)) {
      val interval = AlarmManager.INTERVAL_FIFTEEN_MINUTES
      manager.setInexactRepeating(AlarmManager.ELAPSED_REALTIME, SystemClock.elapsedRealtime() + interval, interval, alarm)
    } else {
      manager.cancel(alarm)
      Handler(Looper.getMainLooper()).post { check(context.applicationContext) }
    }
  }

  fun check(context: Context) {
    val enabled = DanPhoneLifelog.isEnabled(context)
    val paused = enabled && DanPhoneLifelog.paused(context)
    val permission = enabled && DanPhoneLifelog.permitted(context)
    val action = health.check(SystemClock.elapsedRealtime(), enabled, paused, DanVoiceCallService.pinMode,
      DanVoiceCallService.recordingServiceReady(), permission, DanPhoneLifelog.flowing())
    when (action) {
      DanLifelogHealth.Action.RETRY -> DanPhoneLifelog.get(context).recover()
      DanLifelogHealth.Action.RESUME, DanLifelogHealth.Action.PERMISSION -> show(context, "health check", !permission)
      DanLifelogHealth.Action.CLEAR -> withdraw(context)
      else -> Unit
    }
  }

  @JvmStatic fun offer(context: Context, why: String) {
    if (!DanPhoneLifelog.isEnabled(context) || DanPhoneLifelog.capturing()) return
    if (!DanPhoneLifelog.paused(context)) show(context, why, !DanPhoneLifelog.permitted(context))
  }

  private fun show(context: Context, why: String, permission: Boolean) {
    if (!DanPhoneLifelog.isEnabled(context) || DanPhoneLifelog.paused(context)) return
    val manager = context.getSystemService(NotificationManager::class.java)
    manager.createNotificationChannel(NotificationChannel(CHANNEL, "常時録音の再開", NotificationManager.IMPORTANCE_HIGH))
    if (manager.activeNotifications.any { it.id == NOTIFICATION_ID && it.tag == null &&
        it.notification.extras.getBoolean("needs_mic") == permission }) return
    val target = if (permission) Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + context.packageName))
      else Intent(context, DanLifelogResumeActivity::class.java)
    val open = PendingIntent.getActivity(context, NOTIFICATION_ID,
      target.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_NO_ANIMATION),
      PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
    manager.notify(NOTIFICATION_ID, NotificationCompat.Builder(context, CHANNEL)
      .setSmallIcon(android.R.drawable.ic_btn_speak_now)
      .setContentTitle("常時録音が止まっています")
      .setContentText(if (permission) "設定でマイクの使用を許可してください" else "押すと録音を再開します")
      .addExtras(Bundle().apply { putBoolean("needs_mic", permission) })
      .setOnlyAlertOnce(true)
      .setContentIntent(open)
      .addAction(0, if (permission) "設定を開く" else "録音を再開", open)
      .setAutoCancel(true)
      .setCategory(NotificationCompat.CATEGORY_REMINDER)
      .setPriority(NotificationCompat.PRIORITY_HIGH)
      .build())
    android.util.Log.i("DanPinBle", "phone lifelog: resume offered ($why)")
  }

  /** The recording is running again (from the tap, the app or the switch): the offer is moot. */
  @JvmStatic fun withdraw(context: Context) {
    context.getSystemService(NotificationManager::class.java).cancel(NOTIFICATION_ID)
  }
}

class DanLifelogCheckReceiver : BroadcastReceiver() {
  override fun onReceive(context: Context, intent: Intent) = DanLifelogResume.check(context)
}

/** Phone switched on / app updated: offer the resume when the switch is on. */
class DanLifelogResumeReceiver : BroadcastReceiver() {
  override fun onReceive(context: Context, intent: Intent) {
    when (intent.action) {
      Intent.ACTION_BOOT_COMPLETED, Intent.ACTION_MY_PACKAGE_REPLACED -> {
        DanLifelogResume.schedule(context)
        DanLifelogResume.offer(context, intent.action ?: "")
      }
    }
  }
}

/**
 * The tap on 「録音を再開」. While this screen is shown the app is in the foreground, so the standing service gets the
 * microphone type; the screen stays (see-through) until the microphone is open, at most 3 s, then closes.
 */
class DanLifelogResumeActivity : Activity() {
  private val handler = Handler(Looper.getMainLooper())
  private var started = false
  private var waited = 0

  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    DanLifelogResume.withdraw(this)
  }

  override fun onResume() {
    super.onResume()
    if (started) return
    started = true
    DanPhoneLifelog.resume(this, null)
    handler.post(object : Runnable {
      override fun run() {
        if (DanPhoneLifelog.flowing() || waited >= 3000) { finish(); overridePendingTransition(0, 0); return }
        waited += 100
        handler.postDelayed(this, 100)
      }
    })
  }

  override fun onDestroy() { handler.removeCallbacksAndMessages(null); super.onDestroy() }
}
