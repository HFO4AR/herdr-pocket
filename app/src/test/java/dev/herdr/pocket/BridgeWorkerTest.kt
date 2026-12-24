package dev.herdr.pocket

import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.OutputStream
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit
import java.util.zip.Deflater
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

class BridgeWorkerTest {
    /** The computer's side: sees each complete line or request and may answer. */
    private class Fake(val worker: BridgeWorker, val react: Fake.(kind: Char, number: Long, body: String) -> Unit) : OutputStream() {
        val seen = CopyOnWriteArrayList<String>()
        @Volatile var broken = false
        override fun write(b: Int) = write(byteArrayOf(b.toByte()))
        override fun write(data: ByteArray) {
            if (broken) throw IOException("gone")
            val text = String(data, Charsets.UTF_8); val head = text.substringBefore('\n').split(' ')
            val body = text.substringAfter('\n'); seen.add(head[0] + body)
            react(head[0][0], head[1].toLong(), body)
        }
        fun say(text: String) = text.toByteArray().let { worker.sink.write(it, 0, it.size) }
        fun ack(n: Long) = say("A $n\n")
        fun answer(n: Long, json: String) = json.toByteArray().let { say("D $n ${it.size} 0\n$json") }
    }

    private val threads = CopyOnWriteArrayList<Thread>()
    private fun later(ms: Long, action: () -> Unit) { threads.add(Thread { Thread.sleep(ms); action() }.apply { isDaemon = true; start() }) }
    @After fun join() = threads.forEach { it.join(2000) }

    private fun start(ackMs: Long = 300, freshMs: Long = 3000, react: Fake.(Char, Long, String) -> Unit): Pair<BridgeWorker, Fake> {
        val worker = BridgeWorker(ackMs, freshMs); val fake = Fake(worker, react)
        worker.attach(fake); fake.say("H 1\n"); assertTrue(worker.awaitReady(100))
        return worker to fake
    }
    private fun gone(run: () -> Unit): BridgeWorker.Gone = try { run(); throw AssertionError("expected Gone") } catch (e: BridgeWorker.Gone) { e }

    @Test
    fun framesSurviveAnySplitAndRejectOtherText() {
        val body = "{\"a\":\"汉字\\n\"}".toByteArray()
        val stream = "H 1\nA 7\nD 7 ${body.size} 0\n".toByteArray() + body + "A 8\n".toByteArray()
        for (step in 1..stream.size) {
            val got = ArrayList<String>()
            val frames = BridgeFrames { kind, n, data, _ -> got.add("$kind$n${String(data, Charsets.UTF_8)}") }
            var at = 0
            while (at < stream.size) { val n = minOf(step, stream.size - at); frames.feed(stream, at, n); at += n }
            assertEquals(listOf("H0", "A7", "D7" + String(body, Charsets.UTF_8), "A8"), got)
        }
        for (bad in listOf("Traceback (most recent call last):\n", "H 2\n", "A\n", "D 1 0 0\n", "D 1 5 3\n", "D 1 ${BridgeFrames.MAX_BODY + 1} 0\n", "x".repeat(200))) {
            try { BridgeFrames { _, _, _, _ -> }.feed(bad.toByteArray(), 0, bad.length); fail("accepted: ${bad.take(30)}") } catch (_: IllegalStateException) { }
        }
    }

    @Test
    fun packedAnswersAreUnpackedAndBounded() {
        fun pack(data: ByteArray): ByteArray { val d = Deflater(); d.setInput(data); d.finish(); val out = ByteArrayOutputStream(); val b = ByteArray(4096); while (!d.finished()) out.write(b, 0, d.deflate(b)); return out.toByteArray() }
        val text = "一行文字 and more ".repeat(5000)
        val packed = pack(text.toByteArray())
        assertEquals(text, String(BridgeFrames.unpack(packed), Charsets.UTF_8))
        for (bad in listOf(packed.copyOf(packed.size / 2), pack(ByteArray(BridgeFrames.MAX_BODY + 1)))) {
            try { BridgeFrames.unpack(bad); fail("accepted") } catch (_: IllegalStateException) { }
        }
    }

    @Test
    fun answersReachTheirOwnRequestInAnyOrder() {
        val held = ArrayList<Pair<Long, String>>()
        val (worker, _) = start { kind, n, body ->
            if (kind == 'Q') { ack(n); synchronized(held) { held.add(n to body); if (held.size == 3) { val all = held.reversed(); later(5) { all.forEach { answer(it.first, "re:" + it.second) } } } } }
        }
        val got = CopyOnWriteArrayList<String>()
        val callers = listOf("a", "b", "c").map { q -> Thread { got.add(q + "=" + String(worker.call(q.toByteArray(), true, 2000))) }.apply { start() } }
        callers.forEach { it.join(3000) }
        assertEquals(setOf("a=re:a", "b=re:b", "c=re:c"), got.toSet())
    }

    @Test
    fun aMutationIsSentOnlyToAWorkerThatWasJustHeard() {
        val (worker, fake) = start(freshMs = 0) { kind, n, _ -> if (kind == 'P') later(5) { ack(n) } else { ack(n); answer(n, "ok") } }
        assertEquals("ok", String(worker.call("send".toByteArray(), false, 1000)))
        assertEquals(listOf("P", "Qsend"), fake.seen)
        val (fresh, direct) = start { _, n, _ -> ack(n); answer(n, "ok") }
        fresh.call("send".toByteArray(), false, 1000)
        assertEquals("no ping right after a sign of life", listOf("Qsend"), direct.seen)
    }

    @Test
    fun aSilentLinkNeverGetsTheMutation() {
        val (worker, fake) = start(ackMs = 80, freshMs = 0) { _, _, _ -> }
        val e = gone { worker.call("send".toByteArray(), false, 5000) }
        assertFalse(e.sent); assertTrue(e.silent)
        assertEquals("only the ping went out", listOf("P"), fake.seen)
        assertFalse(worker.usable)
        assertFalse(gone { worker.call("x".toByteArray(), true, 100) }.sent)
    }

    @Test
    fun aReadNoticesASilentLinkEarlyButTrafficKeepsItAlive() {
        val (silent, _) = start(ackMs = 80) { _, _, _ -> }
        val started = System.nanoTime(); val e = gone { silent.call("r".toByteArray(), true, 30_000) }
        assertTrue(e.sent && e.silent)
        assertTrue(TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started) < 2000)
        // Another answer trickling in for longer than the limit: the link is slow, not dead.
        val (slow, _) = start(ackMs = 120) { _, n, _ ->
            later(1) { say("D 99 60 0\n"); repeat(6) { Thread.sleep(50); say("0123456789") }; ack(n); answer(n, "ok") }
        }
        assertEquals("ok", String(slow.call("r".toByteArray(), true, 5000)))
    }

    @Test
    fun onceSentAMutationThatLosesItsWorkerIsUnknownNotRetried() {
        val (worker, fake) = start { _, n, _ -> ack(n); later(20) { worker.die() } }
        val e = gone { worker.call("send".toByteArray(), false, 5000) }
        assertTrue(e.sent); assertEquals(listOf("Qsend"), fake.seen)
        val (late, _) = start { _, n, _ -> ack(n) }
        try { late.call("send".toByteArray(), false, 60); fail("no answer must not look like success") }
        catch (x: IllegalStateException) { assertTrue(x.message!!.contains("结果未知")) }
        assertTrue("one slow answer does not end the worker", late.usable)
    }

    @Test
    fun aBrokenPipeBeforeTheRequestIsNotSent() {
        val (worker, fake) = start(freshMs = 0) { _, _, _ -> }
        fake.broken = true
        assertFalse(gone { worker.call("send".toByteArray(), false, 1000) }.sent)
    }

    @Test
    fun aWorkerThatPrintsSomethingElseIsNotReady() {
        val worker = BridgeWorker(); val text = "bash: python3: command not found\n".toByteArray()
        worker.sink.write(text, 0, text.size)
        assertFalse(worker.awaitReady(50))
        val closed = BridgeWorker(); closed.sink.close(); assertFalse(closed.awaitReady(5000))
    }

    @Test
    fun readsAndWritesAreClassified() {
        for (op in listOf("prompt", "key", "answer", "create", "closePane", "exitAgent", "link", "hidden", "tmuxSend", "tmuxNew", "tmuxKill", "chConsole", "stageFile"))
            assertFalse(op, op in BridgeWorker.READ_ONLY)
    }
}
