package app.hush.android

import android.Manifest
import android.accessibilityservice.AccessibilityService
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.content.res.Configuration
import android.graphics.PixelFormat
import android.graphics.Point
import android.graphics.Rect
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PersistableBundle
import android.os.SystemClock
import android.provider.Settings
import android.text.TextUtils
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.WindowManager
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityWindowInfo
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.ProgressBar
import android.widget.TextView
import app.hush.android.BubbleLogic.Event
import app.hush.android.BubbleLogic.Phase
import okhttp3.OkHttpClient
import java.util.concurrent.TimeUnit

/**
 * The Hush button: a small floating talk button on the top strip of whatever keyboard is in
 * use. Tap to start listening, tap again to stop; the text goes into the field being typed in.
 *
 * It reads the screen only to find the keyboard window and the focused text field. It uses
 * the same saved session, microphone reader and streaming session as the app. Transcript
 * text, field contents and the token are never logged.
 */
class HushBubbleService : AccessibilityService() {
    private enum class Gate { READY, SIGN_IN, MICROPHONE }

    private val ui = Handler(Looper.getMainLooper())
    private val http by lazy { OkHttpClient.Builder().connectTimeout(5, TimeUnit.SECONDS).pingInterval(15, TimeUnit.SECONDS).build() }
    private var httpUsed = false
    private lateinit var store: TokenStore
    private lateinit var windowManager: WindowManager

    private var phase = Phase.IDLE
    private var session: DictationSession? = null
    private var capture: AudioCapture? = null
    private var sessionSerial = 0
    private var lastPartial = ""
    private var hidePartials = false
    /** The field that had the cursor when listening started; the text is delivered there. */
    private var target: AccessibilityNodeInfo? = null
    private var keyboardGoneAt = 0L

    private var frame: FrameLayout? = null
    private var bubble: View? = null
    private var ring: View? = null
    private var mark: View? = null
    private var stop: View? = null
    private var spinner: View? = null
    private var params: WindowManager.LayoutParams? = null
    private var attached = false

    private var pillBox: FrameLayout? = null
    private var pill: TextView? = null
    private var pillParams: WindowManager.LayoutParams? = null
    private var pillAttached = false

    private var keyboardTop = 0
    private var keyboardRight = 0
    private var left = 0
    private var top = 0
    private var touching = false
    private var dragging = false
    private var downX = 0f
    private var downY = 0f
    private var downLeft = 0
    private var downTop = 0

    private fun dp(value: Int) = (value * resources.displayMetrics.density).toInt()
    /** The 40dp button sits in a 48dp touch target, which also leaves room for the pulse. */
    private val frameSize get() = dp(FRAME_DP)
    private val prefs get() = getSharedPreferences("hush_bubble", Context.MODE_PRIVATE)

    // ── Service lifecycle ────────────────────────────────────────────────

    override fun onServiceConnected() {
        super.onServiceConnected()
        store = TokenStore(this)
        windowManager = getSystemService(Context.WINDOW_SERVICE) as WindowManager
        buildBubble()
        refresh()
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // Only the fact that something changed is used; the event's own text is never read.
        if (!refreshPending) { refreshPending = true; ui.postDelayed(refreshSoon, 60) }
        // Once more after the keyboard has finished sliding in or out.
        ui.removeCallbacks(refreshLater); ui.postDelayed(refreshLater, 400)
    }

    override fun onInterrupt() {}

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        ui.removeCallbacks(refreshLater); ui.postDelayed(refreshLater, 200)
    }

    override fun onUnbind(intent: Intent?): Boolean { shutDown(); return super.onUnbind(intent) }

    override fun onDestroy() { shutDown(); super.onDestroy() }

    private fun shutDown() {
        if (session != null) { session?.cancel(); settle(null) }
        ui.removeCallbacksAndMessages(null); refreshPending = false
        hide()
        if (httpUsed) { httpUsed = false; http.dispatcher.executorService.shutdown(); http.connectionPool.evictAll() }
    }

    private var refreshPending = false
    private val refreshSoon = Runnable { refreshPending = false; refresh() }
    private val refreshLater = Runnable { refresh() }

    // ── Showing and placing the button ───────────────────────────────────

    private fun keyboardWindow(): AccessibilityWindowInfo? =
        try { windows.firstOrNull { it.type == AccessibilityWindowInfo.TYPE_INPUT_METHOD } } catch (_: Exception) { null }

    /** Shows the button while another keyboard is up, hides it otherwise; ends a recording that lost its keyboard or field. */
    private fun refresh() {
        if (frame == null) return
        val keyboard = keyboardWindow()
        val own = BubbleLogic.isOwnKeyboard(Settings.Secure.getString(contentResolver, Settings.Secure.DEFAULT_INPUT_METHOD), packageName)
        if (keyboard == null || own) {
            if (phase == Phase.LISTENING) {
                // The keyboard can blink out while it changes layout; only a keyboard that stays away stops the recording.
                val now = SystemClock.uptimeMillis()
                if (keyboardGoneAt == 0L) { keyboardGoneAt = now; ui.removeCallbacks(refreshLater); ui.postDelayed(refreshLater, 400) }
                else if (now - keyboardGoneAt >= 350) act(Event.AUTO_STOP)
            }
            // A dictation in progress keeps its button until the text has been delivered.
            if (phase == Phase.IDLE && !touching) hide()
            return
        }
        keyboardGoneAt = 0
        val bounds = Rect().also(keyboard::getBoundsInScreen)
        keyboardTop = bounds.top; keyboardRight = bounds.right
        if (!touching) place()
        show()
        if (phase == Phase.LISTENING) {
            val before = target
            val now = if (before == null) null else try { focusedField() } catch (_: Exception) { null }
            if (before != null && now != null && now != before) act(Event.AUTO_STOP)
        }
    }

    private fun screen(): Point {
        if (Build.VERSION.SDK_INT >= 30) return windowManager.currentWindowMetrics.bounds.let { Point(it.width(), it.height()) }
        @Suppress("DEPRECATION") return Point().also { windowManager.defaultDisplay.getRealSize(it) }
    }

    private fun restLeft(screen: Point) = BubbleLogic.restLeft(screen.x, keyboardRight, frameSize, dp(EDGE_DP))
    private fun restTop(screen: Point) = BubbleLogic.restTop(screen.y, keyboardTop, frameSize, dp(STRIP_DP))

    /** Rest position plus the offset the user dragged it to; an offset that no longer fits the screen is forgotten. */
    private fun place() {
        val screen = screen()
        val restLeft = restLeft(screen); val restTop = restTop(screen)
        val movedLeft = BubbleLogic.moved(restLeft, prefs.getInt(KEY_DX, 0), screen.x, frameSize)
        val movedTop = BubbleLogic.moved(restTop, prefs.getInt(KEY_DY, 0), screen.y, frameSize)
        if (movedLeft == null || movedTop == null) {
            prefs.edit().remove(KEY_DX).remove(KEY_DY).apply()
            left = restLeft.coerceIn(0, maxOf(0, screen.x - frameSize)); top = restTop.coerceIn(0, maxOf(0, screen.y - frameSize))
        } else { left = movedLeft; top = movedTop }
        applyPosition(screen)
    }

    private fun applyPosition(screen: Point) {
        val params = params ?: return
        if (params.x != left || params.y != top) {
            params.x = left; params.y = top
            if (attached) try { windowManager.updateViewLayout(frame, params) } catch (_: Exception) {}
        }
        // The pill opens to the left of the button, above the keyboard's top edge, so it covers no keys.
        val pillParams = pillParams ?: return
        val leftSide = left + frameSize / 2 < screen.x / 2
        val gravity = Gravity.BOTTOM or if (leftSide) Gravity.LEFT else Gravity.RIGHT
        val x = if (leftSide) left else screen.x - left - frameSize
        val y = screen.y - BubbleLogic.pillBottom(BubbleLogic.keyboardTopOrUsual(screen.y, keyboardTop), top, dp(6))
        pill?.maxWidth = maxOf(dp(120), screen.x - x - dp(12))
        if (pillParams.gravity == gravity && pillParams.x == x && pillParams.y == y) return
        pillParams.gravity = gravity; pillParams.x = x; pillParams.y = y
        if (pillAttached) try { windowManager.updateViewLayout(pillBox, pillParams) } catch (_: Exception) {}
    }

    private fun show() {
        if (attached) return
        try { windowManager.addView(frame, params); attached = true } catch (_: Exception) {}
    }

    private fun hide() {
        hidePill()
        if (!attached) return
        attached = false
        try { windowManager.removeView(frame) } catch (_: Exception) {}
    }

    private fun overlayParams(flags: Int) = WindowManager.LayoutParams(
        WRAP_CONTENT, WRAP_CONTENT, WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,
        // Never takes focus, so the keyboard stays open and the field keeps its cursor.
        flags or WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL or
            WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN or WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
        PixelFormat.TRANSLUCENT,
    ).apply {
        // Position in whole-screen coordinates, the same ones the keyboard's bounds are given in.
        if (Build.VERSION.SDK_INT >= 30) {
            fitInsetsTypes = 0
            layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS
        } else if (Build.VERSION.SDK_INT >= 28) {
            layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES
        }
    }

    private fun buildBubble() {
        if (frame != null) return
        val context = this
        ring = View(context).apply {
            background = GradientDrawable().apply { shape = GradientDrawable.OVAL; setColor(0); setStroke(dp(2), ACCENT) }
            visibility = View.INVISIBLE
        }
        mark = ImageView(context).apply { setImageResource(R.drawable.ic_mark); setColorFilter(ACCENT) }
        stop = View(context).apply {
            background = GradientDrawable().apply { setColor(ACCENT); cornerRadius = dp(3).toFloat() }
            visibility = View.GONE
        }
        spinner = ProgressBar(context).apply {
            isIndeterminate = true; indeterminateTintList = ColorStateList.valueOf(ACCENT)
            visibility = View.GONE
        }
        bubble = FrameLayout(context).apply {
            background = GradientDrawable().apply { shape = GradientDrawable.OVAL; setColor(SURFACE); setStroke(dp(2), BORDER) }
            addView(mark, FrameLayout.LayoutParams(dp(22), dp(22), Gravity.CENTER))
            addView(stop, FrameLayout.LayoutParams(dp(14), dp(14), Gravity.CENTER))
            addView(spinner, FrameLayout.LayoutParams(dp(22), dp(22), Gravity.CENTER))
        }
        frame = FrameLayout(context).apply {
            clipChildren = false
            contentDescription = "Hush. Tap to talk"
            isHapticFeedbackEnabled = true
            addView(ring, FrameLayout.LayoutParams(dp(BUTTON_DP), dp(BUTTON_DP), Gravity.CENTER))
            addView(bubble, FrameLayout.LayoutParams(dp(BUTTON_DP), dp(BUTTON_DP), Gravity.CENTER))
            // The whole 48dp frame is the touch target.
            setOnTouchListener { _, e -> touch(e); true }
        }
        params = overlayParams(0).apply { width = frameSize; height = frameSize; gravity = Gravity.TOP or Gravity.LEFT; title = "Hush button" }

        pill = TextView(context).apply {
            textSize = 14f; setTextColor(TEXT); typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            setSingleLine(); ellipsize = TextUtils.TruncateAt.START
            background = GradientDrawable().apply { setColor(SURFACE); setStroke(dp(1), HAIRLINE); cornerRadius = dp(18).toFloat() }
            setPadding(dp(14), dp(8), dp(14), dp(8))
        }
        pillBox = FrameLayout(context).apply { addView(pill, FrameLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT)) }
        // The pill only shows text; touches pass through it to the app underneath.
        pillParams = overlayParams(WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE).apply { title = "Hush text" }
    }

    // ── Touch: tap to start and stop, drag to move ───────────────────────

    private fun touch(e: MotionEvent) {
        when (e.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                touching = true; dragging = false
                downX = e.rawX; downY = e.rawY; downLeft = left; downTop = top
            }
            MotionEvent.ACTION_MOVE -> {
                val dx = e.rawX - downX; val dy = e.rawY - downY
                if (!dragging && BubbleLogic.isDrag(dx, dy, ViewConfiguration.get(this).scaledTouchSlop)) dragging = true
                if (dragging) {
                    val screen = screen()
                    left = (downLeft + dx.toInt()).coerceIn(0, maxOf(0, screen.x - frameSize))
                    top = (downTop + dy.toInt()).coerceIn(0, maxOf(0, screen.y - frameSize))
                    applyPosition(screen)
                }
            }
            MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                val wasDrag = dragging
                touching = false; dragging = false
                if (wasDrag) screen().let { prefs.edit().putInt(KEY_DX, left - restLeft(it)).putInt(KEY_DY, top - restTop(it)).apply() }
                else if (e.actionMasked == MotionEvent.ACTION_UP) act(Event.TAP)
                if (phase == Phase.IDLE) refresh()
            }
        }
    }

    /** Runs one step of the tap state machine in [BubbleLogic.next]. */
    private fun act(event: Event) {
        val before = phase
        val after = BubbleLogic.next(before, event)
        if (after == before) return   // For example a tap while the final text is awaited.
        when (after) {
            Phase.LISTENING -> start()
            Phase.FINISHING -> finish()
            Phase.IDLE -> {}          // Reached through settle(), never through a tap.
        }
    }

    private fun currentGate() = when {
        store.token(Protocol.MINIMUM_SESSION_SECONDS) == null -> Gate.SIGN_IN
        checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED -> Gate.MICROPHONE
        else -> Gate.READY
    }

    private fun openHush() {
        val intent = packageManager.getLaunchIntentForPackage(packageName) ?: Intent(this, MainActivity::class.java)
        try { startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) } catch (_: Exception) {}
    }

    // ── Pill and button looks ────────────────────────────────────────────

    private val hidePillLater = Runnable { hidePill() }

    private fun hidePill() {
        ui.removeCallbacks(hidePillLater)
        if (!pillAttached) return
        pillAttached = false
        try { windowManager.removeView(pillBox) } catch (_: Exception) {}
    }

    /** Shows [text] in the pill; it goes away after [forMs], or stays when that is 0. */
    private fun say(text: String, color: Int = TEXT, forMs: Long = 2500) {
        ui.removeCallbacks(hidePillLater)
        pill?.apply { this.text = text; setTextColor(color) }
        if (!pillAttached) try { windowManager.addView(pillBox, pillParams); pillAttached = true } catch (_: Exception) {}
        if (forMs > 0) ui.postDelayed(hidePillLater, forMs)
    }

    private fun pulse() {
        val ring = ring ?: return
        if (phase != Phase.LISTENING) { ring.animate().cancel(); ring.visibility = View.INVISIBLE; return }
        ring.visibility = View.VISIBLE
        ring.scaleX = 1f; ring.scaleY = 1f; ring.alpha = .9f
        ring.animate().scaleX(1.2f).scaleY(1.2f).alpha(0f).setDuration(900).withEndAction { ui.postDelayed({ pulse() }, 120) }.start()
    }

    /** Mark when idle, stop square with a pulsing ring while listening, spinner while the final text is awaited. */
    private fun look() {
        mark?.visibility = if (phase == Phase.IDLE) View.VISIBLE else View.GONE
        stop?.visibility = if (phase == Phase.LISTENING) View.VISIBLE else View.GONE
        spinner?.visibility = if (phase == Phase.FINISHING) View.VISIBLE else View.GONE
        (bubble?.background as? GradientDrawable)?.setStroke(dp(2), if (phase == Phase.LISTENING) ACCENT else BORDER)
        frame?.contentDescription = when (phase) { Phase.IDLE -> "Hush. Tap to talk"; Phase.LISTENING -> "Hush is listening. Tap to stop"; Phase.FINISHING -> "Hush is finishing" }
        pulse()
    }

    private fun tick(final: Boolean = false) {
        frame?.performHapticFeedback(if (final && Build.VERSION.SDK_INT >= 30) HapticFeedbackConstants.CONFIRM else HapticFeedbackConstants.KEYBOARD_TAP)
    }

    // ── Dictation ────────────────────────────────────────────────────────

    private val autoStop = Runnable { act(Event.AUTO_STOP) }

    /** First tap. */
    private fun start() {
        when (currentGate()) {
            Gate.SIGN_IN -> { say("Open Hush to sign in", AMBER, 4000); openHush(); return }
            Gate.MICROPHONE -> { say("Open Hush to allow the microphone", AMBER, 4000); openHush(); return }
            Gate.READY -> {}
        }
        val token = store.token(Protocol.MINIMUM_SESSION_SECONDS) ?: return
        val serial = ++sessionSerial
        httpUsed = true
        val current = DictationSession(http, Protocol.webSocketUrl(store.cloudUrl), token, "android-${Build.MODEL}".take(64), object : DictationSession.Listener {
            override fun onPartial(text: String) = onUi(serial) { lastPartial = text; if (!hidePartials) say(BubbleLogic.preview(text), TEXT, 0) }
            override fun onFinal(text: String, firstWordsMs: Long?, finalMs: Long?) = onUi(serial) { if (settle(text) == Delivered.NOTHING) say("Nothing was heard") }
            override fun onIncomplete(message: String, partial: String, signInAgain: Boolean) = onUi(serial) { incomplete(message, signInAgain) }
        })
        // Microphone first: blocks are queued inside the session until the connection is ready.
        val microphone = AudioCapture(current::sendAudio) { }
        if (!microphone.start()) { say("The microphone is busy. Try again.", AMBER, 4000); return }
        session = current; capture = microphone
        phase = Phase.LISTENING
        lastPartial = ""; keyboardGoneAt = 0
        target = try { focusedField() } catch (_: Exception) { null }
        hidePartials = target?.isPassword == true
        current.start()
        ui.postDelayed(autoStop, BubbleLogic.MAX_RECORDING_MS)
        tick()
        say("Listening…", ACCENT, 0)
        look()
    }

    /** Second tap, the time limit, the keyboard closing or the cursor moving to another field. */
    private fun finish() {
        val current = session ?: return
        ui.removeCallbacks(autoStop)
        capture?.stop(); capture = null
        phase = Phase.FINISHING
        current.finish()
        tick()
        look()
        if (lastPartial.isEmpty() || hidePartials) say("Finishing…", MUTED, 0)
        val serial = sessionSerial
        ui.postDelayed({
            if (serial == sessionSerial && session === current) {
                current.cancel()
                if (settle(null) == Delivered.NOTHING) say("No text arrived. Try again.", AMBER, 4000)
            }
        }, KeyboardLogic.FINAL_TIMEOUT_MS)
    }

    private fun onUi(serial: Int, block: () -> Unit) { ui.post { if (serial == sessionSerial && session != null) block() } }

    private fun incomplete(message: String, signInAgain: Boolean) {
        val delivered = settle(null)
        if (signInAgain) { store.clear(); say("Open Hush to sign in", AMBER, 4000) }
        else if (delivered == Delivered.NOTHING) say(message, AMBER, 4000)
    }

    private enum class Delivered { NOTHING, INSERTED, CLIPBOARD }

    /**
     * Ends the dictation and delivers its text exactly once: [finalText] when there is one,
     * otherwise the last live text, so words that were shown are never dropped.
     */
    private fun settle(finalText: String?): Delivered {
        val partial = lastPartial
        ui.removeCallbacks(autoStop)
        capture?.stop(); capture = null; session = null; lastPartial = ""
        phase = BubbleLogic.next(phase, Event.SETTLED)
        look()
        // The field the dictation was started in, if it still exists; otherwise wherever the cursor is now.
        val started = target; target = null
        val field = try { started?.takeIf { it.refresh() } ?: focusedField() } catch (_: Exception) { null }
        val password = field?.isPassword == true || hidePartials
        hidePartials = false
        val text = KeyboardLogic.textToCommit(finalText, partial, password)
        val delivered = when {
            text == null -> Delivered.NOTHING
            insert(field, text, password) -> Delivered.INSERTED
            else -> Delivered.CLIPBOARD
        }
        when (delivered) {
            Delivered.INSERTED -> { tick(final = true); hidePill() }
            Delivered.CLIPBOARD -> { tick(final = true); say("Copied. Paste to insert", TEXT, 6000) }
            Delivered.NOTHING -> hidePill()
        }
        // The keyboard may have gone while the button was kept on screen for this dictation.
        ui.removeCallbacks(refreshLater); ui.postDelayed(refreshLater, if (delivered == Delivered.INSERTED) 300 else 6000)
        return delivered
    }

    // ── Putting the text into the field ──────────────────────────────────

    private fun focusedField(): AccessibilityNodeInfo? {
        findFocus(AccessibilityNodeInfo.FOCUS_INPUT)?.let { if (it.isEditable) return it }
        // The "active" window can be this button while it is being touched, so look through the app windows.
        val candidates = try { windows.filter { it.type == AccessibilityWindowInfo.TYPE_APPLICATION }.sortedByDescending { it.isFocused } } catch (_: Exception) { emptyList() }
        for (window in candidates) {
            val root = window.root ?: continue
            root.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)?.let { if (it.isEditable) return it }
            search(root)?.let { return it }
        }
        return rootInActiveWindow?.let(::search)
    }

    private fun search(root: AccessibilityNodeInfo): AccessibilityNodeInfo? {
        val queue = ArrayDeque<AccessibilityNodeInfo>().apply { add(root) }
        var seen = 0
        while (queue.isNotEmpty() && seen++ < 3000) {
            val node = queue.removeFirst()
            if (node.isEditable && node.isFocused) return node
            for (i in 0 until node.childCount) node.getChild(i)?.let(queue::add)
        }
        return null
    }

    /** Returns false when the text could only be left on the clipboard. */
    private fun insert(field: AccessibilityNodeInfo?, text: String, password: Boolean): Boolean {
        if (field != null) {
            try {
                field.refresh()
                // Some apps expose their placeholder ("Message") as real text without flagging it.
                // A focused field with real text reports a cursor position, so no position means placeholder.
                val shownText = field.text?.toString()
                val hint = field.isShowingHintText ||
                    (shownText != null && shownText == field.hintText?.toString()) ||
                    (!shownText.isNullOrEmpty() && field.textSelectionStart < 0 && field.textSelectionEnd < 0)
                val existing = field.text
                if (BubbleLogic.rewritesField(password, if (hint) 0 else existing?.length ?: 0)) {
                    val change = BubbleLogic.insertAtSelection(existing, hint, field.textSelectionStart, field.textSelectionEnd, text)
                    val set = Bundle().apply { putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, change.text) }
                    if (field.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, set)) {
                        val cursor = Bundle().apply {
                            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, change.cursor)
                            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, change.cursor)
                        }
                        field.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, cursor)
                        return true
                    }
                }
            } catch (_: Exception) {}
        }
        val clip = ClipData.newPlainText("Hush dictation", text)
        // Keeps the words out of the system's clipboard preview.
        if (password) clip.description.extras = PersistableBundle().apply { putBoolean("android.content.extra.IS_SENSITIVE", true) }
        try { (getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager).setPrimaryClip(clip) } catch (_: Exception) {}
        return try { field?.performAction(AccessibilityNodeInfo.ACTION_PASTE) == true } catch (_: Exception) { false }
    }

    private companion object {
        const val BUTTON_DP = 40
        const val FRAME_DP = 48
        /** Height of the keyboard's suggestion or toolbar row the button is centred in. */
        const val STRIP_DP = 44
        const val EDGE_DP = 2
        /** New keys in 0.3.1: an offset saved by 0.3.0 was measured from above the keyboard and is ignored. */
        const val KEY_DX = "dx_strip"
        const val KEY_DY = "dy_strip"
        const val SURFACE = 0xFF15151B.toInt()
        const val BORDER = 0xFF4B3F8F.toInt()
        const val HAIRLINE = 0xFF2A2A33.toInt()
        const val TEXT = 0xFFF1F1F3.toInt()
        const val MUTED = 0xFFA8A8B5.toInt()
        const val ACCENT = 0xFFB69CFF.toInt()
        const val AMBER = 0xFFF0B45C.toInt()
    }
}
