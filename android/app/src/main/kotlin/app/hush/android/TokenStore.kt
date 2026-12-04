package app.hush.android

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** Keeps the session token encrypted with a key that never leaves the Android Keystore. */
class TokenStore(context: Context) {
    private val prefs = context.getSharedPreferences("hush", Context.MODE_PRIVATE)

    var cloudUrl: String
        get() = prefs.getString("cloud_url", null) ?: Protocol.DEFAULT_CLOUD_URL
        set(value) { prefs.edit().putString("cloud_url", value).apply() }

    val expiresAt: Long get() = prefs.getLong("expires_at", 0)

    /** The token, or null when there is none or it has less than [minimumSeconds] left. */
    fun token(minimumSeconds: Long = 0): String? {
        if (expiresAt - System.currentTimeMillis() / 1000 < minimumSeconds) return null
        val blob = prefs.getString("session", null) ?: return null
        return try {
            val raw = Base64.decode(blob, Base64.NO_WRAP)
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, raw, 0, 12))
            String(cipher.doFinal(raw, 12, raw.size - 12), Charsets.US_ASCII).takeIf(Protocol::isTokenShaped)
        } catch (_: Exception) { null }
    }

    fun save(token: String, expiresAt: Long) {
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key())
        val blob = cipher.iv + cipher.doFinal(token.toByteArray(Charsets.US_ASCII))
        prefs.edit().putString("session", Base64.encodeToString(blob, Base64.NO_WRAP)).putLong("expires_at", expiresAt).apply()
    }

    fun clear() { prefs.edit().remove("session").remove("expires_at").apply() }

    private fun key(): SecretKey {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (store.getKey(ALIAS, null) as? SecretKey)?.let { return it }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(
            KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256).build()
        )
        return generator.generateKey()
    }

    private companion object { const val ALIAS = "hush-session" }
}
