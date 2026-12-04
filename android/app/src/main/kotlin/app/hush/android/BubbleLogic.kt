package app.hush.android

/** The floating button's decisions that do not need a running accessibility service. */
object BubbleLogic {
    /** The field's new text and where the cursor goes. */
    data class Insertion(val text: String, val cursor: Int)

    /** Longer fields (documents) are pasted into instead of being rewritten whole. */
    const val MAX_REWRITE_CHARS = 20_000

    /**
     * [dictated] put into [existing] in place of the selection, or at the end when the
     * selection is unknown or out of range. A field showing its hint counts as empty.
     */
    fun insertAtSelection(existing: CharSequence?, showingHint: Boolean, selectionStart: Int, selectionEnd: Int, dictated: String): Insertion {
        val current = if (showingHint || existing == null) "" else existing.toString()
        var start = minOf(selectionStart, selectionEnd)
        var end = maxOf(selectionStart, selectionEnd)
        if (start < 0 || end > current.length) { start = current.length; end = current.length }
        return Insertion(current.substring(0, start) + dictated + current.substring(end), start + dictated.length)
    }

    /**
     * Whether to rewrite the field's text. Password fields report dots instead of their
     * text, so rewriting would destroy what is there; they are pasted into instead.
     */
    fun rewritesField(password: Boolean, existingLength: Int): Boolean = !password && existingLength <= MAX_REWRITE_CHARS

    /** The newest words of the live text, short enough for the pill beside the button. */
    fun preview(partial: String, max: Int = 40): String {
        val text = partial.trim()
        return if (text.length <= max) text else "…" + text.takeLast(max).trimStart()
    }

    /** [setting] is Settings.Secure "enabled_accessibility_services": components separated by colons. */
    fun isServiceEnabled(setting: String?, packageName: String, className: String): Boolean {
        val short = if (className.startsWith("$packageName.")) "$packageName/" + className.removePrefix(packageName) else null
        return setting.orEmpty().split(':').any { it.equals("$packageName/$className", true) || (short != null && it.equals(short, true)) }
    }

    /** [defaultIme] is Settings.Secure "default_input_method", for example "app.hush.android/.HushKeyboardService". */
    fun isOwnKeyboard(defaultIme: String?, packageName: String): Boolean = defaultIme != null && defaultIme.startsWith("$packageName/")

    fun isDrag(dx: Float, dy: Float, slop: Int): Boolean = dx * dx + dy * dy > slop.toFloat() * slop

    // ── Tap state ────────────────────────────────────────────────────────

    enum class Phase { IDLE, LISTENING, FINISHING }

    /** TAP: the button was tapped. AUTO_STOP: time limit, keyboard closed or field changed. SETTLED: text delivered or given up. */
    enum class Event { TAP, AUTO_STOP, SETTLED }

    /** Longest single recording; it is then stopped and delivered as if the button had been tapped. */
    const val MAX_RECORDING_MS = 60_000L

    /** One tap starts, the next stops; taps while the final text is awaited do nothing. */
    fun next(phase: Phase, event: Event): Phase = when (event) {
        Event.SETTLED -> Phase.IDLE
        Event.TAP -> when (phase) { Phase.IDLE -> Phase.LISTENING; Phase.LISTENING -> Phase.FINISHING; Phase.FINISHING -> Phase.FINISHING }
        Event.AUTO_STOP -> if (phase == Phase.LISTENING) Phase.FINISHING else phase
    }

    // ── Placement ────────────────────────────────────────────────────────

    /** Some devices report the keyboard window as the whole screen; then assume a usual keyboard height. */
    fun keyboardTopOrUsual(screenHeight: Int, keyboardTop: Int): Int =
        if (keyboardTop < screenHeight / 4 || keyboardTop >= screenHeight) screenHeight * 6 / 10 else keyboardTop

    /** Rest position: the right end of the keyboard's top strip, where its own microphone key usually is. */
    fun restLeft(screenWidth: Int, keyboardRight: Int, size: Int, margin: Int): Int =
        (if (keyboardRight in 1..screenWidth) keyboardRight else screenWidth) - size - margin

    /** Vertically centred in the first [strip] pixels of the keyboard. */
    fun restTop(screenHeight: Int, keyboardTop: Int, size: Int, strip: Int): Int =
        keyboardTopOrUsual(screenHeight, keyboardTop) + (strip - size) / 2

    /** The rest position moved by the remembered offset, or null when that would be off the screen (the offset is then forgotten). */
    fun moved(rest: Int, offset: Int, screen: Int, size: Int): Int? = (rest + offset).takeIf { it >= 0 && it + size <= screen }

    /** The live-text pill sits above both the keyboard and the button, so it never covers keys. */
    fun pillBottom(keyboardTop: Int, buttonTop: Int, gap: Int): Int = minOf(keyboardTop, buttonTop) - gap
}
