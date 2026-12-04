package app.hush.android

import android.annotation.SuppressLint
import android.app.Activity
import android.graphics.Bitmap
import android.net.Uri
import android.os.Bundle
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.Toast
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

/**
 * Signs in with the same flow the Mac app uses. The Hush account page ends by
 * sending a one-time code to a loopback callback address; here that last
 * navigation is caught inside the app, so nothing has to listen on a port.
 */
class SignInActivity : Activity() {
    private lateinit var store: TokenStore
    private lateinit var cloudUrl: String
    private val verifier = Protocol.randomToken()
    private val state = Protocol.randomToken()
    @Volatile private var handled = false

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        store = TokenStore(this)
        cloudUrl = store.cloudUrl
        val cloudHost = Uri.parse(cloudUrl).host
        val web = WebView(this)
        web.setBackgroundColor(0xFF09090B.toInt())
        web.settings.javaScriptEnabled = true
        web.settings.domStorageEnabled = true
        CookieManager.getInstance().setAcceptCookie(true)
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val uri = request.url
                if (isCallback(uri)) { finishSignIn(uri); return true }
                // Stay on the Hush Cloud site; nothing else is loaded in this window.
                return !(uri.scheme == "https" && uri.host == cloudHost)
            }

            override fun onPageStarted(view: WebView, url: String, favicon: Bitmap?) {
                val uri = Uri.parse(url)
                if (isCallback(uri)) { view.stopLoading(); finishSignIn(uri) }
            }

            override fun onPageFinished(view: WebView, url: String) {
                // The page says "Mac" because it was written for the Mac app.
                view.evaluateJavascript(
                    "(function(){if(window.__hushPhone)return;window.__hushPhone=1;function f(){var b=document.getElementById('account-desktop');if(b)b.textContent='Connect this phone';" +
                        "var h=document.getElementById('account-heading');if(h&&/Mac/.test(h.textContent))h.textContent='Connect this phone';" +
                        "var s=document.getElementById('account-status');if(s&&/Mac/.test(s.textContent))s.textContent='Allow Hush on this phone to use your account for cloud dictation.';}f();setInterval(f,300);})()",
                    null,
                )
            }
        }
        val frame = FrameLayout(this)
        frame.setBackgroundColor(0xFF09090B.toInt())
        frame.fitsSystemWindows = true
        frame.addView(web, ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        setContentView(frame)
        web.loadUrl(Protocol.signInUrl(cloudUrl, CALLBACK_PORT, state, Protocol.challengeFor(verifier)))
    }

    private fun isCallback(uri: Uri) =
        uri.scheme == "http" && uri.host == "127.0.0.1" && uri.port == CALLBACK_PORT && uri.path == "/callback"

    private fun finishSignIn(uri: Uri) {
        if (handled) return
        handled = true
        val received = uri.getQueryParameter("state") ?: ""
        val code = uri.getQueryParameter("code") ?: ""
        val stateMatches = MessageDigest.isEqual(received.toByteArray(), state.toByteArray())
        if (!stateMatches || !Protocol.isTokenShaped(code)) return fail("This sign-in link is not valid. Start again.")
        Thread {
            try {
                val body = JSONObject().put("code", code).put("verifier", verifier).toString()
                val request = Request.Builder().url("$cloudUrl/account/desktop/exchange")
                    .post(body.toRequestBody("application/json".toMediaType())).build()
                val client = OkHttpClient.Builder().connectTimeout(5, TimeUnit.SECONDS).readTimeout(10, TimeUnit.SECONDS)
                    .followRedirects(false).build()
                client.newCall(request).execute().use { response ->
                    val json = if (response.code == 200) JSONObject(response.body?.string() ?: "{}") else null
                    val token = json?.optString("token")
                    val expiry = json?.optLong("expires_at") ?: 0
                    if (!Protocol.isTokenShaped(token) || expiry <= System.currentTimeMillis() / 1000) {
                        return@Thread fail("Hush Cloud did not complete sign-in. Try again.")
                    }
                    store.save(token!!, expiry)
                }
                runOnUiThread { setResult(RESULT_OK); finish() }
            } catch (_: Exception) {
                fail("Could not reach Hush Cloud. Check your connection and try again.")
            }
        }.start()
    }

    private fun fail(message: String) = runOnUiThread {
        Toast.makeText(this, message, Toast.LENGTH_LONG).show()
        setResult(RESULT_CANCELED); finish()
    }

    private companion object {
        /** Named in the sign-in link because the account page requires a port; nothing listens on it. */
        const val CALLBACK_PORT = 49152
    }
}
