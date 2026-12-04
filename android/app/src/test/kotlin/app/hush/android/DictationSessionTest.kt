package app.hush.android

import okhttp3.OkHttpClient
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okio.ByteString
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

class DictationSessionTest {
    private lateinit var server: MockWebServer
    private val client = OkHttpClient()

    @Before fun up() { server = MockWebServer(); server.start() }
    @After fun down() { try { server.shutdown() } catch (_: Exception) {} }

    private class Recorder : DictationSession.Listener {
        val partials = CopyOnWriteArrayList<String>()
        var final: String? = null; var first: Long? = null; var finalMs: Long? = null
        var incomplete: String? = null; var kept: String? = null; var signIn = false
        val ended = CountDownLatch(1)
        override fun onPartial(text: String) { partials += text }
        override fun onFinal(text: String, firstWordsMs: Long?, finalMs: Long?) { final = text; first = firstWordsMs; this.finalMs = finalMs; ended.countDown() }
        override fun onIncomplete(message: String, partial: String, signInAgain: Boolean) { incomplete = message; kept = partial; signIn = signInAgain; ended.countDown() }
    }

    /** A fake cloud that records what it receives and replies like the real one. */
    private open class FakeCloud : WebSocketListener() {
        val texts = CopyOnWriteArrayList<String>()
        val order = CopyOnWriteArrayList<String>()
        var audioBytes = 0
        override fun onOpen(webSocket: WebSocket, response: Response) {}
        override fun onMessage(webSocket: WebSocket, text: String) {
            texts += text; order += "text"
            when (JSONObject(text).getString("type")) {
                "start" -> webSocket.send("{\"type\":\"session_started\",\"session_id\":\"abc\"}")
                "end_of_audio" -> onEnd(webSocket)
            }
        }
        override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
            audioBytes += bytes.size; order += "audio"
            if (audioBytes == bytes.size) webSocket.send("{\"type\":\"partial_transcript\",\"text\":\"schedule a meeting\"}")
        }
        open fun onEnd(webSocket: WebSocket) {
            webSocket.send("{\"type\":\"final_transcript\",\"text\":\"Schedule a meeting at 10:30.\",\"raw\":\"x\"}")
        }
    }

    private fun session(listener: Recorder) = DictationSession(
        client, server.url("/ws/transcribe").toString().replace("http://", "ws://"), "t".repeat(43), "android-test", listener,
    )

    @Test fun audioCapturedBeforeTheConnectionIsSentFirstAndInOrder() {
        val cloud = FakeCloud()
        server.enqueue(MockResponse().withWebSocketUpgrade(cloud))
        val seen = Recorder()
        val s = session(seen)
        // Microphone blocks arrive before start(): they must be queued, not dropped.
        s.sendAudio(ByteArray(3200) { 1 })
        s.sendAudio(ByteArray(3200) { 2 })
        s.start()
        Thread.sleep(300)
        s.sendAudio(ByteArray(3200) { 3 })
        s.finish()
        assertTrue(seen.ended.await(5, TimeUnit.SECONDS))
        assertEquals("Schedule a meeting at 10:30.", seen.final)
        assertEquals(listOf("schedule a meeting"), seen.partials)
        assertEquals(9600, cloud.audioBytes)
        assertEquals(listOf("text", "audio", "audio", "audio", "text"), cloud.order)
        assertEquals("start", JSONObject(cloud.texts[0]).getString("type"))
        assertEquals("end_of_audio", JSONObject(cloud.texts[1]).getString("type"))
        assertNotNull(seen.first); assertNotNull(seen.finalMs)
        assertEquals("Bearer " + "t".repeat(43), server.takeRequest().getHeader("Authorization"))
    }

    @Test fun releaseBeforeTheConnectionStillEndsCleanly() {
        val cloud = FakeCloud()
        server.enqueue(MockResponse().withWebSocketUpgrade(cloud))
        val seen = Recorder()
        val s = session(seen)
        s.sendAudio(ByteArray(3200))
        s.finish()
        s.start()
        assertTrue(seen.ended.await(5, TimeUnit.SECONDS))
        assertEquals("Schedule a meeting at 10:30.", seen.final)
        assertEquals(listOf("text", "audio", "text"), cloud.order)
    }

    @Test fun lostConnectionKeepsThePartialText() {
        val cloud = object : FakeCloud() {
            override fun onEnd(webSocket: WebSocket) { webSocket.cancel() }
        }
        server.enqueue(MockResponse().withWebSocketUpgrade(cloud))
        val seen = Recorder()
        val s = session(seen)
        s.start(); s.sendAudio(ByteArray(3200)); Thread.sleep(300); s.finish()
        assertTrue(seen.ended.await(5, TimeUnit.SECONDS))
        assertNull(seen.final)
        assertEquals("Incomplete: connection lost", seen.incomplete)
        assertEquals("schedule a meeting", seen.kept)
        assertFalse(seen.signIn)
    }

    @Test fun serverErrorIsReportedWithItsMessage() {
        val cloud = object : FakeCloud() {
            override fun onEnd(webSocket: WebSocket) { webSocket.send("{\"type\":\"error\",\"message\":\"This replica is busy. Please retry shortly.\"}") }
        }
        server.enqueue(MockResponse().withWebSocketUpgrade(cloud))
        val seen = Recorder()
        val s = session(seen)
        s.start(); s.sendAudio(ByteArray(3200)); s.finish()
        assertTrue(seen.ended.await(5, TimeUnit.SECONDS))
        assertEquals("This replica is busy. Please retry shortly.", seen.incomplete)
    }

    @Test fun refusedSessionAsksForSignIn() {
        server.enqueue(MockResponse().setResponseCode(403))
        val seen = Recorder()
        val s = session(seen)
        s.start(); s.sendAudio(ByteArray(3200))
        assertTrue(seen.ended.await(5, TimeUnit.SECONDS))
        assertTrue(seen.signIn)
        assertEquals("", seen.kept)
    }

    @Test fun unreachableCloudIsAPlainMessage() {
        server.shutdown()
        val seen = Recorder()
        session(seen).start()
        assertTrue(seen.ended.await(10, TimeUnit.SECONDS))
        assertEquals("Could not reach Hush Cloud. Check your connection.", seen.incomplete)
        assertFalse(seen.signIn)
    }
}
