package app.hush.android

import org.junit.Assert.*
import org.junit.Test

class BubbleLogicTest {
    private fun insert(existing: CharSequence?, start: Int, end: Int, dictated: String, hint: Boolean = false) =
        BubbleLogic.insertAtSelection(existing, hint, start, end, dictated)

    @Test fun textGoesInAtTheCursor() {
        assertEquals(BubbleLogic.Insertion("Hello big world", 10), insert("Hello world", 6, 6, "big "))
    }

    @Test fun selectedTextIsReplaced() {
        assertEquals(BubbleLogic.Insertion("Hello there world", 12), insert("Hello big world", 6, 10, "there "))
    }

    @Test fun backwardsSelectionIsReplacedToo() {
        assertEquals(BubbleLogic.Insertion("Hello there world", 12), insert("Hello big world", 10, 6, "there "))
    }

    @Test fun unknownSelectionAppends() {
        assertEquals(BubbleLogic.Insertion("Hello world again ", 18), insert("Hello world ", -1, -1, "again "))
    }

    @Test fun selectionPastTheEndAppends() {
        assertEquals(BubbleLogic.Insertion("Hiyou ", 6), insert("Hi", 40, 40, "you "))
    }

    @Test fun cursorAtStartAndEnd() {
        assertEquals(BubbleLogic.Insertion("Well hello", 5), insert("hello", 0, 0, "Well "))
        assertEquals(BubbleLogic.Insertion("hello there ", 12), insert("hello ", 6, 6, "there "))
    }

    @Test fun hintTextCountsAsEmpty() {
        assertEquals(BubbleLogic.Insertion("Buy milk ", 9), insert("Message", 7, 7, "Buy milk ", hint = true))
        assertEquals(BubbleLogic.Insertion("Buy milk ", 9), insert("Message", -1, -1, "Buy milk ", hint = true))
    }

    @Test fun emptyOrMissingTextBecomesTheDictation() {
        assertEquals(BubbleLogic.Insertion("Buy milk ", 9), insert(null, -1, -1, "Buy milk "))
        assertEquals(BubbleLogic.Insertion("Buy milk ", 9), insert("", 0, 0, "Buy milk "))
    }

    @Test fun passwordAndVeryLongFieldsArePastedInto() {
        assertTrue(BubbleLogic.rewritesField(password = false, existingLength = 120))
        assertFalse(BubbleLogic.rewritesField(password = true, existingLength = 8))
        assertFalse(BubbleLogic.rewritesField(password = false, existingLength = BubbleLogic.MAX_REWRITE_CHARS + 1))
    }

    @Test fun theCommitRulesAreTheKeyboardsRules() {
        // The bubble inserts what KeyboardLogic.textToCommit returns: final first, partial as fallback, no space in passwords.
        assertEquals(BubbleLogic.Insertion("Note: call Sam. ", 16), insert("Note: ", 6, 6, KeyboardLogic.textToCommit("call Sam.", "call sam")!!))
        assertEquals(BubbleLogic.Insertion("Note: call sam ", 15), insert("Note: ", 6, 6, KeyboardLogic.textToCommit(null, "call sam")!!))
        assertEquals("call sam", KeyboardLogic.textToCommit(null, "call sam", password = true))
    }

    @Test fun previewKeepsTheNewestWords() {
        assertEquals("schedule a meeting", BubbleLogic.preview("schedule a meeting"))
        val long = "one two three four five six seven eight nine ten eleven twelve"
        val shown = BubbleLogic.preview(long)
        assertTrue(shown.startsWith("…"))
        assertTrue(shown.endsWith("eleven twelve"))
        assertTrue(shown.length <= 41)
    }

    @Test fun enabledServiceIsFoundInTheSetting() {
        val pkg = "app.hush.android"; val cls = "app.hush.android.HushBubbleService"
        assertTrue(BubbleLogic.isServiceEnabled("com.a/com.a.B:app.hush.android/app.hush.android.HushBubbleService", pkg, cls))
        assertTrue(BubbleLogic.isServiceEnabled("app.hush.android/.HushBubbleService", pkg, cls))
        assertFalse(BubbleLogic.isServiceEnabled("app.hush.android/.HushKeyboardService:com.a/com.a.B", pkg, cls))
        assertFalse(BubbleLogic.isServiceEnabled(null, pkg, cls))
        assertFalse(BubbleLogic.isServiceEnabled("", pkg, cls))
    }

    @Test fun ownKeyboardIsRecognised() {
        assertTrue(BubbleLogic.isOwnKeyboard("app.hush.android/.HushKeyboardService", "app.hush.android"))
        assertFalse(BubbleLogic.isOwnKeyboard("com.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME", "app.hush.android"))
        assertFalse(BubbleLogic.isOwnKeyboard("app.hush.android.other/.Ime", "app.hush.android"))
        assertFalse(BubbleLogic.isOwnKeyboard(null, "app.hush.android"))
    }

    @Test fun smallMovementIsAHoldAndLargeIsADrag() {
        assertFalse(BubbleLogic.isDrag(5f, 5f, 16))
        assertFalse(BubbleLogic.isDrag(0f, 16f, 16))
        assertTrue(BubbleLogic.isDrag(0f, 17f, 16))
        assertTrue(BubbleLogic.isDrag(-14f, 14f, 16))
    }

    @Test fun buttonRestsInTheKeyboardsTopStripAtTheRightEnd() {
        // 1080x2400 screen, keyboard from y=1500, 144px button in a 132px strip, 6px from the edge.
        assertEquals(1080 - 144 - 6, BubbleLogic.restLeft(1080, 1080, 144, 6))
        assertEquals(1500 + (132 - 144) / 2, BubbleLogic.restTop(2400, 1500, 144, 132))
        // The button starts inside the keyboard, not above it.
        assertTrue(BubbleLogic.restTop(2400, 1500, 120, 132) >= 1500)
    }

    @Test fun narrowerKeyboardWindowIsFollowed() {
        assertEquals(900 - 144 - 6, BubbleLogic.restLeft(1080, 900, 144, 6))
        // Unknown or impossible right edge: use the screen's.
        assertEquals(1080 - 144 - 6, BubbleLogic.restLeft(1080, 0, 144, 6))
        assertEquals(1080 - 144 - 6, BubbleLogic.restLeft(1080, 5000, 144, 6))
    }

    @Test fun fullScreenKeyboardBoundsFallBackToAUsualHeight() {
        assertEquals(1440, BubbleLogic.keyboardTopOrUsual(2400, 0))
        assertEquals(1440, BubbleLogic.keyboardTopOrUsual(2400, 2400))
        assertEquals(1500, BubbleLogic.keyboardTopOrUsual(2400, 1500))
        assertEquals(1440 - 6, BubbleLogic.restTop(2400, 0, 144, 132))
    }

    @Test fun rememberedOffsetMovesTheButton() {
        assertEquals(700, BubbleLogic.moved(850, -150, 1080, 144))
        assertEquals(850, BubbleLogic.moved(850, 0, 1080, 144))
        assertEquals(0, BubbleLogic.moved(850, -850, 1080, 144))
        assertEquals(936, BubbleLogic.moved(850, 86, 1080, 144))
    }

    @Test fun offsetThatWouldLeaveTheScreenIsForgotten() {
        assertNull(BubbleLogic.moved(850, 500, 1080, 144))
        assertNull(BubbleLogic.moved(850, 87, 1080, 144))
        assertNull(BubbleLogic.moved(850, -2000, 1080, 144))
    }

    @Test fun pillSitsAboveTheKeyboardAndTheButton() {
        assertEquals(1476, BubbleLogic.pillBottom(1500, 1494, 18))   // button in the strip: above it and the keyboard edge
        assertEquals(1482, BubbleLogic.pillBottom(1500, 1700, 18))   // button dragged down onto the keys: above the keyboard
        assertEquals(782, BubbleLogic.pillBottom(1500, 800, 18))     // button dragged up: above the button
    }

    @Test fun oneTapStartsAndTheNextStops() {
        var phase = BubbleLogic.Phase.IDLE
        phase = BubbleLogic.next(phase, BubbleLogic.Event.TAP); assertEquals(BubbleLogic.Phase.LISTENING, phase)
        phase = BubbleLogic.next(phase, BubbleLogic.Event.TAP); assertEquals(BubbleLogic.Phase.FINISHING, phase)
        phase = BubbleLogic.next(phase, BubbleLogic.Event.SETTLED); assertEquals(BubbleLogic.Phase.IDLE, phase)
    }

    @Test fun tapsWhileFinishingAreIgnored() {
        assertEquals(BubbleLogic.Phase.FINISHING, BubbleLogic.next(BubbleLogic.Phase.FINISHING, BubbleLogic.Event.TAP))
        assertEquals(BubbleLogic.Phase.FINISHING, BubbleLogic.next(BubbleLogic.Phase.FINISHING, BubbleLogic.Event.AUTO_STOP))
    }

    @Test fun autoStopOnlyEndsAListeningDictation() {
        assertEquals(BubbleLogic.Phase.FINISHING, BubbleLogic.next(BubbleLogic.Phase.LISTENING, BubbleLogic.Event.AUTO_STOP))
        assertEquals(BubbleLogic.Phase.IDLE, BubbleLogic.next(BubbleLogic.Phase.IDLE, BubbleLogic.Event.AUTO_STOP))
    }

    @Test fun settlingAlwaysReturnsToIdle() {
        for (phase in BubbleLogic.Phase.values()) assertEquals(BubbleLogic.Phase.IDLE, BubbleLogic.next(phase, BubbleLogic.Event.SETTLED))
        assertEquals(60_000L, BubbleLogic.MAX_RECORDING_MS)
    }
}
