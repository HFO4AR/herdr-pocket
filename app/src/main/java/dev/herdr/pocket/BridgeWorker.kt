package dev.herdr.pocket

import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.OutputStream
import java.util.zip.Inflater

/**
 * Splits the resident bridge's output (`--serve`, see pocket_bridge.py) into frames:
 * `H 1` ready, `A <n>` ping or request n arrived, `D <n> <len> <z>` + body: the answer to n.
 * Anything else is not this protocol and throws.
 */
class BridgeFrames(private val onFrame: (kind: Char, number: Long, body: ByteArray, packed: Boolean) -> Unit) {
    private val head = ByteArrayOutputStream(64)
    private var body: ByteArray? = null
    private var filled = 0
    private var number = 0L
    private var packed = false

    fun feed(data: ByteArray, offset: Int, length: Int) {
        var at = offset; val end = offset + length
        while (at < end) {
            val target = body
            if (target != null) {
                val n = minOf(end - at, target.size - filled)
                System.arraycopy(data, at, target, filled, n); at += n; filled += n
                if (filled == target.size) { body = null; onFrame('D', number, target, packed) }
                continue
            }
            val b = data[at++]
            if (b != '\n'.code.toByte()) { head.write(b.toInt()); check(head.size() <= 80) { "桥接程序回应格式不对" }; continue }
            val words = head.toString("US-ASCII").split(' '); head.reset()
            val numbers = words.drop(1).map { it.toLongOrNull() ?: error("桥接程序回应格式不对") }
            when {
                words[0] == "H" && numbers == listOf(1L) -> onFrame('H', 0, EMPTY, false)
                words[0] == "A" && numbers.size == 1 -> onFrame('A', numbers[0], EMPTY, false)
                words[0] == "D" && numbers.size == 3 && numbers[1] in 1..MAX_BODY && numbers[2] in 0..1 -> {
                    number = numbers[0]; packed = numbers[2] == 1L; filled = 0; body = ByteArray(numbers[1].toInt())
                }
                else -> error("桥接程序回应格式不对")
            }
        }
    }

    companion object {
        private val EMPTY = ByteArray(0)
        /** One answer, packed or not. The bridge's largest are well below. */
        const val MAX_BODY = 2_000_000

        fun unpack(data: ByteArray): ByteArray {
            val inflater = Inflater()
            try {
                inflater.setInput(data)
                val out = ByteArrayOutputStream(data.size * 4); val chunk = ByteArray(16384)
                while (!inflater.finished()) {
                    val n = inflater.inflate(chunk)
                    check(n > 0 || inflater.finished()) { "服务器响应不完整" }
                    out.write(chunk, 0, n)
                    check(out.size() <= MAX_BODY) { "服务器响应过大" }
                }
                return out.toByteArray()
            } finally { inflater.end() }
        }
    }
}

/**
 * The phone's side of one resident bridge process. Knows nothing about SSH: the owner feeds what the
 * process prints into [sink] and hands over its input with [attach].
 *
 * What it keeps from the one-process-per-request transport:
 *  - A request that may change something ([call] with readOnly = false) is written only when the
 *    worker was just heard from, or has answered a ping. Before that point nothing was sent, so the
 *    caller may reconnect and send it ([Gone.sent] = false). Once written it is never written again.
 *  - A link that has gone silent is noticed after [ackMs], not after the whole wait: the worker
 *    acknowledges every request on arrival. Other traffic counts as a sign of life, so a big answer
 *    on a slow network is not mistaken for a dead link.
 */
class BridgeWorker(private val ackMs: Long = 8_000, private val freshMs: Long = 3_000) {
    /** The worker cannot answer. [sent]: the request may have reached it. [silent]: the link itself looks dead. */
    class Gone(val sent: Boolean, val silent: Boolean) : Exception(if (silent) "电脑没有回应" else "桥接程序已退出")

    private class Slot { var acked = false; var body: ByteArray? = null; var packed = false }

    private val lock = Object()
    private val slots = HashMap<Long, Slot>() // guarded by lock
    private var next = 0L // guarded by lock
    private var heard = 0L // guarded by lock
    private var ready = false // guarded by lock
    private var dead = false // guarded by lock
    private var lost = false // guarded by lock: it ended because the link went silent
    private var out: OutputStream? = null
    private val writing = Any()

    private val frames = BridgeFrames { kind, number, body, packed ->
        if (kind == 'H') ready = true
        else slots[number]?.let { slot -> slot.acked = true; if (kind == 'D') { slot.body = body; slot.packed = packed } }
    }

    /** Receives the process's stdout on the SSH thread; closing it means the process or the link is gone. */
    val sink: OutputStream = object : OutputStream() {
        override fun write(b: Int) = write(byteArrayOf(b.toByte()), 0, 1)
        override fun write(b: ByteArray, off: Int, len: Int) {
            synchronized(lock) {
                heard = now()
                try { if (!dead) frames.feed(b, off, len) } catch (_: IllegalStateException) { dead = true }
                lock.notifyAll()
            }
        }
        override fun close() = die()
    }

    fun attach(input: OutputStream) { out = input }
    fun die() = synchronized(lock) { dead = true; lock.notifyAll() }
    val usable: Boolean get() = synchronized(lock) { ready && !dead }

    fun awaitReady(ms: Long): Boolean = synchronized(lock) {
        val deadline = now() + ms
        while (!ready && !dead && now() < deadline) lock.wait(maxOf(1L, deadline - now()))
        ready && !dead
    }

    /** One request; returns the bridge's JSON. Throws [Gone], or IllegalStateException when no answer came in [waitMs]. */
    fun call(request: ByteArray, readOnly: Boolean, waitMs: Long): ByteArray {
        val slot = Slot(); val number: Long; val fresh: Boolean
        synchronized(lock) {
            if (!ready || dead) throw Gone(sent = false, silent = false)
            number = ++next; slots[number] = slot
            fresh = now() - heard < freshMs
        }
        try {
            if (!readOnly && !fresh) {
                write("P $number\n".toByteArray(Charsets.US_ASCII), sent = false)
                val asked = now()
                synchronized(lock) {
                    while (!slot.acked) {
                        if (dead) throw Gone(sent = false, silent = lost)
                        val left = maxOf(asked, heard) + ackMs - now()
                        if (left <= 0) { silence(); throw Gone(sent = false, silent = true) }
                        lock.wait(left)
                    }
                    slot.acked = false
                }
            }
            write("Q $number ${request.size}\n".toByteArray(Charsets.US_ASCII) + request, sent = true)
            val asked = now(); val deadline = asked + waitMs
            synchronized(lock) {
                while (slot.body == null) {
                    if (dead) throw Gone(sent = true, silent = lost)
                    val at = now()
                    check(at < deadline) { "等了 ${waitMs / 1000} 秒还没有回应；请求已经发出，结果未知。先刷新看看，别直接重发。" }
                    var left = deadline - at
                    // Only a read can be given up early: it is safe to ask again on a new connection.
                    if (readOnly && !slot.acked) {
                        val quiet = maxOf(asked, heard) + ackMs - at
                        if (quiet <= 0) { silence(); throw Gone(sent = true, silent = true) }
                        left = minOf(left, quiet)
                    }
                    lock.wait(left)
                }
            }
        } finally { synchronized(lock) { slots.remove(number); lock.notifyAll() } }
        val body = slot.body!!
        return if (slot.packed) BridgeFrames.unpack(body) else body
    }

    private fun write(data: ByteArray, sent: Boolean) {
        val stream = out ?: throw Gone(sent = false, silent = false)
        try { synchronized(writing) { stream.write(data); stream.flush() } }
        catch (_: IOException) { die(); throw Gone(sent, silent = false) }
    }

    /** Everything else that waits learns it at once instead of finding out by itself. Called with [lock] held. */
    private fun silence() { dead = true; lost = true; lock.notifyAll() }
    private fun now() = System.nanoTime() / 1_000_000

    companion object {
        /** The bridge reads no more than 64 KiB per request; leave room. Larger ones go their old way and are refused there. */
        const val MAX_REQUEST = 65_000
        /**
         * Requests that change nothing on the computer. Only these are asked again after a silent link.
         * An op that is missing here is treated as one that may change something.
         */
        val READ_ONLY = setOf("hello", "doctor", "account", "sessions", "agents", "status", "read", "panes", "paneRead", "catalog",
            "history", "glance", "native", "commands", "bgOutput", "createInfo", "closeInfo", "dirList", "fileInfo", "tmux", "tmuxRead",
            "tmuxInfo", "herdrHealth", "guardPlan", "ccswitch", "providers", "chSummary", "chApprovals")
        /** Big or long answers keep a channel of their own, so they never hold up the conversation. */
        val OWN_CHANNEL = setOf("image", "fileView", "fileCheck", "stageFile")
    }
}
