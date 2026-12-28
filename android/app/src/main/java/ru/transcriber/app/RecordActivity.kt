package ru.transcriber.app

import android.Manifest
import android.app.KeyguardManager
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.VibrationEffect
import android.os.Vibrator
import android.provider.Settings
import android.text.SpannableStringBuilder
import android.text.style.ForegroundColorSpan
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.isInvisible
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import ru.transcriber.app.databinding.ActivityRecordBinding
import ru.transcriber.core.formatTime

/** Экран записи. Открылся из иконки, шторки или боковой кнопки — запись начинается сразу. */
class RecordActivity : AppCompatActivity() {
    private lateinit var ui: ActivityRecordBinding
    private var wantStart = false
    private var phase: Rec.Phase? = null

    private val ask = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
        if (granted()) wantStart = true else explainPermission()
    }

    override fun onCreate(b: Bundle?) {
        super.onCreate(b)
        ui = ActivityRecordBinding.inflate(layoutInflater)
        setContentView(ui.root)
        ui.root.padForBars()
        if (b == null) consider(intent)
        ui.main.setOnClickListener {
            when {
                Rec.active -> { RecorderService.send(this, RecorderService.STOP); buzz(60) }
                !Rec.busy -> { wantStart = true; tryStart() }
            }
        }
        ui.secondary.setOnClickListener {
            if (Rec.active) RecorderService.send(this, RecorderService.PAUSE)
            else Rec.now.id?.let { id -> Store.get(this, id) }?.let { copyText(it.plainText()) }
        }
        Rec.meter.observe(this) { (sec, lvl) ->
            ui.time.text = formatTime(sec)
            ui.level.setProgressCompat(if (Rec.now.phase == Rec.Phase.RECORDING) lvl else 0, false)
        }
        Rec.state.observe(this, ::show)
    }

    override fun onNewIntent(i: Intent) {
        super.onNewIntent(i)
        setIntent(i)
        consider(i)
    }

    private fun consider(i: Intent) {
        val history = i.flags and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY != 0
        if (!i.getBooleanExtra(VIEW, false) && !history && !Rec.busy) wantStart = true
    }

    override fun onPostResume() {
        super.onPostResume()
        tryStart()   // только когда окно на экране: иначе Android не пустит к микрофону
    }

    private fun granted() = checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    private fun tryStart() {
        if (!wantStart || Rec.busy) return
        wantStart = false
        if (!granted()) {
            val p = mutableListOf(Manifest.permission.RECORD_AUDIO)
            if (Build.VERSION.SDK_INT >= 33) p += Manifest.permission.POST_NOTIFICATIONS
            ask.launch(p.toTypedArray())
            return
        }
        RecorderService.start(this)
        buzz(30)
    }

    private fun explainPermission() {
        MaterialAlertDialogBuilder(this).setTitle("Нужен доступ к микрофону")
            .setMessage("Без него записывать нечего. Откройте разрешения приложения и включите «Микрофон».")
            .setPositiveButton("Открыть") { _, _ ->
                startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", packageName, null)))
            }.setNegativeButton("Отмена") { _, _ -> finish() }.show()
    }

    private fun show(s: Rec.State) {
        val done = s.phase == Rec.Phase.DONE || s.phase == Rec.Phase.IDLE
        ui.main.text = if (done) "Новая запись" else "Стоп"
        ui.main.isEnabled = s.phase != Rec.Phase.FINISHING
        ui.secondary.text = when (s.phase) {
            Rec.Phase.PAUSED -> "Продолжить"
            Rec.Phase.DONE, Rec.Phase.IDLE -> "Копировать"
            else -> "Пауза"
        }
        ui.secondary.isEnabled = s.phase != Rec.Phase.FINISHING && (!done || s.text.isNotEmpty())
        ui.level.isInvisible = done
        ui.status.text = s.note.ifEmpty {
            when (s.phase) {
                Rec.Phase.RECORDING -> if (ModelStore.ready(this)) "Идёт запись" else "Пишется только звук: модель ещё не скачана"
                Rec.Phase.PAUSED -> "Пауза"
                Rec.Phase.FINISHING -> "Дораспознаю текст…"
                else -> ""
            }
        }
        val atEnd = !ui.scroll.canScrollVertically(1)
        val b = SpannableStringBuilder(s.text)
        if (s.partial.isNotEmpty()) {
            if (b.isNotEmpty()) b.append("\n")
            b.append(s.partial, ForegroundColorSpan(getColor(R.color.muted)), 0)
        }
        ui.text.text = b
        if (atEnd) ui.scroll.post { ui.scroll.scrollTo(0, ui.text.height) }
        if (phase != s.phase) {
            phase = s.phase
            window.decorView.keepScreenOn = s.phase == Rec.Phase.RECORDING && !locked()
        }
    }

    private fun locked() = getSystemService(KeyguardManager::class.java).isKeyguardLocked

    @Suppress("DEPRECATION")
    private fun buzz(ms: Long) =
        getSystemService(Vibrator::class.java)?.vibrate(VibrationEffect.createOneShot(ms, VibrationEffect.DEFAULT_AMPLITUDE))

    companion object { const val VIEW = "view" }
}
