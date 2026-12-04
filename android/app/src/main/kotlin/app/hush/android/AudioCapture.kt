package app.hush.android

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder

/** Reads the microphone as 16 kHz mono 16-bit blocks of about 50 ms. */
class AudioCapture(private val onChunk: (ByteArray) -> Unit, private val onLevel: (Float) -> Unit) {
    @Volatile private var running = false
    private var thread: Thread? = null

    /** Returns false when the microphone could not be opened. Call only with RECORD_AUDIO granted. */
    @SuppressLint("MissingPermission")
    fun start(): Boolean {
        val minimum = AudioRecord.getMinBufferSize(Protocol.SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        if (minimum <= 0) return false
        val record = try {
            AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, Protocol.SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, maxOf(minimum, Protocol.SAMPLE_RATE))
        } catch (_: Exception) { return false }
        if (record.state != AudioRecord.STATE_INITIALIZED) { record.release(); return false }
        try { record.startRecording() } catch (_: Exception) { record.release(); return false }
        running = true
        thread = Thread({
            val block = ShortArray(Protocol.SAMPLE_RATE / 20)
            try {
                while (running) {
                    val read = record.read(block, 0, block.size)
                    if (read <= 0) continue
                    onChunk(Protocol.pcm16le(block, read))
                    onLevel(Protocol.level(block, read))
                }
            } finally {
                try { record.stop() } catch (_: Exception) {}
                record.release()
            }
        }, "hush-microphone").also { it.start() }
        return true
    }

    /** Stops after the block being read, so the last word is not cut. */
    fun stop() {
        running = false
        thread?.join(400)
        thread = null
    }
}
