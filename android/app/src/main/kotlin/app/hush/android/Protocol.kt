package app.hush.android

import org.json.JSONObject
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64
import kotlin.math.sqrt

/** The pieces of the Hush Cloud protocol that do not need Android. */
object Protocol {
    const val SAMPLE_RATE = 16_000
    /** The server refuses a session with under 150 s left; keep a margin for a long dictation. */
    const val MINIMUM_SESSION_SECONDS = 600L
    const val DEFAULT_CLOUD_URL = "https://hush.34.36.104.111.nip.io"
    private val TOKEN_SHAPE = Regex("^[A-Za-z0-9_-]{43}$")

    fun isTokenShaped(value: String?): Boolean = value != null && TOKEN_SHAPE.matches(value)

    /** 32 random bytes as URL-safe base64 without padding: always 43 characters. */
    fun randomToken(random: SecureRandom = SecureRandom()): String {
        val bytes = ByteArray(32).also(random::nextBytes)
        return Base64.getUrlEncoder().withoutPadding().encodeToString(bytes)
    }

    /** Same rule as the server: base64url(SHA-256(verifier)) without padding. */
    fun challengeFor(verifier: String): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(verifier.toByteArray(Charsets.US_ASCII))
        return Base64.getUrlEncoder().withoutPadding().encodeToString(digest)
    }

    /** Accept only a plain https origin, as the Mac app does. Returns it without a trailing slash. */
    fun normalizeCloudUrl(raw: String): String? {
        val value = raw.trim().trimEnd('/')
        val match = Regex("^https://([A-Za-z0-9.-]+)(:\\d{1,5})?$").matchEntire(value) ?: return null
        return if (match.groupValues[1].isNotEmpty()) value else null
    }

    fun webSocketUrl(cloudUrl: String): String = "wss://" + cloudUrl.removePrefix("https://") + "/ws/transcribe"

    fun signInUrl(cloudUrl: String, port: Int, state: String, challenge: String): String =
        "$cloudUrl/account#port=$port&state=$state&challenge=$challenge"

    fun startMessage(clientId: String): String = JSONObject()
        .put("type", "start")
        .put("client_id", clientId.take(128))
        .put("sample_rate", SAMPLE_RATE)
        .put("channels", 1)
        .put("encoding", "s16le")
        .put("cleanup_level", "light")
        .put("context", JSONObject().put("app", "Hush for Android"))
        .toString()

    const val END_OF_AUDIO = "{\"type\":\"end_of_audio\"}"

    /** 16-bit samples to little-endian bytes, the wire format named "s16le". */
    fun pcm16le(samples: ShortArray, count: Int = samples.size): ByteArray {
        val out = ByteArray(count * 2)
        for (i in 0 until count) {
            val v = samples[i].toInt()
            out[2 * i] = (v and 0xFF).toByte()
            out[2 * i + 1] = ((v shr 8) and 0xFF).toByte()
        }
        return out
    }

    /** Loudness of one block as 0..1, shaped so normal speech fills most of the range. */
    fun level(samples: ShortArray, count: Int = samples.size): Float {
        if (count <= 0) return 0f
        var sum = 0.0
        for (i in 0 until count) { val s = samples[i] / 32768.0; sum += s * s }
        val rms = sqrt(sum / count)
        return (sqrt(rms) * 1.9).coerceIn(0.0, 1.0).toFloat()
    }

    fun speedLine(firstWordsMs: Long?, finalMs: Long?): String {
        val parts = ArrayList<String>()
        if (firstWordsMs != null && firstWordsMs >= 0) parts += "First words ${seconds(firstWordsMs)} s"
        if (finalMs != null && finalMs >= 0) parts += "Final text ${seconds(finalMs)} s after release"
        return parts.joinToString(" · ")
    }

    private fun seconds(ms: Long): String = String.format(java.util.Locale.US, "%.1f", ms / 1000.0)
}
