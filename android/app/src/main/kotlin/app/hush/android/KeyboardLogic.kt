package app.hush.android

import android.text.InputType
import android.view.inputmethod.EditorInfo

/** The keyboard's decisions that do not need a running input method. */
object KeyboardLogic {
    /** How long to wait for the final text after the button is released. */
    const val FINAL_TIMEOUT_MS = 20_000L

    /**
     * The text to put in the field when a dictation ends, or null when nothing was heard.
     *
     * The final text wins. With no final (timeout, lost connection, or an empty one) the last
     * live text is kept, so words that were shown are never dropped. A trailing space is added
     * unless the text already ends in whitespace; password fields get the words exactly.
     */
    fun textToCommit(finalText: String?, lastPartial: String, password: Boolean = false): String? {
        val words = finalText?.takeIf { it.isNotBlank() } ?: lastPartial.takeIf { it.isNotBlank() } ?: return null
        return if (password || words.last().isWhitespace()) words else "$words "
    }

    fun isPassword(inputType: Int): Boolean {
        val variation = inputType and InputType.TYPE_MASK_VARIATION
        return when (inputType and InputType.TYPE_MASK_CLASS) {
            InputType.TYPE_CLASS_TEXT -> variation == InputType.TYPE_TEXT_VARIATION_PASSWORD ||
                variation == InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD ||
                variation == InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD
            InputType.TYPE_CLASS_NUMBER -> variation == InputType.TYPE_NUMBER_VARIATION_PASSWORD
            else -> false
        }
    }

    /**
     * Fields with no input type (terminals, games) turn every composing update into key presses,
     * which would type each live update again. There the words are typed once, at the end.
     */
    fun showsLiveTextInField(inputType: Int): Boolean = inputType != InputType.TYPE_NULL

    /** The editor action the enter key should perform, or null when it should type a new line. */
    fun enterAction(imeOptions: Int): Int? {
        if (imeOptions and EditorInfo.IME_FLAG_NO_ENTER_ACTION != 0) return null
        val action = imeOptions and EditorInfo.IME_MASK_ACTION
        return if (action == EditorInfo.IME_ACTION_NONE || action == EditorInfo.IME_ACTION_UNSPECIFIED) null else action
    }

    /**
     * After an app restarts input mid-dictation the live text is usually left in the field as
     * ordinary text. Returns how many characters before the cursor to remove so the next update
     * replaces it instead of typing the words twice; 0 when the field no longer ends with it.
     */
    fun staleLiveTextLength(beforeCursor: CharSequence?, lastPartial: String): Int =
        if (lastPartial.isNotEmpty() && beforeCursor != null && beforeCursor.toString() == lastPartial) lastPartial.length else 0
}
