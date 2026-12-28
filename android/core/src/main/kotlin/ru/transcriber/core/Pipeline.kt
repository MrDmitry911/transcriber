package ru.transcriber.core

import java.util.ArrayDeque
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

private const val FRAME_SEC = SileroVad.FRAME / SAMPLE_RATE.toDouble()

class Segment(val audio: FloatArray, val start: Double, val end: Double, val final: Boolean)

/** Режет непрерывный звук на фразы по паузам; пока человек говорит, отдаёт черновики. */
class Segmenter(private val vad: SileroVad, private val emit: (Segment) -> Unit) {
    private val pre = ArrayDeque<FloatArray>()
    private val buf = ArrayList<FloatArray>()
    private val rest = FloatArray(SileroVad.FRAME)
    private var restSize = 0
    private var frames = 0L
    private var inSpeech = false
    private var start = 0.0
    private var voiced = 0
    private var silence = 0
    private var sincePartial = 0

    fun push(samples: FloatArray, count: Int = samples.size) {
        var i = 0
        while (i < count) {
            val n = minOf(count - i, SileroVad.FRAME - restSize)
            System.arraycopy(samples, i, rest, restSize, n)
            restSize += n
            i += n
            if (restSize == SileroVad.FRAME) {
                restSize = 0
                frame(rest.copyOf())
            }
        }
    }

    fun flush() {
        if (restSize > 0) {
            val last = rest.copyOf().also { it.fill(0f, restSize) }
            restSize = 0
            frame(last)
        }
        if (inSpeech) finish(frames * FRAME_SEC, false)
    }

    private fun frame(f: FloatArray) {
        frames++
        val end = frames * FRAME_SEC
        val p = vad.prob(f, 0)
        if (!inSpeech) {
            pre.addLast(f)
            if (pre.size > PRE_ROLL) pre.removeFirst()
            if (p >= SPEECH_ON) {
                inSpeech = true
                buf.clear()
                buf.addAll(pre)
                pre.clear()
                start = end - buf.size * FRAME_SEC
                voiced = 1
                silence = 0
                sincePartial = 0
            }
            return
        }
        buf.add(f)
        sincePartial++
        if (p >= SPEECH_OFF) { voiced++; silence = 0 } else silence++
        val length = buf.size * FRAME_SEC
        when {
            silence * FRAME_SEC >= END_SILENCE -> {
                val keep = maxOf(1, buf.size - silence + TAIL)
                while (buf.size > keep) buf.removeAt(buf.size - 1)
                finish(start + buf.size * FRAME_SEC, false)
            }
            (length >= SOFT_MAX && p < SPEECH_OFF) || length >= HARD_MAX -> finish(end, true)
            sincePartial * FRAME_SEC >= PARTIAL_EVERY -> {
                sincePartial = 0
                emit(Segment(join(), start, end, false))
            }
        }
    }

    private fun finish(end: Double, goOn: Boolean) {
        val audio = if (voiced * FRAME_SEC >= MIN_VOICED) join() else FloatArray(0)
        val s = start
        buf.clear()
        voiced = 0
        silence = 0
        sincePartial = 0
        inSpeech = goOn
        start = end
        emit(Segment(audio, s, end, true))
    }

    private fun join(): FloatArray {
        val out = FloatArray(buf.size * SileroVad.FRAME)
        buf.forEachIndexed { i, f -> System.arraycopy(f, 0, out, i * SileroVad.FRAME, SileroVad.FRAME) }
        return out
    }

    private companion object {
        const val SPEECH_ON = 0.5f
        const val SPEECH_OFF = 0.35f
        const val END_SILENCE = 0.6
        const val MIN_VOICED = 0.25
        const val SOFT_MAX = 10.0
        const val HARD_MAX = 15.0
        const val PARTIAL_EVERY = 0.8
        const val PRE_ROLL = 9   // 0,3 с до начала речи
        const val TAIL = 6       // 0,2 с после конца
    }
}

fun formatTime(sec: Double): String {
    val t = maxOf(0, sec.toInt())
    return "%02d:%02d:%02d".format(t / 3600, t % 3600 / 60, t % 60)
}

class Paragraph(val start: Double, var end: Double, val text: StringBuilder)

/** Текст записи: фразы собираются в абзацы, новый абзац — после паузы длиннее [gap] секунд. */
class Transcript(private val gap: Double = 3.0) {
    private val items = ArrayList<Paragraph>()

    @Synchronized
    fun add(start: Double, end: Double, text: String) {
        val last = items.lastOrNull()
        if (last != null && start - last.end <= gap && last.end - last.start < MAX_PARAGRAPH) {
            last.text.append(' ').append(text)
            last.end = end
        } else items.add(Paragraph(start, end, StringBuilder(text)))
    }

    @Synchronized
    fun render(): String = items.joinToString("\n") { "[${formatTime(it.start)}] ${it.text}" }

    @Synchronized
    fun isEmpty() = items.isEmpty()

    private companion object {
        const val MAX_PARAGRAPH = 60.0
    }
}

/**
 * Очередь распознавания. Законченные фразы не теряются никогда; черновики — только если телефон успевает.
 * onText(текст, черновик?) вызывается из потока распознавания.
 */
class Recognizer(
    private val transcript: Transcript,
    private val onText: (partial: String) -> Unit,
    private val onError: (Throwable) -> Unit,
) {
    private val lock = ReentrantLock()
    private val changed = lock.newCondition()
    private val finals = ArrayDeque<Segment>()
    private var partial: Segment? = null
    private var closed = false
    private var model: GigaAm? = null
    private var thread: Thread? = null

    @Volatile var audioSeconds = 0.0; private set
    @Volatile var workSeconds = 0.0; private set

    /** Сколько секунд речи ждёт распознавания. */
    val backlog: Double get() = lock.withLock { finals.sumOf { it.end - it.start } }

    /** Во сколько раз распознавание быстрее речи (по законченным фразам). */
    val speed: Double get() = if (workSeconds > 0) audioSeconds / workSeconds else 0.0

    fun start(load: () -> GigaAm) {
        thread = Thread({
            try {
                model = load()
                loop()
            } catch (e: Throwable) {
                onError(e)
            } finally {
                model?.close()
            }
        }, "asr").also { it.start() }
    }

    fun submit(s: Segment) = lock.withLock {
        if (s.final) {
            partial = null
            finals.addLast(s)
        } else partial = s
        changed.signalAll()
    }

    /** Дождаться распознавания всего, что уже сказано. */
    fun finish() {
        lock.withLock { closed = true; changed.signalAll() }
        thread?.join()
    }

    private fun loop() {
        var partialCost = 0.0
        while (true) {
            var isLast = false
            val seg = lock.withLock {
                while (finals.isEmpty() && partial == null && !closed) changed.await()
                if (finals.isNotEmpty()) finals.pollFirst()
                else if (closed) { isLast = true; null }
                else partial.also { partial = null }
            }
            if (isLast) return
            seg ?: continue
            // медленный телефон: черновики, которые считаются дольше, чем обновляются, только мешают
            if (!seg.final && partialCost > MAX_PARTIAL_COST) { partialCost *= 0.7; continue }
            val t0 = System.nanoTime()
            val text = try {
                if (seg.audio.isEmpty()) "" else model!!.recognize(seg.audio)
            } catch (e: Throwable) {
                onError(e)
                ""
            }
            val dt = (System.nanoTime() - t0) / 1e9
            if (seg.final) {
                if (seg.audio.isNotEmpty()) {
                    audioSeconds += seg.audio.size / SAMPLE_RATE.toDouble()
                    workSeconds += dt
                }
                if (text.isNotEmpty() && !isNoise(text)) transcript.add(seg.start, seg.end, text)
                onText("")
            } else {
                partialCost = dt
                val stale = lock.withLock { finals.isNotEmpty() }
                if (!stale) onText(text)
            }
        }
    }

    private companion object {
        const val MAX_PARTIAL_COST = 0.7
        val FILLERS = setOf("mm", "mmhmm", "mhm", "hmm", "uh", "um", "uhhuh")
        /** На шум и кашель модель иногда отвечает английским междометием. */
        fun isNoise(text: String) = text.lowercase().filter { it.isLetterOrDigit() } in FILLERS
    }
}
