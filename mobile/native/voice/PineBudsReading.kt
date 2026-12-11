package app.done.dan.voice

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.media.*
import android.os.Build
import android.os.SystemClock
import android.util.Base64
import com.facebook.react.bridge.*
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.UUID

/** Holds the S25's call microphone only while the reading screen is active. No call or playback. */
class PineBudsReading(private val ctx: ReactApplicationContext) :
    ReactContextBaseJavaModule(ctx), LifecycleEventListener {
    override fun getName() = "PineBudsReading"
    override fun getConstants() = mapOf<String, Any>("supported" to (Build.MODEL == "SM-S931Q"))
    init { ctx.addLifecycleEventListener(this) }

    private var worker: Thread? = null
    private var clip: ByteArrayOutputStream? = null
    private var route = ""
    private var failure = ""
    private val rate = 16000

    @ReactMethod @Synchronized fun open(promise: Promise) {
        if (worker != null) { promise.reject("BUSY", "録音を閉じています。少し待ってください。"); return }
        if (Build.MODEL != "SM-S931Q") { promise.reject("DEVICE", "PineBudsをつないだS25で開いてください。"); return }
        failure = ""
        val thread = Thread({ record(promise) }, "PineBudsReading")
        worker = thread
        thread.start()
    }

    private fun record(ready: Promise) {
        val am = ctx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
        var lease: String? = null
        var mic: AudioRecord? = null
        val effects = mutableListOf<android.media.audiofx.AudioEffect>()
        var tookRoute = false
        var opened = false
        try {
            check(ctx.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) { "マイクの使用を許可してください。" }
            lease = try { DanAudioLease.acquire("draft") } catch (_: IllegalStateException) { error("通話や他の録音が終わってから始めてください。") }
            DanPhoneLifelog.get(ctx).awaitMicrophoneRelease()
            check(am.mode == AudioManager.MODE_NORMAL) { "通話が終わってから始めてください。" }
            val link = DanPhoneLifelog.budsLink(am) ?: error("S25にPineBuds Proをつないでください。")
            check(am.setCommunicationDevice(link)) { "イヤホンの通話用マイクを開けません。" }
            tookRoute = true
            val deadline = SystemClock.elapsedRealtime() + 4500
            fun input() = DanPhoneLifelog.budsInput(am, link)?.takeIf {
                it.address.isNotBlank() && it.address == link.address || it.productName.toString().contains("pinebuds", true)
            }
            var selected = input()
            while (selected == null && SystemClock.elapsedRealtime() < deadline) { Thread.sleep(50); selected = input() }
            val device = selected ?: error("PineBudsのマイクが見つかりません。")
            val buffer = maxOf(8192, AudioRecord.getMinBufferSize(rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT))
            val rec = AudioRecord(MediaRecorder.AudioSource.VOICE_COMMUNICATION, rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, buffer)
            mic = rec
            check(rec.state == AudioRecord.STATE_INITIALIZED && rec.setPreferredDevice(device)) { "イヤホンのマイクが使用中です。" }
            // Match the S25 earbud call's disabled noise suppression and automatic gain.
            android.media.audiofx.NoiseSuppressor.create(rec.audioSessionId)?.let { effects.add(it); it.enabled = false }
            android.media.audiofx.AutomaticGainControl.create(rec.audioSessionId)?.let { effects.add(it); it.enabled = false }
            rec.startRecording()
            fun routed() = rec.routedDevice?.id == device.id && am.communicationDevice?.id == link.id
            while (!routed() && SystemClock.elapsedRealtime() < deadline) Thread.sleep(40)
            check(routed()) { "イヤホンのマイクへの切り替えを確認できません。" }
            val lift = DanQuietSpeechLift(rate)
            val samples = ShortArray(320)
            val floats = ByteBuffer.allocateDirect(samples.size * 4).order(ByteOrder.nativeOrder())
            val pcm = ByteBuffer.allocate(samples.size * 2).order(ByteOrder.LITTLE_ENDIAN)
            var primed = false
            while (!Thread.currentThread().isInterrupted) {
                val count = rec.read(samples, 0, samples.size)
                check(count > 0 && routed() && am.mode != AudioManager.MODE_IN_CALL) { "イヤホンの接続が変わりました。今の文を読み直してください。" }
                if (!primed) {
                    synchronized(this) { route = link.productName.toString() }
                    primed = true
                    opened = true
                    ready.resolve(route)
                }
                for (i in 0 until count) floats.putFloat(i * 4, samples[i].toFloat())
                lift.processFloat(floats, count)
                for (i in 0 until count) pcm.putShort(i * 2, floats.getFloat(i * 4).toInt().coerceIn(-32768,32767).toShort())
                synchronized(this) {
                    clip?.let {
                        if (it.size() + count * 2 > rate * 2 * 20) {
                            failure = "一文が二十秒を超えました。読み直してください。"
                            clip = null
                        } else it.write(pcm.array(), 0, count * 2)
                    }
                }
            }
        } catch (e: Exception) {
            synchronized(this) { failure = e.message ?: "録音が止まりました。" }
            if (!opened) ready.reject("MIC", failure, e)
        } finally {
            if (!opened && Thread.currentThread().isInterrupted) ready.reject("CLOSED", "録音を閉じました。")
            runCatching { mic?.stop() }; effects.forEach { runCatching { it.release() } }; mic?.release()
            if (tookRoute) runCatching { am.clearCommunicationDevice() }
            DanAudioLease.release(lease)
            synchronized(this) { worker = null; clip = null; route = "" }
        }
    }

    @ReactMethod @Synchronized fun begin(promise: Promise) {
        if (route.isEmpty() || worker?.isInterrupted != false) { promise.reject("MIC", failure.ifBlank { "マイクをつなぎ直してください。" }); return }
        failure = ""
        clip = ByteArrayOutputStream()
        promise.resolve(null)
    }
    @ReactMethod @Synchronized fun finish(promise: Promise) {
        val bytes = clip?.toByteArray()
        clip = null
        if (bytes == null || bytes.size < 9600) { promise.reject("SHORT", failure.ifBlank { "もう一度、文を最後まで読んでください。" }); return }
        val result = Arguments.createMap()
        result.putString("capture", UUID.randomUUID().toString())
        result.putString("route", route)
        result.putString("pcm", Base64.encodeToString(bytes, Base64.NO_WRAP))
        promise.resolve(result)
    }
    @ReactMethod @Synchronized fun close() { clip = null; route = ""; worker?.interrupt() }
    override fun onHostResume() {}
    override fun onHostPause() = close()
    override fun onHostDestroy() = close()
    override fun invalidate() { close(); ctx.removeLifecycleEventListener(this); super.invalidate() }
}
