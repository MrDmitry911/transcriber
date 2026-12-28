package ru.transcriber.app

import android.content.ContentValues
import android.content.Context
import android.net.Uri
import android.os.Environment
import android.provider.MediaStore
import org.json.JSONObject
import ru.transcriber.core.SAMPLE_RATE
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.RandomAccessFile
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/** Одна запись: папка с текстом, звуком и описанием. */
class Record(val dir: File) {
    val id: String get() = dir.name
    val textFile = File(dir, "text.txt")
    val audioFile = File(dir, "audio.wav")
    private val metaFile = File(dir, "meta.json")

    var title = "Запись"
    var started = 0L
    var seconds = 0.0
    var finished = false
    var uri: String? = null

    init {
        runCatching { JSONObject(metaFile.readText()) }.getOrNull()?.let {
            title = it.optString("title", title)
            started = it.optLong("started")
            seconds = it.optDouble("seconds", 0.0)
            finished = it.optBoolean("finished")
            uri = it.optString("uri").ifEmpty { null }
        }
    }

    fun save() = writeAtomic(metaFile, JSONObject().put("title", title).put("started", started).put("seconds", seconds)
        .put("finished", finished).put("uri", uri ?: "").toString())

    fun text(): String = runCatching { textFile.readText() }.getOrDefault("")
    fun saveText(s: String) = writeAtomic(textFile, s)

    /** Текст без отметок времени — для копирования и отправки. */
    fun plainText() = text().lineSequence().joinToString("\n\n") { it.replace(STAMP, "") }

    fun fileName(): String = SimpleDateFormat("dd.MM.yy HH.mm", Locale.US).format(Date(started)) + " " +
        title.replace(Regex("[<>:\"/\\\\|?*\\p{Cntrl}]"), " ").trim().take(80) + ".txt"

    companion object {
        private val STAMP = Regex("^\\[\\d\\d:\\d\\d:\\d\\d] ")

        /** Сначала во временный файл, потом подмена: при сбое остаётся прошлая целая версия. */
        fun writeAtomic(f: File, s: String) {
            val tmp = File(f.path + ".tmp")
            FileOutputStream(tmp).use { it.write(s.toByteArray()); it.fd.sync() }
            check(tmp.renameTo(f)) { "не удалось сохранить ${f.name}" }
        }
    }
}

object Store {
    private fun root(c: Context) = File(c.filesDir, "records").apply { mkdirs() }

    fun all(c: Context): List<Record> =
        root(c).listFiles { f -> f.isDirectory }.orEmpty().map { Record(it) }.sortedByDescending { it.started }

    fun get(c: Context, id: String): Record? = File(root(c), File(id).name).takeIf { it.isDirectory }?.let { Record(it) }

    fun create(c: Context): Record {
        val now = System.currentTimeMillis()
        val dir = File(root(c), SimpleDateFormat("yyyyMMdd_HHmmss_SSS", Locale.US).format(Date(now)))
        check(dir.mkdirs()) { "нет места или доступа к памяти" }
        return Record(dir).apply { started = now; save() }
    }

    fun delete(c: Context, r: Record) {
        r.uri?.let { runCatching { c.contentResolver.delete(Uri.parse(it), null, null) } }
        r.dir.deleteRecursively()
    }

    /** Кладёт текст файлом в «Документы/Транскрибатор». */
    fun export(c: Context, r: Record) {
        val text = r.text()
        if (text.isEmpty()) return
        val cr = c.contentResolver
        val bytes = (text + "\n").toByteArray()
        val values = ContentValues().apply { put(MediaStore.MediaColumns.DISPLAY_NAME, r.fileName()) }
        // файл уже выгружен: переписываем его же, копию не создаём
        r.uri?.let { Uri.parse(it) }?.let { old ->
            val written = runCatching { cr.openOutputStream(old, "wt")!!.use { it.write(bytes) } }.isSuccess
            if (written) {
                runCatching { cr.update(old, values, null, null) }.onFailure { Journal.add("имя файла не изменено: $it") }
                return
            }
        }
        val uri = run {
            values.put(MediaStore.MediaColumns.MIME_TYPE, "text/plain")
            values.put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_DOCUMENTS + "/Транскрибатор")
            cr.insert(MediaStore.Files.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY), values)
                ?: error("папка «Документы» недоступна")
        }
        (cr.openOutputStream(uri, "wt") ?: error("файл не открылся")).use { it.write(bytes) }
        r.uri = uri.toString()
        r.save()
    }

    /** Если телефон выключился посреди записи: чиним звук и сохраняем то, что успели распознать. */
    fun recover(c: Context) {
        for (r in all(c)) if (!r.finished) {
            runCatching {
                if (r.audioFile.exists()) {
                    WavWriter.fixHeader(r.audioFile)
                    r.seconds = (r.audioFile.length() - WavWriter.HEADER) / 2.0 / SAMPLE_RATE
                }
                r.finished = true
                r.save()
                export(c, r)
            }.onFailure { Journal.add("восстановление ${r.id}: $it") }
            Journal.add("восстановлена прерванная запись ${r.id}, ${r.seconds.toInt()} с")
        }
    }
}

/** WAV 16 кГц моно. Размер в заголовке обновляется каждые несколько секунд. */
class WavWriter(f: File) : AutoCloseable {
    private val out = RandomAccessFile(f, "rw").apply { setLength(0); write(header(0)) }
    private var bytes = 0L
    private var synced = 0L

    fun write(s: ShortArray, n: Int) {
        val b = ByteBuffer.allocate(n * 2).order(ByteOrder.LITTLE_ENDIAN)
        b.asShortBuffer().put(s, 0, n)
        out.write(b.array())
        bytes += n * 2
        if (bytes - synced > SAMPLE_RATE * 2 * 5) sync()
    }

    private fun sync() {
        synced = bytes
        out.seek(0); out.write(header(bytes)); out.seek(HEADER + bytes)
    }

    override fun close() { sync(); out.close() }

    companion object {
        const val HEADER = 44L
        private fun header(data: Long): ByteArray = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN).apply {
            put("RIFF".toByteArray()); putInt((36 + data).toInt()); put("WAVEfmt ".toByteArray()); putInt(16)
            putShort(1); putShort(1); putInt(SAMPLE_RATE); putInt(SAMPLE_RATE * 2); putShort(2); putShort(16)
            put("data".toByteArray()); putInt(data.toInt())
        }.array()

        fun fixHeader(f: File) = RandomAccessFile(f, "rw").use { it.seek(0); it.write(header(maxOf(0, f.length() - HEADER))) }

        /** Читает звук записи кусками по 0,1 с. */
        fun read(f: File, onChunk: (FloatArray, Int) -> Unit) = FileInputStream(f).buffered(1 shl 16).use { s ->
            s.skip(HEADER)
            val raw = ByteArray(3200)
            while (true) {
                var n = 0
                while (n < raw.size) { val k = s.read(raw, n, raw.size - n); if (k < 0) break; n += k }
                if (n < 2) break
                val b = ByteBuffer.wrap(raw, 0, n).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
                val x = FloatArray(b.remaining()) { b.get(it) / 32768f }
                onChunk(x, x.size)
            }
        }
    }
}
