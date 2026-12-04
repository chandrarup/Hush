package app.hush.android

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString.Companion.toByteString
import org.json.JSONObject

/**
 * One push-to-talk dictation over /ws/transcribe.
 *
 * The microphone starts before the connection is ready: audio handed to
 * [sendAudio] is queued and sent in order once the server has the start
 * message, so the first words are kept.
 */
class DictationSession(
    private val client: OkHttpClient,
    private val url: String,
    private val token: String,
    private val clientId: String,
    private val listener: Listener,
    private val now: () -> Long = { System.nanoTime() / 1_000_000 },
) {
    interface Listener {
        fun onPartial(text: String)
        fun onFinal(text: String, firstWordsMs: Long?, finalMs: Long?)
        /** No final text arrived. [partial] is what was heard so far; [signInAgain] when the session was refused. */
        fun onIncomplete(message: String, partial: String, signInAgain: Boolean)
    }

    private val lock = Any()
    private val pending = ArrayList<ByteArray>()
    private var pendingBytes = 0
    private var socket: WebSocket? = null
    private var open = false
    private var finishRequested = false
    private var done = false
    private var lastPartial = ""
    private var startedAt = 0L
    private var firstPartialAt: Long? = null
    private var releasedAt: Long? = null

    fun start() {
        startedAt = now()
        val request = Request.Builder().url(url).header("Authorization", "Bearer $token").build()
        socket = client.newWebSocket(request, Handler())
    }

    fun sendAudio(chunk: ByteArray) {
        if (chunk.isEmpty() || chunk.size % 2 != 0) return
        synchronized(lock) {
            if (done || finishRequested) return
            if (open) socket?.send(chunk.toByteString())
            else if (pendingBytes + chunk.size <= MAX_PENDING_BYTES) { pending += chunk; pendingBytes += chunk.size }
        }
    }

    /** Key released: send what is left, then ask for the final text. */
    fun finish() {
        synchronized(lock) {
            if (done || finishRequested) return
            finishRequested = true
            releasedAt = now()
            if (open) socket?.send(Protocol.END_OF_AUDIO)
        }
    }

    fun cancel() {
        synchronized(lock) { if (done) return; done = true }
        socket?.cancel()
    }

    private fun incomplete(message: String, signInAgain: Boolean = false) {
        val partial: String
        synchronized(lock) { if (done) return; done = true; partial = lastPartial }
        socket?.cancel()
        listener.onIncomplete(message, partial, signInAgain)
    }

    private inner class Handler : WebSocketListener() {
        override fun onOpen(webSocket: WebSocket, response: Response) {
            synchronized(lock) {
                if (done) return
                webSocket.send(Protocol.startMessage(clientId))
                for (chunk in pending) webSocket.send(chunk.toByteString())
                pending.clear(); pendingBytes = 0
                open = true
                if (finishRequested) webSocket.send(Protocol.END_OF_AUDIO)
            }
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            val event = try { JSONObject(text) } catch (_: Exception) { return }
            when (event.optString("type")) {
                "partial_transcript", "transcript_ready" -> {
                    val words = event.optString("text").trim()
                    synchronized(lock) {
                        if (done) return
                        if (firstPartialAt == null) firstPartialAt = now()
                        if (words.isNotEmpty()) lastPartial = words
                    }
                    if (words.isNotEmpty()) listener.onPartial(words)
                }
                "final_transcript" -> {
                    val finishedAt = now()
                    val first: Long?; val final: Long?
                    synchronized(lock) {
                        if (done) return
                        done = true
                        first = firstPartialAt?.let { it - startedAt }
                        final = releasedAt?.let { finishedAt - it }
                    }
                    webSocket.close(1000, null)
                    listener.onFinal(event.optString("text").trim(), first, final)
                }
                "error" -> incomplete(event.optString("message").ifBlank { "Hush Cloud could not finish this dictation." })
            }
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            webSocket.close(1000, null)
            if (code == 1008) incomplete(reason.ifBlank { "Sign in again before recording." }, signInAgain = true)
            else incomplete("Incomplete: connection lost")
        }

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
            val refused = response != null && response.code in setOf(401, 403)
            if (refused) incomplete("Your session has ended. Sign in again.", signInAgain = true)
            else if (synchronized(lock) { !open }) incomplete("Could not reach Hush Cloud. Check your connection.")
            else incomplete("Incomplete: connection lost")
        }
    }

    companion object {
        /** About 60 s of 16 kHz 16-bit audio may wait for the connection. */
        const val MAX_PENDING_BYTES = 60 * Protocol.SAMPLE_RATE * 2
    }
}
