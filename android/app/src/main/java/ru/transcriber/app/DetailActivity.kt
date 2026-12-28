package ru.transcriber.app

import android.os.Bundle
import android.widget.EditText
import android.widget.FrameLayout
import androidx.appcompat.app.AppCompatActivity
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import ru.transcriber.app.databinding.ActivityDetailBinding
import ru.transcriber.core.formatTime
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

class DetailActivity : AppCompatActivity() {
    private lateinit var ui: ActivityDetailBinding
    private lateinit var rec: Record

    override fun onCreate(b: Bundle?) {
        super.onCreate(b)
        rec = intent.getStringExtra("id")?.let { Store.get(this, it) } ?: return finish()
        ui = ActivityDetailBinding.inflate(layoutInflater)
        setContentView(ui.root)
        ui.root.padForBars()
        ui.toolbar.setNavigationOnClickListener { finish() }
        ui.copy.setOnClickListener { copyText(rec.plainText()) }
        ui.share.setOnClickListener { shareText(rec.plainText()) }
        ui.toolbar.setOnMenuItemClickListener {
            when (it.itemId) {
                R.id.d_rename -> rename()
                R.id.d_audio -> shareFile(rec.audioFile, "audio/wav")
                R.id.d_again -> again()
                R.id.d_delete -> delete()
            }
            true
        }
        Rec.state.observe(this) {
            if (it.id == rec.id) Store.get(this, rec.id)?.let { r -> rec = r }
            show()
        }
    }

    private fun show() {
        val live = Rec.now.takeIf { it.id == rec.id && Rec.busy }
        ui.toolbar.title = rec.title
        val date = SimpleDateFormat("d MMMM yyyy, HH:mm", Locale("ru")).format(Date(rec.started))
        ui.info.text = "$date · ${formatTime(rec.seconds)}" + if (live != null) " · распознаю…" else ""
        val text = live?.text ?: rec.text()
        ui.text.text = text.ifEmpty { if (live != null) "" else "Текста нет. Если звук сохранён, выберите в меню «Распознать заново»." }
        ui.copy.isEnabled = text.isNotEmpty()
        ui.share.isEnabled = text.isNotEmpty()
        ui.toolbar.menu.findItem(R.id.d_audio).isEnabled = rec.audioFile.exists() && live == null
        ui.toolbar.menu.findItem(R.id.d_again).isEnabled = rec.audioFile.exists() && !Rec.busy
        ui.toolbar.menu.findItem(R.id.d_delete).isEnabled = live == null
        ui.toolbar.menu.findItem(R.id.d_rename).isEnabled = live == null
    }

    private fun again() {
        if (!ModelStore.ready(this)) return toast("Сначала скачайте модель на главном экране")
        RecorderService.again(this, rec.id)
    }

    private fun rename() {
        val e = EditText(this).apply { setText(rec.title); selectAll(); setSingleLine() }
        val pad = (20 * resources.displayMetrics.density).toInt()
        MaterialAlertDialogBuilder(this).setTitle("Название")
            .setView(FrameLayout(this).apply { setPadding(pad, pad / 2, pad, 0); addView(e) })
            .setPositiveButton("Сохранить") { _, _ ->
                rec.title = e.text.toString().trim().ifEmpty { "Запись" }
                rec.save()
                runCatching { Store.export(this, rec) }.onFailure { Journal.add("переименование файла: $it") }
                show()
            }.setNegativeButton("Отмена", null).show()
    }

    private fun delete() {
        MaterialAlertDialogBuilder(this).setTitle("Удалить запись?")
            .setMessage("Удалятся текст, звук и файл в папке «Документы». Вернуть их будет нельзя.")
            .setPositiveButton("Удалить") { _, _ -> Store.delete(this, rec); finish() }
            .setNegativeButton("Отмена", null).show()
    }
}
