package ru.transcriber.app

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioRecordingConfiguration
import android.media.MediaRecorder
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.lifecycle.MutableLiveData
import ru.transcriber.core.Recognizer
import ru.transcriber.core.SAMPLE_RATE
import ru.transcriber.core.Segmenter
import ru.transcriber.core.Transcript
import java.util.concurrent.LinkedBlockingQueue
import kotlin.concurrent.thread
import kotlin.math.log10
import kotlin.math.sqrt

/** Состояние записи, общее для всех экранов. */
object Rec {
    enum class Phase { IDLE, RECORDING, PAUSED, FINISHING, DONE }

    data class State(
        val phase: Phase = Phase.IDLE,
        val id: String? = null,
        val text: String = "",
        val partial: String = "",
        val note: String = "",
    )

    val state = MutableLiveData(State())
    /** секунды записи и громкость 0..100 */
    val meter = MutableLiveData(0.0 to 0)

    @Volatile var now = State(); private set

    @Synchronized fun update(f: (State) -> State) {
        now = f(now)
        state.postValue(now)
    }

    val active get() = now.phase == Phase.RECORDING || now.phase == Phase.PAUSED
    val busy get() = active || now.phase == Phase.FINISHING
}

class RecorderService : Service() {
    @Volatile private var running = false
    @Volatile private var paused = false
    private var type = ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
    private var wake: PowerManager.WakeLock? = null

    override fun onBind(i: Intent?) = null

    override fun onStartCommand(i: Intent?, flags: Int, startId: Int): Int {
        when (i?.action) {
            START -> begin(null)
            AGAIN -> begin(i.getStringExtra("id"))
            STOP -> if (Rec.active) finishRecording() else if (!Rec.busy) stopSelf()
            PAUSE -> if (Rec.active) {
                paused = !paused
                Rec.update { it.copy(phase = if (paused) Rec.Phase.PAUSED else Rec.Phase.RECORDING) }
                notifyNow()
            }
            else -> if (!Rec.busy) stopSelf()
        }
        return START_NOT_STICKY
    }

    private fun finishRecording() {
        running = false
        Rec.update { it.copy(phase = Rec.Phase.FINISHING, partial = "") }
        notifyNow()
    }

    private fun begin(againId: String?) {
        val fromFile = againId?.let { Store.get(this, it) }
        if (!Rec.busy) type = if (fromFile != null) ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            else ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE   // идущую запись не трогаем
        try {
            ServiceCompat.startForeground(this, NOTE, notification(), type)
        } catch (e: Exception) {
            Journal.add("служба не запустилась: $e")
            Rec.update { Rec.State(note = "Android не дал начать запись. Откройте приложение и нажмите «Записать»") }
            stopSelf()
            return
        }
        if (Rec.busy) return
        val rec = try { fromFile ?: Store.create(this) } catch (e: Exception) {
            Journal.add("запись не создана: $e")
            Rec.update { Rec.State(note = "Не удалось создать запись: ${e.message}") }
            stopSelf()
            return
        }
        running = true
        paused = false
        Rec.meter.value = 0.0 to 0
        Rec.update { Rec.State(if (fromFile != null) Rec.Phase.FINISHING else Rec.Phase.RECORDING, rec.id) }
        notifyNow()
        wake = getSystemService(PowerManager::class.java).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "transcriber:rec")
            .apply { setReferenceCounted(false); acquire() }
        thread(name = "record") {
            try {
                work(rec, fromFile != null)
            } catch (e: Throwable) {
                Journal.add("запись прервана: ${android.util.Log.getStackTraceString(e)}")
                rec.finished = true
                runCatching { rec.save(); Store.export(this, rec) }
                Rec.update { it.copy(phase = Rec.Phase.DONE, partial = "", note = "Ошибка: ${e.message}") }
            } finally {
                wake?.release()
                ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
                stopSelf()
            }
        }
    }

    private fun work(rec: Record, fromFile: Boolean) {
        val transcript = Transcript()
        val hasModel = ModelStore.ready(this)
        var asrError: String? = null
        val asr = Recognizer(transcript, onText = { partial ->
            if (partial.isEmpty() && !fromFile) runCatching { rec.saveText(transcript.render()) }.onFailure { Journal.add("текст не записан: $it") }
            val text = transcript.render()
            Rec.update { it.copy(text = text, partial = partial) }
        }, onError = { e ->
            Journal.add("распознавание: ${android.util.Log.getStackTraceString(e)}")
            asrError = e.message ?: e.toString()
            Rec.update { it.copy(note = "Ошибка распознавания: ${e.message}. Звук пишется дальше") }
        })
        val chunks = LinkedBlockingQueue<FloatArray>()
        val end = FloatArray(0)
        val cutter = if (!hasModel) null else {
            asr.start { ModelStore.load(this) }
            thread(name = "vad") {
                try {
                    ModelStore.vad(this).use { vad ->
                        val seg = Segmenter(vad, asr::submit)
                        while (true) { val x = chunks.take(); if (x === end) break; seg.push(x) }
                        seg.flush()
                    }
                } catch (e: Throwable) {
                    Journal.add("нарезка речи: ${android.util.Log.getStackTraceString(e)}")
                    asrError = e.message ?: e.toString()
                    Rec.update { it.copy(note = "Ошибка распознавания: ${e.message}. Звук пишется дальше") }
                }
            }
        }
        val began = System.nanoTime()
        try {
            if (fromFile) WavWriter.read(rec.audioFile) { x, _ ->
                while (asr.backlog > 60) Thread.sleep(50)
                chunks.add(x)
            } else {
                capture(rec) { if (cutter != null) chunks.add(it) }
            }
        } finally {
            // даже если микрофон отказал посреди записи, уже сказанное дораспознаём и сохраняем
            running = false
            if (Rec.active) finishRecording()
            chunks.add(end)
            cutter?.join()
            if (cutter != null) asr.finish()
        }

        if (!fromFile || !transcript.isEmpty()) rec.saveText(transcript.render())
        rec.finished = true
        rec.save()
        Journal.add("готово: ${rec.seconds.toInt()} с звука, речи ${asr.audioSeconds.toInt()} с, распознавание x%.1f, всего %.0f с"
            .format(asr.speed, (System.nanoTime() - began) / 1e9))
        var note = when {
            !hasModel -> "Сохранён только звук: модель ещё не скачана"
            asrError != null -> "Ошибка распознавания: $asrError. Звук сохранён, отправьте журнал из меню"
            transcript.isEmpty() -> "Речи не слышно"
            else -> "Сохранено · распознаёт в %.0f× быстрее речи".format(asr.speed)
        }
        runCatching { Store.export(this, rec) }.onFailure {
            Journal.add("не выгружено в Документы: $it")
            note = "Сохранено в приложении, но не в «Документы»: ${it.message}"
        }
        if (hasModel && asrError == null && !Prefs.keepAudio(this) && !transcript.isEmpty()) rec.audioFile.delete()
        val text = transcript.render()
        Rec.update { it.copy(phase = Rec.Phase.DONE, text = text, partial = "", note = note) }
    }

    @SuppressLint("MissingPermission")
    private fun capture(rec: Record, onAudio: (FloatArray) -> Unit) {
        check(checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) { "нет доступа к микрофону" }
        val min = AudioRecord.getMinBufferSize(SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val mic = AudioRecord(MediaRecorder.AudioSource.MIC, SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT, maxOf(min, SAMPLE_RATE * 4))
        check(mic.state == AudioRecord.STATE_INITIALIZED) { "микрофон занят или недоступен" }
        // во время звонка Android отдаёт вместо звука тишину — говорим об этом честно
        val watcher = object : AudioManager.AudioRecordingCallback() {
            override fun onRecordingConfigChanged(configs: MutableList<AudioRecordingConfiguration>) {
                val mine = configs.firstOrNull { it.clientAudioSessionId == mic.audioSessionId } ?: return
                val msg = if (mine.isClientSilenced) SILENCED else ""
                if (Rec.now.note != msg && (msg.isNotEmpty() || Rec.now.note == SILENCED)) {
                    if (msg.isNotEmpty()) Journal.add("микрофон отдан другому приложению")
                    Rec.update { it.copy(note = msg) }
                }
            }
        }
        val am = getSystemService(AudioManager::class.java)
        try {
            WavWriter(rec.audioFile).use { wav ->
                mic.startRecording()
                check(mic.recordingState == AudioRecord.RECORDSTATE_RECORDING) { "микрофон не включился" }
                am.registerAudioRecordingCallback(watcher, android.os.Handler(mainLooper))
                val buf = ShortArray(SAMPLE_RATE / 10)
                var total = 0L
                while (running) {
                    val n = mic.read(buf, 0, buf.size)
                    check(n >= 0) { "микрофон отключился ($n)" }
                    if (n == 0 || paused) continue
                    wav.write(buf, n)
                    total += n
                    rec.seconds = total / SAMPLE_RATE.toDouble()
                    var sum = 0.0
                    val x = FloatArray(n) { k -> (buf[k] / 32768f).also { v -> sum += v * v } }
                    onAudio(x)
                    val db = 20 * log10(sqrt(sum / n) + 1e-6)
                    Rec.meter.postValue(rec.seconds to ((db + 60) * 2).toInt().coerceIn(0, 100))
                }
            }
        } finally {
            am.unregisterAudioRecordingCallback(watcher)
            runCatching { mic.stop() }
            mic.release()
        }
    }

    private fun notifyNow() = getSystemService(NotificationManager::class.java).notify(NOTE, notification())

    private fun notification(): Notification {
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel("rec", "Идёт запись", NotificationManager.IMPORTANCE_LOW))
        val open = PendingIntent.getActivity(this, 0,
            Intent(this, RecordActivity::class.java).putExtra(RecordActivity.VIEW, true).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        fun act(a: String, code: Int) = PendingIntent.getService(this, code, intent(this, a), PendingIntent.FLAG_IMMUTABLE)
        val b = NotificationCompat.Builder(this, "rec").setSmallIcon(R.drawable.ic_mic).setOngoing(true).setContentIntent(open)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
        when (Rec.now.phase) {
            Rec.Phase.PAUSED -> b.setContentTitle("Запись на паузе")
            Rec.Phase.FINISHING -> b.setContentTitle("Дораспознаю текст…")
            else -> b.setContentTitle("Идёт запись")
        }
        if (Rec.active) b.addAction(0, "Стоп", act(STOP, 1)).addAction(0, if (paused) "Продолжить" else "Пауза", act(PAUSE, 2))
        return b.build()
    }

    companion object {
        const val START = "start"
        const val STOP = "stop"
        const val PAUSE = "pause"
        const val AGAIN = "again"
        private const val NOTE = 1
        private const val SILENCED = "Микрофон занят другим приложением (звонок?) — сейчас записывается тишина"
        fun intent(c: Context, action: String) = Intent(c, RecorderService::class.java).setAction(action)
        fun send(c: Context, action: String) { c.startService(intent(c, action)) }
        fun start(c: Context) = c.startForegroundService(intent(c, START))
        fun again(c: Context, id: String) = c.startForegroundService(intent(c, AGAIN).putExtra("id", id))
    }
}
