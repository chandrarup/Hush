package app.hush.android

import android.text.InputType
import android.view.inputmethod.EditorInfo
import org.junit.Assert.*
import org.junit.Test

class KeyboardLogicTest {
    @Test fun finalTextGetsATrailingSpace() {
        assertEquals("Schedule a meeting. ", KeyboardLogic.textToCommit("Schedule a meeting.", "schedule a"))
    }

    @Test fun finalTextEndingInWhitespaceIsLeftAlone() {
        assertEquals("First line\n", KeyboardLogic.textToCommit("First line\n", ""))
        assertEquals("word ", KeyboardLogic.textToCommit("word ", ""))
    }

    @Test fun missingFinalFallsBackToTheLastLiveText() {
        assertEquals("schedule a meeting ", KeyboardLogic.textToCommit(null, "schedule a meeting"))
    }

    @Test fun emptyFinalStillKeepsWhatWasShown() {
        assertEquals("schedule a ", KeyboardLogic.textToCommit("", "schedule a"))
        assertEquals("schedule a ", KeyboardLogic.textToCommit("   ", "schedule a"))
    }

    @Test fun nothingHeardCommitsNothing() {
        assertNull(KeyboardLogic.textToCommit(null, ""))
        assertNull(KeyboardLogic.textToCommit("", ""))
        assertNull(KeyboardLogic.textToCommit(null, "  "))
    }

    @Test fun passwordFieldsGetNoAddedSpace() {
        assertEquals("hunter two", KeyboardLogic.textToCommit("hunter two", "", password = true))
        assertEquals("hunter", KeyboardLogic.textToCommit(null, "hunter", password = true))
    }

    @Test fun passwordVariationsAreRecognised() {
        val text = InputType.TYPE_CLASS_TEXT
        assertTrue(KeyboardLogic.isPassword(text or InputType.TYPE_TEXT_VARIATION_PASSWORD))
        assertTrue(KeyboardLogic.isPassword(text or InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD))
        assertTrue(KeyboardLogic.isPassword(text or InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS))
        assertTrue(KeyboardLogic.isPassword(InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_VARIATION_PASSWORD))
        assertFalse(KeyboardLogic.isPassword(text))
        assertFalse(KeyboardLogic.isPassword(text or InputType.TYPE_TEXT_VARIATION_EMAIL_ADDRESS))
        assertFalse(KeyboardLogic.isPassword(text or InputType.TYPE_TEXT_FLAG_MULTI_LINE))
        assertFalse(KeyboardLogic.isPassword(InputType.TYPE_CLASS_NUMBER))
        // The same variation bits mean something else outside the text class.
        assertFalse(KeyboardLogic.isPassword(InputType.TYPE_CLASS_PHONE or InputType.TYPE_TEXT_VARIATION_PASSWORD))
        assertFalse(KeyboardLogic.isPassword(InputType.TYPE_NULL))
    }

    @Test fun fieldsWithoutAnInputTypeGetNoLiveText() {
        assertFalse(KeyboardLogic.showsLiveTextInField(InputType.TYPE_NULL))
        assertTrue(KeyboardLogic.showsLiveTextInField(InputType.TYPE_CLASS_TEXT))
        assertTrue(KeyboardLogic.showsLiveTextInField(InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD))
    }

    @Test fun enterPerformsTheEditorActionWhenThereIsOne() {
        assertEquals(EditorInfo.IME_ACTION_SEND, KeyboardLogic.enterAction(EditorInfo.IME_ACTION_SEND))
        assertEquals(EditorInfo.IME_ACTION_SEARCH, KeyboardLogic.enterAction(EditorInfo.IME_ACTION_SEARCH or EditorInfo.IME_FLAG_NO_EXTRACT_UI))
        assertEquals(EditorInfo.IME_ACTION_DONE, KeyboardLogic.enterAction(EditorInfo.IME_ACTION_DONE))
    }

    @Test fun enterTypesANewLineOtherwise() {
        assertNull(KeyboardLogic.enterAction(EditorInfo.IME_ACTION_NONE))
        assertNull(KeyboardLogic.enterAction(EditorInfo.IME_ACTION_UNSPECIFIED))
        assertNull(KeyboardLogic.enterAction(EditorInfo.IME_ACTION_SEND or EditorInfo.IME_FLAG_NO_ENTER_ACTION))
    }

    @Test fun staleLiveTextIsRemovedOnlyWhenTheFieldStillEndsWithIt() {
        assertEquals(10, KeyboardLogic.staleLiveTextLength("schedule a", "schedule a"))
        assertEquals(0, KeyboardLogic.staleLiveTextLength("chedule a!", "schedule a"))
        assertEquals(0, KeyboardLogic.staleLiveTextLength(null, "schedule a"))
        assertEquals(0, KeyboardLogic.staleLiveTextLength("", ""))
    }
}
