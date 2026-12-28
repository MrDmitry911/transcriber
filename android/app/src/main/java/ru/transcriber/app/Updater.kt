package ru.transcriber.app

import android.content.Context
import android.content.Intent
import androidx.core.content.FileProvider
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest

/** Обновления из ветки android-apk: latest.json и сам APK. Устанавливает система, подпись проверяет она же. */
object Updater {
    private const val API = "https://api.github.com/repos/MrDmitry911/transcriber/contents/latest.json?ref=android-apk"
    private const val FILES = "https://raw.githubusercontent.com/MrDmitry911/transcriber/android-apk/"

    class Release(val version: String, val url: String, val sha256: String)

    fun newer(a: String, b: String): Boolean {
        val x = a.split(".").map { it.toIntOrNull() ?: 0 }
        val y = b.split(".").map { it.toIntOrNull() ?: 0 }
        for (i in 0 until maxOf(x.size, y.size)) {
            val d = x.getOrElse(i) { 0 } - y.getOrElse(i) { 0 }
            if (d != 0) return d > 0
        }
        return false
    }

    fun parse(json: String, current: String): Release? {
        val j = JSONObject(json)
        val v = j.getString("version")
        return if (newer(v, current)) Release(v, FILES + j.getString("file"), j.getString("sha256")) else null
    }

    private fun open(url: String) = (URL(url).openConnection() as HttpURLConnection).apply {
        connectTimeout = 15_000; readTimeout = 30_000
        setRequestProperty("User-Agent", "Transcriber-Android")
        setRequestProperty("Accept", "application/vnd.github.raw, */*")
    }

    fun check(): Release? = parse(open(API).inputStream.use { it.readBytes().decodeToString() }, BuildConfig.VERSION_NAME)

    fun download(c: Context, r: Release, onPercent: (Int) -> Unit): File {
        val f = File(c.cacheDir, "share/transcriber-${r.version}.apk").apply { parentFile!!.mkdirs() }
        val con = open(r.url)
        val size = con.contentLengthLong
        val md = MessageDigest.getInstance("SHA-256")
        con.inputStream.use { s -> f.outputStream().use { out ->
            val b = ByteArray(1 shl 16); var done = 0L
            while (true) {
                val n = s.read(b); if (n < 0) break
                out.write(b, 0, n); md.update(b, 0, n); done += n
                if (size > 0) onPercent((done * 100 / size).toInt())
            }
        } }
        val got = md.digest().joinToString("") { "%02x".format(it) }
        if (got != r.sha256) { f.delete(); error("файл обновления повредился") }
        return f
    }

    fun install(c: Context, f: File) {
        val uri = FileProvider.getUriForFile(c, "${c.packageName}.files", f)
        c.startActivity(Intent(Intent.ACTION_VIEW).setDataAndType(uri, "application/vnd.android.package-archive")
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK))
    }
}
