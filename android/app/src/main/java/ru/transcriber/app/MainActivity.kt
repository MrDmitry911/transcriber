package ru.transcriber.app

import android.app.StatusBarManager
import android.content.ComponentName
import android.content.Intent
import android.graphics.drawable.Icon
import android.os.Build
import android.os.Bundle
import android.view.ViewGroup
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.isVisible
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import ru.transcriber.app.databinding.ActivityMainBinding
import ru.transcriber.app.databinding.ItemRecordBinding
import ru.transcriber.core.formatTime
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import kotlin.concurrent.thread

class MainActivity : AppCompatActivity() {
    private lateinit var ui: ActivityMainBinding
    private val list = Records { startActivity(Intent(this, DetailActivity::class.java).putExtra("id", it.id)) }
    private var update: Updater.Release? = null
    private var updating = false

    override fun onCreate(b: Bundle?) {
        super.onCreate(b)
        ui = ActivityMainBinding.inflate(layoutInflater)
        setContentView(ui.root)
        ui.root.padForBars()
        ui.list.layoutManager = LinearLayoutManager(this)
        ui.list.adapter = list
        ui.record.setOnClickListener {
            startActivity(Intent(this, RecordActivity::class.java).putExtra(RecordActivity.VIEW, Rec.busy))
        }
        ui.toolbar.setOnMenuItemClickListener {
            when (it.itemId) {
                R.id.m_buttons -> buttons()
                R.id.m_audio -> { it.isChecked = !it.isChecked; Prefs.setKeepAudio(this, it.isChecked) }
                R.id.m_update -> checkUpdate(true)
                R.id.m_log -> shareFile(Journal.file, "text/plain")
            }
            true
        }
        ui.toolbar.menu.findItem(R.id.m_audio).isChecked = Prefs.keepAudio(this)
        ui.toolbar.subtitle = "версия ${BuildConfig.VERSION_NAME}"
        if (!Rec.busy) Store.recover(this)
        ModelStore.refresh(this)
        ModelStore.state.observe(this) { card() }
        Rec.state.observe(this) {
            ui.record.text = if (Rec.busy) "Идёт запись — открыть" else "Записать"
            if (it.phase == Rec.Phase.DONE || it.phase == Rec.Phase.IDLE) refresh()
        }
        if (System.currentTimeMillis() - Prefs.lastCheck(this) > 12 * 3600_000L) checkUpdate(false)
    }

    override fun onResume() {
        super.onResume()
        refresh()
        ModelStore.refresh(this)
    }

    private fun refresh() {
        list.items = Store.all(this)
        ui.empty.isVisible = list.items.isEmpty()
    }

    private fun card() {
        val s = ModelStore.state.value
        val u = update
        ui.card.isVisible = s !is ModelStore.State.Ready || u != null
        ui.cardProgress.isVisible = s is ModelStore.State.Loading || updating
        ui.cardButton.isVisible = s !is ModelStore.State.Loading && !updating
        when (s) {
            is ModelStore.State.Loading -> {
                ui.cardText.text = "Скачиваю модель распознавания: ${s.percent}% из 247 МБ. Не закрывайте приложение."
                ui.cardProgress.setProgressCompat(s.percent, false)
            }
            is ModelStore.State.Failed, ModelStore.State.Missing, null -> {
                ui.cardText.text = if (s is ModelStore.State.Failed) "Модель не скачалась: ${s.why}. Скачанное не пропало, продолжу с того же места."
                else "Чтобы превращать речь в текст, один раз скачайте модель (247 МБ, лучше по Wi-Fi). Дальше интернет не нужен."
                ui.cardButton.text = if (s is ModelStore.State.Failed) "Повторить" else "Скачать"
                ui.cardButton.setOnClickListener { ModelStore.download(this) }
            }
            ModelStore.State.Ready -> if (u != null) {
                ui.cardText.text = if (updating) "Скачиваю версию ${u.version}…" else "Вышла версия ${u.version}"
                ui.cardButton.text = "Обновить"
                ui.cardButton.setOnClickListener { doUpdate(u) }
            }
        }
    }

    private fun checkUpdate(loud: Boolean) {
        thread {
            val r = runCatching { Updater.check() }
            runOnUiThread {
                r.onSuccess {
                    Prefs.setLastCheck(this, System.currentTimeMillis())
                    update = it
                    card()
                    if (loud && it == null) toast("У вас последняя версия")
                }.onFailure {
                    Journal.add("проверка обновлений: $it")
                    if (loud) toast("Не удалось проверить: нет связи с GitHub")
                }
            }
        }
    }

    private fun doUpdate(u: Updater.Release) {
        if (Rec.busy) return toast("Сначала остановите запись")
        updating = true
        card()
        thread {
            val r = runCatching { Updater.download(this, u) { p -> runOnUiThread { ui.cardProgress.setProgressCompat(p, false) } } }
            runOnUiThread {
                updating = false
                card()
                r.onSuccess { Updater.install(this, it) }.onFailure {
                    Journal.add("обновление: $it")
                    toast("Обновление не скачалось: ${it.message}")
                }
            }
        }
    }

    private fun buttons() {
        val d = MaterialAlertDialogBuilder(this).setTitle("Кнопка записи").setMessage(
            "На телефоне появились две иконки: «Транскрибатор» — все записи, «Быстрая запись» — сразу включает запись.\n\n" +
                "Боковая кнопка: Настройки → Дополнительные функции → Боковая кнопка → Двойное нажатие → Открыть приложение → «Быстрая запись».\n\n" +
                "Экран блокировки: удерживайте палец на экране блокировки, нажмите на ярлык внизу и выберите «Быстрая запись».\n\n" +
                "Шторка: опустите её двумя пальцами, нажмите карандаш и перетащите «Быстрая запись» наверх."
        ).setNegativeButton("Понятно", null)
        if (Build.VERSION.SDK_INT >= 33) d.setPositiveButton("Добавить в шторку") { _, _ ->
            getSystemService(StatusBarManager::class.java).requestAddTileService(ComponentName(this, RecordTile::class.java),
                getString(R.string.quick_record), Icon.createWithResource(this, R.drawable.ic_mic), mainExecutor) {}
        }
        d.show()
    }

    class Records(private val open: (Record) -> Unit) : RecyclerView.Adapter<Records.Row>() {
        class Row(val ui: ItemRecordBinding) : RecyclerView.ViewHolder(ui.root)

        var items: List<Record> = emptyList()
            @android.annotation.SuppressLint("NotifyDataSetChanged") set(v) { field = v; notifyDataSetChanged() }
        private val date = SimpleDateFormat("d MMMM, HH:mm", Locale("ru"))

        override fun getItemCount() = items.size
        override fun onCreateViewHolder(p: ViewGroup, t: Int) =
            Row(ItemRecordBinding.inflate(android.view.LayoutInflater.from(p.context), p, false))

        override fun onBindViewHolder(h: Row, i: Int) {
            val r = items[i]
            h.ui.title.text = r.title
            h.ui.info.text = "${date.format(Date(r.started))} · ${formatTime(r.seconds)}"
            h.ui.snippet.text = r.plainText().replace("\n\n", " ").take(200).ifEmpty { "Нет текста" }
            h.ui.root.setOnClickListener { open(r) }
        }
    }
}
