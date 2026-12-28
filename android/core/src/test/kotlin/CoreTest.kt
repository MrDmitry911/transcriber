import ai.onnxruntime.OrtEnvironment
import org.junit.Assert.assertEquals
import org.junit.Assume.assumeTrue
import org.junit.Test
import ru.transcriber.core.*
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder

/** Запуск: gradle :core:test -Dmodels=<папка> -Dwav=a.wav,b.wav -Dexpect=<файл с эталоном onnx-asr> */
class CoreTest {
    private fun wav(f: File): FloatArray {
        val b = ByteBuffer.wrap(f.readBytes()).order(ByteOrder.LITTLE_ENDIAN)
        var p = 12
        while (String(b.array(), p, 4) != "data") p += 8 + b.getInt(p + 4)
        val n = b.getInt(p + 4) / 2
        return FloatArray(n) { b.getShort(p + 8 + it * 2) / 32768f }
    }

    @Test fun paragraphs() {
        val t = Transcript()
        t.add(0.0, 2.0, "Раз."); t.add(3.0, 4.0, "Два."); t.add(9.0, 10.0, "Три.")
        assertEquals("[00:00:00] Раз. Два.\n[00:00:09] Три.", t.render())
    }

    @Test fun recognition() {
        val dir = System.getProperty("models"); assumeTrue(dir != null)
        val m = File(dir!!)
        val env = OrtEnvironment.getEnvironment()
        val b = { n: String -> File(m, n).readBytes() }
        val load = { GigaAm(env, b("gigaam_v4.onnx"), File(m, "v4_rnnt_encoder.int8.onnx").path,
            b("v4_rnnt_e2e_decoder.int8.onnx"), b("v4_rnnt_e2e_joint.int8.onnx"),
            File(m, "v4_rnnt_e2e_vocab.txt").readText()) }
        System.getProperty("expect")?.let { exp ->   // побайтовое совпадение с эталоном на целых кусках
            load().use { g ->
                File(exp).readLines().forEach { line ->
                    val (file, a, z, text) = line.split("\t", limit = 4)
                    assertEquals(text, g.recognize(wav(File(file)).copyOfRange(a.toInt(), z.toInt())))
                }
                println("совпало с эталоном: ${File(exp).readLines().size}")
            }
        }
        System.getProperty("wav")?.split(",")?.forEach { path ->
            val audio = wav(File(path)); val tr = Transcript(); var partials = 0
            val rec = Recognizer(tr, { if (it.isNotEmpty()) partials++ }, { throw it })
            rec.start(load)
            val seg = Segmenter(SileroVad(env, b("silero_vad.onnx")), rec::submit)
            for (i in audio.indices step 1600) seg.push(audio.copyOfRange(i, minOf(audio.size, i + 1600)))
            seg.flush(); rec.finish()
            println("== $path\n${tr.render()}\nскорость x%.1f, черновиков $partials".format(rec.speed))
        }
    }
}
