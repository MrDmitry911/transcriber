package ru.transcriber.core

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import java.nio.FloatBuffer
import java.nio.LongBuffer

const val SAMPLE_RATE = 16_000

/** GigaAM-v4 (RNN-T, с пунктуацией): звук 16 кГц -> текст. Порт декодера из onnx-asr. */
class GigaAm(
    private val env: OrtEnvironment,
    preprocessor: ByteArray,
    encoderPath: String,
    decoder: ByteArray,
    joint: ByteArray,
    vocabText: String,
    threads: Int = 4,
) : AutoCloseable {
    private val pre = env.createSession(preprocessor, opts(1))
    private val enc = env.createSession(encoderPath, opts(threads))
    private val dec = env.createSession(decoder, opts(1))
    private val join = env.createSession(joint, opts(1))
    private val vocab: Array<String>
    private val blank: Int

    init {
        val map = HashMap<Int, String>()
        vocabText.lineSequence().filter { it.isNotBlank() }.forEach { line ->
            val i = line.lastIndexOf(' ')
            map[line.substring(i + 1).trim().toInt()] = line.substring(0, i)
        }
        vocab = Array(map.size) { map.getValue(it) }
        blank = vocab.indexOf("<blk>")
        require(blank >= 0) { "в словаре нет <blk>" }
    }

    private fun opts(threads: Int) = OrtSession.SessionOptions().apply {
        setIntraOpNumThreads(threads)
        setInterOpNumThreads(1)
    }

    private fun floats(data: FloatArray, vararg shape: Long) =
        OnnxTensor.createTensor(env, FloatBuffer.wrap(data), shape)

    private fun longs(v: Long, vararg shape: Long) =
        OnnxTensor.createTensor(env, LongBuffer.wrap(longArrayOf(v)), shape)

    fun recognize(audio: FloatArray): String {
        if (audio.size < SAMPLE_RATE / 10) return ""
        val encoded: FloatArray
        val dim: Int
        val stride: Int
        val steps: Int
        floats(audio, 1, audio.size.toLong()).use { w ->
            longs(audio.size.toLong(), 1).use { wl ->
                pre.run(mapOf("waveforms" to w, "waveforms_lens" to wl)).use { f ->
                    enc.run(
                        mapOf(
                            "audio_signal" to f.get("features").get() as OnnxTensor,
                            "length" to f.get("features_lens").get() as OnnxTensor,
                        )
                    ).use { e ->
                        val out = e.get("encoded").get() as OnnxTensor
                        dim = out.info.shape[1].toInt()
                        stride = out.info.shape[2].toInt()
                        encoded = FloatArray(dim * stride).also { out.floatBuffer.get(it) }
                        steps = minOf(stride, (e.get("encoded_len").get() as OnnxTensor).intBuffer.get(0))
                    }
                }
            }
        }
        return decode(encoded, dim, stride, steps)
    }

    private fun decode(encoded: FloatArray, dim: Int, stride: Int, steps: Int): String {
        var h = FloatArray(HIDDEN)
        var c = FloatArray(HIDDEN)
        var last = blank
        var decOut: FloatArray? = null
        var newH = h
        var newC = c
        val frame = FloatArray(dim)
        val text = StringBuilder()
        var t = 0
        var emitted = 0
        while (t < steps) {
            if (decOut == null) {
                longs(last.toLong(), 1, 1).use { x ->
                    floats(h, 1, 1, HIDDEN.toLong()).use { hT ->
                        floats(c, 1, 1, HIDDEN.toLong()).use { cT ->
                            dec.run(mapOf("x" to x, "h.1" to hT, "c.1" to cT)).use { r ->
                                decOut = read(r, "dec")
                                newH = read(r, "h")
                                newC = read(r, "c")
                            }
                        }
                    }
                }
            }
            for (i in 0 until dim) frame[i] = encoded[i * stride + t]
            val token = floats(frame, 1, dim.toLong(), 1).use { eT ->
                floats(decOut!!, 1, HIDDEN.toLong(), 1).use { dT ->
                    join.run(mapOf("enc" to eT, "dec" to dT)).use { argmax(read(it, "joint")) }
                }
            }
            if (token != blank) {
                text.append(vocab[token])
                last = token
                h = newH
                c = newC
                decOut = null
                emitted++
            }
            if (token == blank || emitted == MAX_PER_STEP) {
                t++
                emitted = 0
            }
        }
        return text.toString().replace('\u2581', ' ').trim()
    }

    private fun read(r: OrtSession.Result, name: String): FloatArray {
        val b = (r.get(name).get() as OnnxTensor).floatBuffer
        return FloatArray(b.remaining()).also { b.get(it) }
    }

    private fun argmax(a: FloatArray): Int {
        var best = 0
        for (i in 1 until a.size) if (a[i] > a[best]) best = i
        return best
    }

    override fun close() {
        join.close(); dec.close(); enc.close(); pre.close()
    }

    private companion object {
        const val HIDDEN = 320
        const val MAX_PER_STEP = 10
    }
}

/** Silero VAD v5: вероятность речи в кадре из 512 отсчётов (32 мс). */
class SileroVad(private val env: OrtEnvironment, model: ByteArray) : AutoCloseable {
    private val session = env.createSession(model, OrtSession.SessionOptions().apply {
        setIntraOpNumThreads(1)
        setInterOpNumThreads(1)
    })
    private var state = FloatArray(2 * 128)
    private val input = FloatArray(CONTEXT + FRAME)

    fun reset() {
        state = FloatArray(2 * 128)
        input.fill(0f)
    }

    fun prob(frame: FloatArray, offset: Int): Float {
        System.arraycopy(input, FRAME, input, 0, CONTEXT)
        System.arraycopy(frame, offset, input, CONTEXT, FRAME)
        OnnxTensor.createTensor(env, FloatBuffer.wrap(input), longArrayOf(1, input.size.toLong())).use { x ->
            OnnxTensor.createTensor(env, FloatBuffer.wrap(state), longArrayOf(2, 1, 128)).use { s ->
                OnnxTensor.createTensor(env, LongBuffer.wrap(longArrayOf(SAMPLE_RATE.toLong())), longArrayOf()).use { sr ->
                    session.run(mapOf("input" to x, "state" to s, "sr" to sr)).use { r ->
                        (r.get("stateN").get() as OnnxTensor).floatBuffer.get(state)
                        return (r.get("output").get() as OnnxTensor).floatBuffer.get(0)
                    }
                }
            }
        }
    }

    override fun close() = session.close()

    companion object {
        const val FRAME = 512
        const val CONTEXT = 64
    }
}
