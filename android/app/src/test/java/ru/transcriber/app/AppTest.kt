package ru.transcriber.app

import android.app.Application
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.Canvas
import android.os.Looper
import android.view.View
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.*
import org.junit.Assume.assumeTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import java.io.File
import java.nio.file.Files

/** Телефона нет, поэтому экраны и служба проверяются в Robolectric. -Dshots=<папка> сохраняет снимки экранов. */
@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [31, 35], qualifiers = "ru-w360dp-h780dp-night-xhdpi")
class AppTest {
    private val app: Application = ApplicationProvider.getApplicationContext()

    @Before fun clean() { Rec.update { Rec.State() }; idle() }

    private fun idle() = shadowOf(Looper.getMainLooper()).idle()

    private fun shot(v: View, name: String) {
        val dir = System.getProperty("shots") ?: return
        val b = Bitmap.createBitmap(720, 1560, Bitmap.Config.ARGB_8888)
        v.measure(View.MeasureSpec.makeMeasureSpec(720, View.MeasureSpec.EXACTLY), View.MeasureSpec.makeMeasureSpec(1560, View.MeasureSpec.EXACTLY))
        v.layout(0, 0, 720, 1560)
        v.draw(Canvas(b))
        File(dir, "$name-${android.os.Build.VERSION.SDK_INT}.png").outputStream().use { b.compress(Bitmap.CompressFormat.PNG, 100, it) }
    }

    private fun sample(title: String, text: String) = Store.create(app).apply {
        this.title = title; seconds = 754.0; finished = true; save(); saveText(text)
    }

    @Test fun screens() {
        val r = sample("Идея для сервиса", "[00:00:01] Записать мысль про поиск работы. Надо обсудить с Ильёй.\n[00:00:20] И проверить календарь на 20 число.")
        val main = Robolectric.buildActivity(MainActivity::class.java).setup()
        idle(); shot(main.get().window.decorView, "main")
        val d = Robolectric.buildActivity(DetailActivity::class.java, Intent().putExtra("id", r.id)).setup()
        idle(); shot(d.get().window.decorView, "detail")
        Rec.update { Rec.State(Rec.Phase.RECORDING, "x", "[00:00:01] Так, проверка связи.\n[00:00:09] Записываю мысль на ходу, телефон лежит на столе.", "и продолжаю гово") }
        Rec.meter.value = 14.0 to 55
        val rec = Robolectric.buildActivity(RecordActivity::class.java, Intent().putExtra(RecordActivity.VIEW, true)).setup()
        idle(); shot(rec.get().window.decorView, "record")
        assertEquals("Записать мысль про поиск работы. Надо обсудить с Ильёй.\n\nИ проверить календарь на 20 число.", r.plainText())
    }

    @Test fun quickStartNeedsPermissionThenStarts() {
        val c = Robolectric.buildActivity(RecordActivity::class.java, Intent())
        c.setup(); idle()
        assertNull("без разрешения служба не стартует", shadowOf(app).peekNextStartedService())
        shadowOf(app).grantPermissions(android.Manifest.permission.RECORD_AUDIO)
        c.newIntent(Intent()); c.pause().resume().postResume(); idle()
        assertEquals(RecorderService.START, shadowOf(app).nextStartedService?.action)
    }

    @Test fun recoversInterruptedRecording() {
        val r = Store.create(app)
        WavWriter(r.audioFile).apply { write(ShortArray(16000), 16000) } // «телефон выключился»: файл не закрыт
        r.saveText("[00:00:00] Начало.")
        Store.recover(app)
        val x = Store.get(app, r.id)!!
        assertTrue(x.finished); assertEquals(1.0, x.seconds, 0.01)
        assertEquals("[00:00:00] Начало.", x.text())
    }

    @Test fun updates() {
        val j = """[{"tag_name":"android-v0.10","draft":false,"assets":[{"name":"a.apk","browser_download_url":"u10","digest":"sha256:${"a".repeat(64)}"}]},
            {"tag_name":"android-v0.9","assets":[{"name":"a.apk","browser_download_url":"u9"}]},{"tag_name":"v2.0","assets":[]}]"""
        val r = Updater.parse(j, "0.1")!!
        assertEquals("0.10", r.version); assertEquals("u10", r.url); assertEquals(64, r.sha256!!.length)
        assertNull(Updater.parse(j, "0.10"))
    }

    /** Настоящая служба, настоящая модель: звуковой файл -> текст в записи. */
    @Test @Config(sdk = [35]) fun recognizesThroughService() {
        val enc = System.getProperty("encoder"); val wav = System.getProperty("wav"); assumeTrue(enc != null && wav != null)
        Files.createSymbolicLink(File(app.noBackupFilesDir, "gigaam-v4-encoder.onnx").toPath(), File(enc!!).toPath())
        assertTrue(ModelStore.ready(app))
        val r = Store.create(app)
        File(wav!!).copyTo(r.audioFile); r.seconds = 73.0; r.finished = true; r.save()
        Robolectric.buildService(RecorderService::class.java, RecorderService.intent(app, RecorderService.AGAIN).putExtra("id", r.id)).create().startCommand(0, 1)
        val until = System.currentTimeMillis() + 60_000
        while (Rec.now.phase != Rec.Phase.DONE && System.currentTimeMillis() < until) { Thread.sleep(100); idle() }
        println("ИТОГ: ${Rec.now.note}\n${Store.get(app, r.id)!!.text()}\nЖУРНАЛ:\n${Journal.file.readText()}")
        assertEquals(Rec.Phase.DONE, Rec.now.phase)
        assertTrue("файл должен попасть в Документы: ${Rec.now.note}", Rec.now.note.startsWith("Сохранено ·"))
        val x = Store.get(app, r.id)!!; val uri = x.uri
        x.title = "Новое имя"; Store.export(app, x)
        assertEquals("переименование не создаёт второй файл", uri, x.uri)
        assertTrue(Store.get(app, r.id)!!.text().contains("Найди передачу РБК на телевизоре."))
    }
}
