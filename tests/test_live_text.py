"""Live insertion: partial text is typed while speaking, then replaced once."""

import time

from voiceflow.core.live_text import LiveTextWriter, live_safe_text


class FakeField:
    """A text field that records what a typist does to it."""

    def __init__(self):
        self.text = ""
        self.focus = 1
        self.deleted = 0
        self.fail_typing = False

    def type_text(self, text):
        if self.fail_typing:
            return False
        self.text += text
        return True

    def delete_backward(self, count):
        self.deleted += count
        self.text = self.text[: len(self.text) - count]
        return True

    def focus_token(self):
        return self.focus


def _settle(writer, expected, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and writer.typed_text != expected:
        time.sleep(0.005)


def test_partials_extend_the_text_without_retyping_the_shared_start():
    field = FakeField()
    writer = LiveTextWriter(field)
    writer.update("hello")
    _settle(writer, "hello")
    writer.update("hello world")
    _settle(writer, "hello world")
    assert field.text == "hello world"
    assert field.deleted == 0
    writer.cancel()


def test_a_revised_partial_deletes_only_the_changed_end():
    field = FakeField()
    writer = LiveTextWriter(field)
    writer.update("send it to John")
    _settle(writer, "send it to John")
    writer.update("send it to Joan today")
    _settle(writer, "send it to Joan today")
    assert field.text == "send it to Joan today"
    assert field.deleted == len("hn")
    writer.cancel()


def test_final_text_replaces_the_live_text_in_place():
    field = FakeField()
    field.text = "Dear team, "
    writer = LiveTextWriter(field)
    writer.update("um so the meeting is at 3 no wait 4")
    _settle(writer, "um so the meeting is at 3 no wait 4")
    assert writer.finish("The meeting is at 4.") is True
    assert field.text == "Dear team, The meeting is at 4."


def test_text_that_was_there_before_is_never_deleted():
    field = FakeField()
    field.text = "KEEP"
    writer = LiveTextWriter(field)
    writer.update("abc")
    _settle(writer, "abc")
    assert writer.finish("") is True
    assert field.text == "KEEP"


def test_focus_change_stops_editing_and_reports_it():
    field = FakeField()
    writer = LiveTextWriter(field)
    writer.update("first words")
    _settle(writer, "first words")
    field.focus = 2
    assert writer.finish("First words.") is False
    assert field.text == "first words"
    assert field.deleted == 0


def test_typing_failure_falls_back_to_normal_insertion():
    field = FakeField()
    writer = LiveTextWriter(field)
    writer.update("hello")
    _settle(writer, "hello")
    field.fail_typing = True
    assert writer.finish("Hello there.") is False
    assert writer.detached is True


def test_nothing_typed_live_leaves_the_final_text_to_normal_insertion():
    field = FakeField()
    writer = LiveTextWriter(field)
    assert writer.finish("Hello.") is False
    assert field.text == "" and field.deleted == 0
    assert writer.detached is False


def test_empty_final_with_nothing_typed_is_a_clean_no_op():
    field = FakeField()
    field.text = "KEEP"
    writer = LiveTextWriter(field)
    assert writer.finish("") is True
    assert field.text == "KEEP" and field.deleted == 0


def test_updates_after_finish_are_ignored():
    field = FakeField()
    writer = LiveTextWriter(field)
    writer.update("done")
    _settle(writer, "done")
    assert writer.finish("Done.") is True
    writer.update("late partial")
    time.sleep(0.05)
    assert field.text == "Done."


def test_updates_after_cancel_are_ignored_and_typed_text_stays():
    field = FakeField()
    writer = LiveTextWriter(field)
    writer.update("kept words")
    _settle(writer, "kept words")
    writer.cancel()
    writer.update("late partial")
    time.sleep(0.05)
    assert field.text == "kept words" and field.deleted == 0


def test_writer_never_deletes_more_than_it_typed():
    class GuardedField(FakeField):
        own = 0  # Characters on screen that the writer itself typed.

        def type_text(self, text):
            self.own += len(text)
            return super().type_text(text)

        def delete_backward(self, count):
            assert count <= self.own, "the writer tried to delete text it did not type"
            self.own -= count
            return super().delete_backward(count)

    field = GuardedField()
    field.text = "BEFORE "
    writer = LiveTextWriter(field)
    for partial in ("one", "one two", "won too three", "x", "a much longer sentence here"):
        writer.update(partial)
        _settle(writer, partial)
    assert writer.finish("Completely different final text.") is True
    assert field.text == "BEFORE Completely different final text."


def test_live_text_drops_punctuation_that_editors_rewrite():
    assert live_safe_text("so I was thinking...") == "so I was thinking"
    assert live_safe_text("  two   spaces ") == "two spaces"
    assert live_safe_text("wait -- no") == "wait , no"
