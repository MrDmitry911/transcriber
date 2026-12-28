package ru.transcriber.app

import ai.onnxruntime.OrtEnvironment
import android.content.Context
import androidx.lifecycle.MutableLiveData
import ru.transcriber.core.GigaAm
import ru.transcriber.core.SileroVad
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import kotlin.concurrent.thread

/** Большая часть модели (247 МБ) скачивается один раз, мелкие файлы лежат внутри приложения. */
object ModelStore {
    private const val URL_ENCODER = "https://huggingface.co/istupakov/gigaam-v4-onnx/resolve/" +
        "fd46e027c4be9f94f56d2aa53443aacf7dad340d/v4_rnnt_encoder.int8.onnx"
    private const val SIZE = 246_558_713L
    private const val SHA256 = "3abfdcb3eb0d5577b217c3e5ccb7ce7a758aa3d44e8f4b5e3ebe27d03d39c157"

    sealed interface State {
        data object Missing : State
        data class Loading(val percent: Int) : State
        data class Failed(val why: String) : State
        data object Ready : State
    }

    val state = MutableLiveData<State>()
    @Volatile private var busy = false

    private fun file(c: Context) = File(c.noBackupFilesDir, "gigaam-v4-encoder.onnx")
    fun ready(c: Context) = file(c).length() == SIZE

    fun refresh(c: Context) {
        if (!busy) state.value = if (ready(c)) State.Ready else State.Missing
    }

    fun download(c: Context) {
        if (busy) return
        busy = true
        state.value = State.Loading(0)
        val app = c.applicationContext
        thread(name = "model") {
            val end = try {
                fetch(app)
                Journal.add("модель скачана")
                State.Ready
            } catch (e: Exception) {
                Journal.add("модель не скачалась: $e")
                State.Failed(e.message ?: e.toString())
            }
            busy = false
            state.postValue(end)
        }
    }

    private fun fetch(c: Context) {
        val part = File(file(c).path + ".part")
        check(c.noBackupFilesDir.usableSpace > SIZE - part.length() + 50_000_000) { "мало места: нужно 300 МБ" }
        var tries = 0
        while (part.length() < SIZE) {
            try {
                resume(part)
            } catch (e: java.io.IOException) {
                if (++tries > 5) throw e
                Thread.sleep(2000L * tries)   // связь моргнула: продолжаем с того же места
            }
        }
        val md = MessageDigest.getInstance("SHA-256")
        part.inputStream().use { s -> val b = ByteArray(1 shl 16); while (true) { val n = s.read(b); if (n < 0) break; md.update(b, 0, n) } }
        if (md.digest().joinToString("") { "%02x".format(it) } != SHA256) {
            part.delete()
            error("файл повредился при скачивании, попробуйте ещё раз")
        }
        check(part.renameTo(file(c))) { "не удалось сохранить файл" }
    }

    private fun resume(part: File) {
        val have = part.length()
        val con = URL(URL_ENCODER).openConnection() as HttpURLConnection
        con.connectTimeout = 20_000
        con.readTimeout = 30_000
        if (have > 0) con.setRequestProperty("Range", "bytes=$have-")
        try {
            val code = con.responseCode
            if (code != 200 && code != 206) throw java.io.IOException("сервер ответил $code")
            FileOutputStream(part, code == 206).use { out ->
                var done = if (code == 206) have else 0L
                var shown = -1
                con.inputStream.use { s ->
                    val b = ByteArray(1 shl 16)
                    while (true) {
                        val n = s.read(b)
                        if (n < 0) break
                        out.write(b, 0, n)
                        done += n
                        val p = (done * 100 / SIZE).toInt()
                        if (p != shown) { shown = p; state.postValue(State.Loading(p)) }
                    }
                }
            }
        } finally {
            con.disconnect()
        }
    }

    private fun asset(c: Context, n: String) = c.assets.open(n).use { it.readBytes() }

    fun load(c: Context): GigaAm {
        val t = System.nanoTime()
        val threads = Runtime.getRuntime().availableProcessors().coerceIn(2, 4)
        return GigaAm(
            OrtEnvironment.getEnvironment(), asset(c, "gigaam_v4.onnx"), file(c).path, asset(c, "v4_rnnt_e2e_decoder.int8.onnx"),
            asset(c, "v4_rnnt_e2e_joint.int8.onnx"), String(asset(c, "v4_rnnt_e2e_vocab.txt")), threads,
        ).also { Journal.add("модель загружена за ${(System.nanoTime() - t) / 1_000_000} мс, потоков $threads") }
    }

    fun vad(c: Context) = SileroVad(OrtEnvironment.getEnvironment(), asset(c, "silero_vad.onnx"))
}
