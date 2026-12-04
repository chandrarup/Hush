package app.hush.android

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class ProtocolTest {
    @Test fun challengeMatchesServerRule() {
        // Checked against the server's desktop_challenge(): base64url(sha256(verifier)) without padding.
        assertEquals("E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM", Protocol.challengeFor("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"))
    }

    @Test fun randomTokensHaveTheServerShape() {
        repeat(50) {
            val token = Protocol.randomToken()
            assertTrue(Protocol.isTokenShaped(token))
            assertTrue(Protocol.isTokenShaped(Protocol.challengeFor(token)))
        }
        assertFalse(Protocol.isTokenShaped("short"))
        assertFalse(Protocol.isTokenShaped(null))
    }

    @Test fun startMessageIsWhatTheServerValidates() {
        val start = JSONObject(Protocol.startMessage("android-test"))
        assertEquals("start", start.getString("type"))
        assertEquals("android-test", start.getString("client_id"))
        assertEquals(16000, start.getInt("sample_rate"))
        assertEquals(1, start.getInt("channels"))
        assertEquals("s16le", start.getString("encoding"))
        assertEquals("light", start.getString("cleanup_level"))
        assertTrue(start.getJSONObject("context").has("app"))
        assertEquals("end_of_audio", JSONObject(Protocol.END_OF_AUDIO).getString("type"))
    }

    @Test fun pcmIsLittleEndian() {
        val bytes = Protocol.pcm16le(shortArrayOf(1, -2, 0x1234, Short.MIN_VALUE))
        assertArrayEquals(byteArrayOf(1, 0, 0xFE.toByte(), 0xFF.toByte(), 0x34, 0x12, 0, 0x80.toByte()), bytes)
        assertEquals(2, Protocol.pcm16le(shortArrayOf(7, 8, 9), 1).size)
    }

    @Test fun levelIsBounded() {
        assertEquals(0f, Protocol.level(ShortArray(160)), 0f)
        assertEquals(1f, Protocol.level(ShortArray(160) { Short.MAX_VALUE }), 0.001f)
        val quiet = Protocol.level(ShortArray(160) { 300 })
        val loud = Protocol.level(ShortArray(160) { 6000 })
        assertTrue(quiet > 0f && quiet < loud && loud < 1f)
    }

    @Test fun cloudUrlRules() {
        assertEquals("https://hush.example.com", Protocol.normalizeCloudUrl(" https://hush.example.com/ "))
        assertNull(Protocol.normalizeCloudUrl("http://hush.example.com"))
        assertNull(Protocol.normalizeCloudUrl("https://user:pw@hush.example.com"))
        assertNull(Protocol.normalizeCloudUrl("https://hush.example.com/path"))
        assertEquals("wss://hush.example.com/ws/transcribe", Protocol.webSocketUrl("https://hush.example.com"))
        assertEquals("https://h.io/account#port=49152&state=s&challenge=c", Protocol.signInUrl("https://h.io", 49152, "s", "c"))
    }

    @Test fun speedLineLeavesOutMissingFigures() {
        assertEquals("First words 0.4 s · Final text 0.3 s after release", Protocol.speedLine(412, 318))
        assertEquals("Final text 1.0 s after release", Protocol.speedLine(null, 1000))
        assertEquals("", Protocol.speedLine(null, null))
    }
}
