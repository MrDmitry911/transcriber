package ru.transcriber.app

import android.app.Application
import android.content.Context
import android.os.Build
import android.util.Log
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

class App : Application() {
    override fun onCreate() {
        super.onCreate()
        Journal.init(this)
        val old = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { t, e ->
            Journal.add("СБОЙ в потоке ${t.name}: ${Log.getStackTraceString(e)}")
            old?.uncaughtException(t, e)
        }
    }
}

/** Журнал для разбора проблем: без содержания записей. */
object Journal {
    lateinit var file: File; private set
    private val stamp = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US)

    fun init(c: Context) {
        file = File(c.filesDir, "log/transcriber-log.txt").apply { parentFile!!.mkdirs() }
        if (file.length() > 300_000) file.writeText(file.readText().takeLast(100_000))
        add("запуск ${BuildConfig.VERSION_NAME}, ${Build.MANUFACTURER} ${Build.MODEL}, Android ${Build.VERSION.RELEASE}")
    }

    @Synchronized fun add(s: String) {
        Log.i("Transcriber", s)
        runCatching { file.appendText("${stamp.format(Date())} $s\n") }
    }
}

object Prefs {
    private fun p(c: Context) = c.getSharedPreferences("settings", Context.MODE_PRIVATE)
    fun keepAudio(c: Context) = p(c).getBoolean("keep_audio", true)
    fun setKeepAudio(c: Context, v: Boolean) = p(c).edit().putBoolean("keep_audio", v).apply()
    fun lastCheck(c: Context) = p(c).getLong("last_check", 0)
    fun setLastCheck(c: Context, v: Long) = p(c).edit().putLong("last_check", v).apply()
}
