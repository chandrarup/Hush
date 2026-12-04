package app.hush.android

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.text.InputType
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.WindowManager
import android.view.inputmethod.InputMethodManager
import android.webkit.CookieManager
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.concurrent.TimeUnit

class MainActivity : Activity() {
    private enum class Stage { READY, LISTENING, POLISHING, DONE, INCOMPLETE }

    private val ui = Handler(Looper.getMainLooper())
    private val http = OkHttpClient.Builder().connectTimeout(5, TimeUnit.SECONDS).pingInterval(15, TimeUnit.SECONDS).build()
    private lateinit var store: TokenStore
    private var session: DictationSession? = null
    private var capture: AudioCapture? = null
    private var sessionSerial = 0
    private var lastText = ""
    private var askedForMicrophone = false

    private lateinit var signedOut: View
    private lateinit var signedIn: View
    private lateinit var statusDot: View
    private lateinit var statusText: TextView
    private lateinit var transcript: TextView
    private lateinit var note: TextView
    private lateinit var speed: TextView
    private lateinit var actions: View
    private lateinit var level: LevelLineView
    private lateinit var talk: TextView
    private lateinit var recentTitle: TextView
    private lateinit var recent: LinearLayout
    private lateinit var bubbleState: TextView
    private lateinit var bubbleButton: TextView
    private lateinit var bubbleHelp: TextView

    private fun dp(value: Float) = (value * resources.displayMetrics.density).toInt()
    private fun dp(value: Int) = dp(value.toFloat())

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        store = TokenStore(this)
        setContentView(buildScreen())
        refreshAccount()
    }

    override fun onResume() { super.onResume(); refreshAccount(); refreshBubbleState(); askForMicrophone() }

    override fun onStop() { super.onStop(); askedForMicrophone = false }

    /**
     * The voice keyboard cannot ask for the microphone itself, so the app asks when it is opened
     * signed in without it. Once per visit: the system dialog pauses and resumes this screen.
     */
    private fun askForMicrophone() {
        if (askedForMicrophone || store.token(MINIMUM_SESSION_SECONDS) == null) return
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) return
        askedForMicrophone = true
        requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), 2)
    }

    override fun onPause() {
        super.onPause()
        if (session != null) release()   // Leaving the app ends the recording as if the button was let go.
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        refreshAccount()
    }

    // ── Screen ───────────────────────────────────────────────────────────

    private fun rounded(fill: Int, stroke: Int, radius: Int) = GradientDrawable().apply {
        setColor(fill); setStroke(dp(1), stroke); cornerRadius = dp(radius).toFloat()
    }

    private fun label(text: String, size: Float, color: Int, bold: Boolean = false) = TextView(this).apply {
        this.text = text; textSize = size; setTextColor(color)
        if (bold) typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
    }

    private fun pill(text: String, onClick: () -> Unit) = label(text, 14f, TEXT, true).apply {
        background = rounded(SURFACE_2, HAIRLINE, 12)
        setPadding(dp(16), dp(10), dp(16), dp(10))
        setOnClickListener { onClick() }
        setOnTouchListener { v, e ->
            if (e.action == MotionEvent.ACTION_DOWN) v.animate().scaleX(.97f).scaleY(.97f).setDuration(100).start()
            if (e.action == MotionEvent.ACTION_UP || e.action == MotionEvent.ACTION_CANCEL) v.animate().scaleX(1f).scaleY(1f).setDuration(140).start()
            false
        }
    }

    private fun smallPill(text: String, onClick: () -> Unit) = label(text, 12f, TEXT_SOFT, true).apply {
        background = rounded(SURFACE_2, HAIRLINE, 10)
        setPadding(dp(10), dp(6), dp(10), dp(6))
        setOnClickListener { onClick() }
    }

    /** Shows whether the Hush button (the accessibility service) is switched on. */
    private fun refreshBubbleState() {
        val on = BubbleLogic.isServiceEnabled(
            Settings.Secure.getString(contentResolver, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES), packageName, HushBubbleService::class.java.name,
        )
        bubbleState.text = if (on) "On" else "Off"; bubbleState.setTextColor(if (on) GREEN else MUTED)
        bubbleButton.text = if (on) "Hush button settings" else "Turn on the Hush button"
        bubbleButton.background = if (on) rounded(SURFACE_2, HAIRLINE, 12) else rounded(ACCENT, ACCENT, 12)
        bubbleButton.setTextColor(if (on) TEXT else 0xFF120B26.toInt())
        bubbleHelp.visibility = if (on) View.GONE else View.VISIBLE
    }

    private fun buildScreen(): View {
        val root = FrameLayout(this).apply { setBackgroundColor(BG) }
        root.setOnApplyWindowInsetsListener { v, insets ->
            if (Build.VERSION.SDK_INT >= 30) {
                val bars = insets.getInsets(android.view.WindowInsets.Type.systemBars())
                v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            } else {
                @Suppress("DEPRECATION")
                v.setPadding(insets.systemWindowInsetLeft, insets.systemWindowInsetTop, insets.systemWindowInsetRight, insets.systemWindowInsetBottom)
            }
            insets
        }
        val column = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(dp(20), dp(14), dp(20), dp(18)) }
        root.addView(column, FrameLayout.LayoutParams(MATCH_PARENT, MATCH_PARENT))

        // Top bar: logo, name, status, settings.
        val top = LinearLayout(this).apply { gravity = Gravity.CENTER_VERTICAL }
        val mark = ImageView(this).apply {
            setImageResource(R.drawable.ic_mark); setBackgroundResource(R.drawable.mark_tile); setPadding(dp(6), dp(6), dp(6), dp(6))
        }
        top.addView(mark, LinearLayout.LayoutParams(dp(32), dp(32)))
        top.addView(label("Hush", 19f, TEXT, true).apply { setPadding(dp(10), 0, 0, 0) }, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f))
        statusDot = View(this).apply { background = GradientDrawable().apply { shape = GradientDrawable.OVAL; setColor(MUTED) } }
        top.addView(statusDot, LinearLayout.LayoutParams(dp(8), dp(8)).apply { rightMargin = dp(7) })
        statusText = label("Ready", 13f, MUTED)
        top.addView(statusText, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { rightMargin = dp(14) })
        top.addView(pill("Settings") { openSettings() })
        column.addView(top)

        // Signed-out state.
        signedOut = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER
            addView(label("Dictate anywhere", 26f, TEXT, true).apply { gravity = Gravity.CENTER })
            addView(label("Sign in with your Hush account. Your speech is transcribed by Hush Cloud and the text comes back here.", 15f, MUTED).apply {
                gravity = Gravity.CENTER; setPadding(dp(12), dp(10), dp(12), dp(22)); setLineSpacing(0f, 1.25f)
            })
            addView(label("Sign in", 16f, 0xFF120B26.toInt(), true).apply {
                background = rounded(ACCENT, ACCENT, 14); setPadding(dp(34), dp(13), dp(34), dp(13))
                setOnClickListener { startActivityForResult(Intent(this@MainActivity, SignInActivity::class.java), 1) }
            }, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT))
        }
        column.addView(signedOut, LinearLayout.LayoutParams(MATCH_PARENT, 0, 1f))

        // Signed-in state: the card, recent dictations, the hold-to-talk button.
        val main = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        signedIn = main
        column.addView(main, LinearLayout.LayoutParams(MATCH_PARENT, 0, 1f))

        val scroll = ScrollView(this).apply { isFillViewport = true; overScrollMode = View.OVER_SCROLL_NEVER }
        val content = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        scroll.addView(content)
        main.addView(scroll, LinearLayout.LayoutParams(MATCH_PARENT, 0, 1f).apply { topMargin = dp(18) })

        val card = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; background = rounded(SURFACE, HAIRLINE, 20); setPadding(dp(20), dp(8), dp(20), dp(18))
        }
        level = LevelLineView(this)
        card.addView(level, LinearLayout.LayoutParams(MATCH_PARENT, dp(84)))
        transcript = label(HINT, 22f, MUTED).apply { setLineSpacing(0f, 1.22f); setTextIsSelectable(true) }
        card.addView(transcript)
        note = label("", 13f, AMBER, true).apply { visibility = View.GONE; setPadding(0, dp(10), 0, 0) }
        card.addView(note)
        speed = label("", 13f, MUTED).apply { visibility = View.GONE; setPadding(0, dp(10), 0, 0) }
        card.addView(speed)
        actions = LinearLayout(this).apply {
            visibility = View.GONE; setPadding(0, dp(14), 0, 0)
            addView(pill("Copy") { copy(lastText) })
            addView(pill("Share") { share(lastText) }, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { leftMargin = dp(10) })
        }
        card.addView(actions)
        content.addView(card)

        // Hush in other apps: the floating button is the main way, the Hush keyboard a second option.
        content.addView(LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; background = rounded(SURFACE, HAIRLINE, 14); setPadding(dp(14), dp(12), dp(14), dp(12))
            addView(LinearLayout(this@MainActivity).apply {
                gravity = Gravity.CENTER_VERTICAL
                addView(label("Use Hush in other apps", 13f, MUTED, true), LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f))
                bubbleState = label("Off", 13f, MUTED, true)
                addView(bubbleState)
            })
            addView(label("Keeps your own keyboard. A Hush button appears above it.", 14f, TEXT_SOFT).apply { setPadding(0, dp(6), 0, dp(10)) })
            bubbleButton = label("Turn on the Hush button", 14f, 0xFF120B26.toInt(), true).apply {
                background = rounded(ACCENT, ACCENT, 12); setPadding(dp(16), dp(10), dp(16), dp(10))
                setOnClickListener {
                    try { startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)) } catch (_: Exception) { toast("Open Settings › Accessibility and turn on Hush button.") }
                }
            }
            addView(bubbleButton, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT))
            bubbleHelp = label("In Accessibility, open Hush button (under Downloaded apps) and switch it on. If the switch is greyed out: Settings › Apps › Hush › ⋮ › Allow restricted settings.", 12f, MUTED).apply {
                setPadding(0, dp(8), 0, 0); setLineSpacing(0f, 1.2f)
            }
            addView(bubbleHelp)
            addView(LinearLayout(this@MainActivity).apply {
                gravity = Gravity.CENTER_VERTICAL; setPadding(0, dp(12), 0, 0)
                addView(label("Or the Hush keyboard:", 12f, MUTED))
                addView(smallPill("Turn on") {
                    try { startActivity(Intent(Settings.ACTION_INPUT_METHOD_SETTINGS)) } catch (_: Exception) { toast("Open Settings › System › Keyboard and turn on Hush voice keyboard.") }
                }, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { leftMargin = dp(8) })
                addView(smallPill("Choose") {
                    (getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager).showInputMethodPicker()
                }, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { leftMargin = dp(8) })
            })
        }, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { topMargin = dp(12) })

        recentTitle = label("This session", 12f, MUTED, true).apply {
            letterSpacing = .08f; isAllCaps = true; visibility = View.GONE; setPadding(dp(4), dp(22), 0, dp(8))
        }
        content.addView(recentTitle)
        recent = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        content.addView(recent)

        talk = label("Hold to talk", 17f, 0xFF120B26.toInt(), true).apply {
            gravity = Gravity.CENTER; background = rounded(ACCENT, ACCENT, 22)
            isHapticFeedbackEnabled = true
            setOnTouchListener { v, e ->
                when (e.actionMasked) {
                    MotionEvent.ACTION_DOWN -> { v.animate().scaleX(.97f).scaleY(.97f).setDuration(100).start(); press() }
                    MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> { v.animate().scaleX(1f).scaleY(1f).setDuration(160).start(); release() }
                }
                true
            }
        }
        main.addView(talk, LinearLayout.LayoutParams(MATCH_PARENT, dp(76)).apply { topMargin = dp(14) })
        return root
    }

    private fun refreshAccount() {
        val has = store.token(MINIMUM_SESSION_SECONDS) != null
        signedOut.visibility = if (has) View.GONE else View.VISIBLE
        signedIn.visibility = if (has) View.VISIBLE else View.GONE
        if (!has && store.expiresAt != 0L) Toast.makeText(this, "Your session has ended. Sign in again.", Toast.LENGTH_LONG).show().also { store.clear() }
    }

    private fun show(stage: Stage) {
        val (text, color) = when (stage) {
            Stage.READY -> "Ready" to MUTED
            Stage.LISTENING -> "Listening" to ACCENT
            Stage.POLISHING -> "Polishing" to ACCENT
            Stage.DONE -> "Done" to GREEN
            Stage.INCOMPLETE -> "Incomplete" to AMBER
        }
        statusText.text = text; statusText.setTextColor(color)
        (statusDot.background as GradientDrawable).setColor(color)
        level.active = stage == Stage.LISTENING
        talk.text = when (stage) { Stage.LISTENING -> "Listening… release to finish"; Stage.POLISHING -> "Finishing…"; else -> "Hold to talk" }
        talk.alpha = if (stage == Stage.POLISHING) .55f else 1f
    }

    // ── Dictation ────────────────────────────────────────────────────────

    private fun press() {
        if (session != null) return
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), 2)
            return
        }
        val token = store.token(MINIMUM_SESSION_SECONDS)
        if (token == null) { store.clear(); refreshAccount(); return }

        val serial = ++sessionSerial
        val current = DictationSession(http, Protocol.webSocketUrl(store.cloudUrl), token, "android-${Build.MODEL}".take(64), object : DictationSession.Listener {
            override fun onPartial(text: String) = onUi(serial) { transcript.text = text; transcript.setTextColor(TEXT_SOFT) }
            override fun onFinal(text: String, firstWordsMs: Long?, finalMs: Long?) = onUi(serial) { finished(text, firstWordsMs, finalMs) }
            override fun onIncomplete(message: String, partial: String, signInAgain: Boolean) = onUi(serial) { incomplete(message, partial, signInAgain) }
        })
        // Microphone first: blocks are queued inside the session until the connection is ready.
        val microphone = AudioCapture(current::sendAudio) { value -> level.setLevel(value) }
        if (!microphone.start()) { toast("The microphone is not available. Close other recording apps and try again."); return }
        session = current; capture = microphone
        current.start()
        talk.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        transcript.text = "Listening…"; transcript.setTextColor(MUTED)
        note.visibility = View.GONE; speed.visibility = View.GONE; actions.visibility = View.GONE
        show(Stage.LISTENING)
    }

    private fun release() {
        val current = session ?: return
        if (capture == null) return
        capture?.stop(); capture = null
        current.finish()
        show(Stage.POLISHING)
        val serial = sessionSerial
        ui.postDelayed({
            if (serial == sessionSerial && session === current) { current.cancel(); incomplete("Incomplete: no final text arrived", transcript.text.toString().takeIf { it != "Listening…" } ?: "", false) }
        }, FINAL_TIMEOUT_MS)
    }

    private fun onUi(serial: Int, block: () -> Unit) { ui.post { if (serial == sessionSerial && session != null) block() } }

    private fun endSession() {
        capture?.stop(); capture = null; session = null
        window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    }

    private fun finished(text: String, firstWordsMs: Long?, finalMs: Long?) {
        endSession()
        if (text.isEmpty()) {
            transcript.text = "Nothing was heard. Hold the button and speak."; transcript.setTextColor(MUTED)
            show(Stage.READY); return
        }
        lastText = text
        transcript.text = text; transcript.setTextColor(TEXT)
        val line = Protocol.speedLine(firstWordsMs, finalMs)
        speed.text = line; speed.visibility = if (line.isEmpty()) View.GONE else View.VISIBLE
        actions.visibility = View.VISIBLE
        addRecent(text, null)
        show(Stage.DONE)
    }

    private fun incomplete(message: String, partial: String, signInAgain: Boolean) {
        endSession()
        note.text = message; note.visibility = View.VISIBLE
        speed.visibility = View.GONE
        if (partial.isNotEmpty()) {
            // Keep what was heard instead of clearing it.
            lastText = partial
            transcript.text = partial; transcript.setTextColor(TEXT_SOFT)
            actions.visibility = View.VISIBLE
            addRecent(partial, "Incomplete")
        } else {
            transcript.text = HINT; transcript.setTextColor(MUTED); actions.visibility = View.GONE
        }
        show(Stage.INCOMPLETE)
        if (signInAgain) { store.clear(); refreshAccount() }
    }

    private fun addRecent(text: String, mark: String?) {
        recentTitle.visibility = View.VISIBLE
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; background = rounded(SURFACE, HAIRLINE, 14); setPadding(dp(14), dp(12), dp(14), dp(12))
            if (mark != null) addView(label(mark, 12f, AMBER, true).apply { setPadding(0, 0, 0, dp(4)) })
            addView(label(text, 15f, TEXT_SOFT).apply { maxLines = 3; ellipsize = android.text.TextUtils.TruncateAt.END; setLineSpacing(0f, 1.2f) })
            setOnClickListener { copy(text) }
        }
        recent.addView(row, 0, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { bottomMargin = dp(8) })
        while (recent.childCount > 8) recent.removeViewAt(recent.childCount - 1)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        if (requestCode != 2) return
        if (grantResults.firstOrNull() == PackageManager.PERMISSION_GRANTED) toast("Microphone allowed. Hold the button to talk.")
        else toast("Hush needs the microphone. Allow it in Settings › Apps › Hush › Permissions.")
    }

    // ── Small actions ────────────────────────────────────────────────────

    private fun toast(message: String) = Toast.makeText(this, message, Toast.LENGTH_LONG).show()

    private fun copy(text: String) {
        if (text.isEmpty()) return
        (getSystemService(CLIPBOARD_SERVICE) as ClipboardManager).setPrimaryClip(ClipData.newPlainText("Hush dictation", text))
        if (Build.VERSION.SDK_INT < 33) Toast.makeText(this, "Copied", Toast.LENGTH_SHORT).show()
    }

    private fun share(text: String) {
        if (text.isEmpty()) return
        startActivity(Intent.createChooser(Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, text), null))
    }

    private fun openSettings() {
        val field = EditText(this).apply {
            setText(store.cloudUrl); inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI; setSingleLine()
        }
        val box = FrameLayout(this).apply { setPadding(dp(20), dp(8), dp(20), 0); addView(field) }
        val signedInNow = store.token() != null
        val dialog = AlertDialog.Builder(this, android.R.style.Theme_Material_Dialog_Alert)
            .setTitle("Hush Cloud address").setView(box)
            .setPositiveButton("Save", null)
            .setNegativeButton("Cancel", null)
            .apply { if (signedInNow) setNeutralButton("Sign out") { _, _ -> signOut() } }
            .create()
        dialog.setOnShowListener {
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                val url = Protocol.normalizeCloudUrl(field.text.toString())
                if (url == null) { field.error = "Enter an https address, for example ${Protocol.DEFAULT_CLOUD_URL}"; return@setOnClickListener }
                if (url != store.cloudUrl) { store.clear(); store.cloudUrl = url; refreshAccount() }
                dialog.dismiss()
            }
        }
        dialog.show()
    }

    private fun signOut() {
        val token = store.token(); val url = store.cloudUrl
        store.clear()
        CookieManager.getInstance().removeAllCookies(null)
        refreshAccount()
        if (token != null) Thread {
            // Ends this phone's session on the server; other devices stay signed in.
            try { http.newCall(Request.Builder().url("$url/account/desktop/session").delete().header("Authorization", "Bearer $token").build()).execute().close() } catch (_: Exception) {}
        }.start()
    }

    private companion object {
        const val BG = 0xFF09090B.toInt()
        const val SURFACE = 0xFF111114.toInt()
        const val SURFACE_2 = 0xFF18181C.toInt()
        const val HAIRLINE = 0xFF26262C.toInt()
        const val TEXT = 0xFFF4F3F7.toInt()
        const val TEXT_SOFT = 0xFFCFCBDD.toInt()
        const val MUTED = 0xFF8E8C9A.toInt()
        const val ACCENT = 0xFFB69CFF.toInt()
        const val AMBER = 0xFFF0B45C.toInt()
        const val GREEN = 0xFF6FD6A0.toInt()
        const val HINT = "Hold the button and speak. Your words appear here as you talk."
        const val MINIMUM_SESSION_SECONDS = Protocol.MINIMUM_SESSION_SECONDS
        const val FINAL_TIMEOUT_MS = 60_000L
    }
}
