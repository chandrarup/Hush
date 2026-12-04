package app.hush.android

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.inputmethodservice.InputMethodService
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.text.TextUtils
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.KeyEvent
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputConnection
import android.view.inputmethod.InputMethodManager
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import okhttp3.OkHttpClient
import java.util.concurrent.TimeUnit

/**
 * The Hush voice keyboard: hold to talk in any app.
 *
 * It uses the same saved session, microphone reader and streaming session as the app.
 * Transcript text and the token are never logged.
 */
class HushKeyboardService : InputMethodService() {
    private enum class Gate { READY, SIGN_IN, MICROPHONE }

    private val ui = Handler(Looper.getMainLooper())
    private val http by lazy { OkHttpClient.Builder().connectTimeout(5, TimeUnit.SECONDS).pingInterval(15, TimeUnit.SECONDS).build() }
    private var httpUsed = false
    private lateinit var store: TokenStore

    private var session: DictationSession? = null
    private var capture: AudioCapture? = null
    private var sessionSerial = 0
    private var lastPartial = ""
    /** The live text is in the field as composing text. */
    private var composing = false
    /** The app restarted input mid-dictation, so the composing text may now be ordinary text. */
    private var reanchor = false

    private var gate = Gate.READY
    private var password = false
    private var liveInField = true

    private var status: TextView? = null
    private var talk: TextView? = null
    private var keys: View? = null

    private fun dp(value: Int) = (value * resources.displayMetrics.density).toInt()

    override fun onCreate() {
        super.onCreate()
        store = TokenStore(this)
    }

    override fun onDestroy() {
        abort()
        ui.removeCallbacksAndMessages(null)
        if (httpUsed) { http.dispatcher.executorService.shutdown(); http.connectionPool.evictAll() }
        super.onDestroy()
    }

    /** The landscape full-screen editor would hide the app being dictated into. */
    override fun onEvaluateFullscreenMode() = false

    // ── View ─────────────────────────────────────────────────────────────

    private fun rounded(fill: Int, stroke: Int, radius: Int) = GradientDrawable().apply {
        setColor(fill); setStroke(dp(1), stroke); cornerRadius = dp(radius).toFloat()
    }

    override fun onCreateInputView(): View {
        val side = dp(10)
        val root = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setBackgroundColor(BG); setPadding(side, 0, side, side) }
        // Newer Android versions draw the keyboard behind the navigation bar; keep the keys above it.
        root.setOnApplyWindowInsetsListener { v, insets ->
            val bottom = if (Build.VERSION.SDK_INT >= 30) {
                insets.getInsets(android.view.WindowInsets.Type.systemBars() or android.view.WindowInsets.Type.displayCutout()).bottom
            } else {
                @Suppress("DEPRECATION") insets.systemWindowInsetBottom
            }
            v.setPadding(side, 0, side, side + bottom)
            insets
        }
        root.addView(View(this).apply { setBackgroundColor(BORDER) }, LinearLayout.LayoutParams(MATCH_PARENT, dp(1)).apply { leftMargin = -side; rightMargin = -side })

        status = TextView(this).apply {
            textSize = 13f; setTextColor(MUTED); gravity = Gravity.CENTER_VERTICAL
            setSingleLine(); ellipsize = TextUtils.TruncateAt.START   // Keep the newest words in view.
        }
        root.addView(status, LinearLayout.LayoutParams(MATCH_PARENT, dp(30)).apply { leftMargin = dp(4); rightMargin = dp(4) })

        talk = TextView(this).apply {
            textSize = 17f; gravity = Gravity.CENTER
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            isHapticFeedbackEnabled = true
            setOnTouchListener { v, e ->
                when (e.actionMasked) {
                    MotionEvent.ACTION_DOWN -> {
                        v.animate().scaleX(.98f).scaleY(.98f).setDuration(100).start()
                        refreshGate()
                        if (gate == Gate.READY) press()
                    }
                    MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                        v.animate().scaleX(1f).scaleY(1f).setDuration(160).start()
                        if (session != null) release()
                        else if (gate != Gate.READY && e.actionMasked == MotionEvent.ACTION_UP) openHush()
                    }
                }
                true
            }
        }
        root.addView(talk, LinearLayout.LayoutParams(MATCH_PARENT, dp(84)))

        val row = LinearLayout(this)
        keys = row
        row.addView(iconKey(R.drawable.ic_key_keyboard, "Switch keyboard").apply {
            setOnClickListener { switchKeyboard() }
            setOnLongClickListener { showPicker(); true }
        }, LinearLayout.LayoutParams(dp(52), MATCH_PARENT))
        row.addView(TextView(this).apply {
            text = "space"; textSize = 13f; setTextColor(MUTED); gravity = Gravity.CENTER
            background = rounded(SURFACE, BORDER, 10); contentDescription = "Space"
            setOnClickListener { v -> if (session == null) { tap(v); currentInputConnection?.commitText(" ", 1) } }
        }, LinearLayout.LayoutParams(0, MATCH_PARENT, 1f).apply { leftMargin = dp(6) })
        row.addView(iconKey(R.drawable.ic_key_backspace, "Backspace").apply {
            setOnTouchListener { v, e ->
                when (e.actionMasked) {
                    MotionEvent.ACTION_DOWN -> { tap(v); backspace(); ui.postDelayed(repeatBackspace, 400) }
                    MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> ui.removeCallbacks(repeatBackspace)
                }
                true
            }
        }, LinearLayout.LayoutParams(dp(52), MATCH_PARENT).apply { leftMargin = dp(6) })
        row.addView(iconKey(R.drawable.ic_key_enter, "Enter").apply {
            setOnClickListener { v -> tap(v); enter() }
        }, LinearLayout.LayoutParams(dp(52), MATCH_PARENT).apply { leftMargin = dp(6) })
        root.addView(row, LinearLayout.LayoutParams(MATCH_PARENT, dp(46)).apply { topMargin = dp(8) })

        refreshGate()
        return root
    }

    private fun iconKey(icon: Int, description: String) = FrameLayout(this).apply {
        background = rounded(SURFACE, BORDER, 10); contentDescription = description
        addView(ImageView(this@HushKeyboardService).apply { setImageResource(icon) }, FrameLayout.LayoutParams(dp(22), dp(22), Gravity.CENTER))
    }

    private fun tap(view: View) { view.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP) }

    private fun say(text: String, color: Int = MUTED) { status?.apply { this.text = text; setTextColor(color) } }

    /** Checks sign-in and the microphone permission, and shows the matching button. */
    private fun refreshGate() {
        if (session != null) return
        val before = gate
        gate = when {
            store.token(Protocol.MINIMUM_SESSION_SECONDS) == null -> Gate.SIGN_IN
            checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED -> Gate.MICROPHONE
            else -> Gate.READY
        }
        when (gate) {
            Gate.SIGN_IN -> say("Open Hush to sign in", AMBER)
            Gate.MICROPHONE -> say("Open Hush to allow the microphone", AMBER)
            Gate.READY -> if (before != Gate.READY || status?.text.isNullOrEmpty()) say("Hold the button and speak")
        }
        showTalk(if (gate == Gate.READY) "Hold to talk" else "Open Hush")
    }

    private fun showTalk(text: String, busy: Boolean = false) {
        val ready = gate == Gate.READY
        talk?.apply {
            this.text = text
            setTextColor(if (ready) ON_ACCENT else TEXT)
            background = if (ready) rounded(ACCENT, ACCENT, 18) else rounded(SURFACE, BORDER, 18)
            alpha = if (busy) .55f else 1f
        }
        keys?.alpha = if (session != null) .4f else 1f
    }

    private fun openHush() {
        val intent = packageManager.getLaunchIntentForPackage(packageName) ?: Intent(this, MainActivity::class.java)
        try { startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) } catch (_: Exception) { say("Open the Hush app from the home screen", AMBER) }
    }

    // ── Input lifecycle ──────────────────────────────────────────────────

    override fun onStartInput(attribute: EditorInfo?, restarting: Boolean) {
        super.onStartInput(attribute, restarting)
        if (session == null) return
        if (restarting) reanchor = true else abort()
    }

    override fun onStartInputView(info: EditorInfo?, restarting: Boolean) {
        super.onStartInputView(info, restarting)
        val type = info?.inputType ?: 0
        password = KeyboardLogic.isPassword(type)
        liveInField = KeyboardLogic.showsLiveTextInField(type)
        if (session == null && !restarting) status?.text = ""   // Nothing from the last field stays on show.
        refreshGate()
    }

    override fun onFinishInputView(finishingInput: Boolean) {
        ui.removeCallbacks(repeatBackspace)
        abort()   // Before super, which ends the composing text itself.
        super.onFinishInputView(finishingInput)
    }

    override fun onFinishInput() { abort(); super.onFinishInput() }

    override fun onWindowHidden() { abort(); super.onWindowHidden() }

    // ── Dictation ────────────────────────────────────────────────────────

    private fun press() {
        if (session != null) return
        val token = store.token(Protocol.MINIMUM_SESSION_SECONDS) ?: run { refreshGate(); return }
        val serial = ++sessionSerial
        httpUsed = true
        val current = DictationSession(http, Protocol.webSocketUrl(store.cloudUrl), token, "android-${Build.MODEL}".take(64), object : DictationSession.Listener {
            override fun onPartial(text: String) = onUi(serial) { partial(text) }
            override fun onFinal(text: String, firstWordsMs: Long?, finalMs: Long?) = onUi(serial) { finished(text) }
            override fun onIncomplete(message: String, partial: String, signInAgain: Boolean) = onUi(serial) { incomplete(message, signInAgain) }
        })
        // Microphone first: blocks are queued inside the session until the connection is ready.
        val microphone = AudioCapture(current::sendAudio) { }
        if (!microphone.start()) { say("The microphone is busy. Close other recording apps and try again.", AMBER); return }
        session = current; capture = microphone
        lastPartial = ""; composing = false; reanchor = false
        current.start()
        talk?.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
        say("Listening…", ACCENT)
        showTalk("Listening… release to finish")
    }

    private fun release() {
        val current = session ?: return
        if (capture == null) return
        capture?.stop(); capture = null
        current.finish()
        showTalk("Finishing…", busy = true)
        val serial = sessionSerial
        ui.postDelayed({
            if (serial == sessionSerial && session === current) {
                current.cancel()
                val kept = settle(null)
                say(if (kept) "No final text arrived. Kept what was heard." else "No text arrived. Try again.", AMBER)
            }
        }, KeyboardLogic.FINAL_TIMEOUT_MS)
    }

    private fun onUi(serial: Int, block: () -> Unit) { ui.post { if (serial == sessionSerial && session != null) block() } }

    private fun partial(text: String) {
        val input = currentInputConnection
        if (liveInField && input != null) {
            input.beginBatchEdit()
            removeStaleLiveText(input)
            input.setComposingText(text, 1)
            input.endBatchEdit()
            composing = true
        }
        lastPartial = text
        say(if (password) "Listening…" else text, if (password) ACCENT else TEXT)
    }

    private fun finished(text: String) {
        val typed = settle(text)
        say(if (typed) "Done" else "Nothing was heard. Hold the button and speak.")
    }

    private fun incomplete(message: String, signInAgain: Boolean) {
        val kept = settle(null)
        if (signInAgain) { store.clear(); refreshGate(); return }
        say(if (kept) "${message.trimEnd('.')}. Kept what was heard." else message, AMBER)
    }

    /**
     * Ends the dictation and types its text exactly once: [finalText] when there is one,
     * otherwise the last live text. Returns whether anything was typed.
     */
    private fun settle(finalText: String?): Boolean {
        val text = KeyboardLogic.textToCommit(finalText, lastPartial, password)
        val input = currentInputConnection
        if (input != null) {
            input.beginBatchEdit()
            removeStaleLiveText(input)
            if (text != null) input.commitText(text, 1) else if (composing) input.finishComposingText()
            input.endBatchEdit()
        }
        endSession()
        return text != null && input != null
    }

    /** See [KeyboardLogic.staleLiveTextLength]. */
    private fun removeStaleLiveText(input: InputConnection) {
        if (!reanchor) return
        reanchor = false
        if (!composing) return
        val stale = KeyboardLogic.staleLiveTextLength(input.getTextBeforeCursor(lastPartial.length, 0), lastPartial)
        if (stale > 0) { input.finishComposingText(); input.deleteSurroundingText(stale, 0) }
    }

    /** The field or the keyboard went away mid-dictation: stop recording and keep the words shown so far. */
    private fun abort() {
        val current = session ?: return
        current.cancel()
        val input = currentInputConnection
        if (input != null && lastPartial.isNotEmpty()) {
            if (composing) input.finishComposingText()
            else KeyboardLogic.textToCommit(null, lastPartial, password)?.let { input.commitText(it, 1) }
        }
        endSession()
        say("Stopped")
    }

    private fun endSession() {
        capture?.stop(); capture = null; session = null
        lastPartial = ""; composing = false; reanchor = false
        showTalk(if (gate == Gate.READY) "Hold to talk" else "Open Hush")
    }

    // ── Keys ─────────────────────────────────────────────────────────────

    private val repeatBackspace = object : Runnable {
        override fun run() { backspace(); ui.postDelayed(this, 50) }
    }

    private fun backspace() { if (session == null) sendDownUpKeyEvents(KeyEvent.KEYCODE_DEL) }

    private fun enter() {
        if (session != null) return
        val action = KeyboardLogic.enterAction(currentInputEditorInfo?.imeOptions ?: 0)
        if (action != null) currentInputConnection?.performEditorAction(action) else sendDownUpKeyEvents(KeyEvent.KEYCODE_ENTER)
    }

    private fun showPicker() { (getSystemService(Context.INPUT_METHOD_SERVICE) as InputMethodManager).showInputMethodPicker() }

    private fun switchKeyboard() {
        val switched = try {
            if (Build.VERSION.SDK_INT >= 28) switchToPreviousInputMethod()
            else {
                @Suppress("DEPRECATION")
                (getSystemService(Context.INPUT_METHOD_SERVICE) as InputMethodManager).switchToLastInputMethod(window?.window?.attributes?.token)
            }
        } catch (_: Exception) { false }
        if (!switched) showPicker()
    }

    private companion object {
        const val BG = 0xFF09090B.toInt()
        const val SURFACE = 0xFF15151B.toInt()
        const val BORDER = 0xFF2A2A33.toInt()
        const val TEXT = 0xFFF1F1F3.toInt()
        const val MUTED = 0xFFA8A8B5.toInt()
        const val ACCENT = 0xFFB69CFF.toInt()
        const val ON_ACCENT = 0xFF120B26.toInt()
        const val AMBER = 0xFFF0B45C.toInt()
    }
}
