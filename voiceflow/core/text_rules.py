"""Deterministic transcript cleanup for the ``medium`` tier.

Gemini SMART transcription already punctuates, drops most fillers, and applies
spoken self-corrections, so ``medium`` only needs a rule pass: residual
fillers, "scratch that" corrections, stutter repeats, casing, and turning
ordinal dictation ("First, ... Second, ...") into a numbered list. It runs in
well under 5 ms and never calls a network service; LLM rewriting is ``high``.
"""

from __future__ import annotations

import re

_FILLER = re.compile(r"(?:^|(?<=[\s,.;!?]))(?:u+m+|u+h+m*|e+r+m*|a+h+|h+m+)(?=$|[\s,.;!?])[,]?", re.I)
_PHRASE_FILLER = re.compile(r",?\s*\b(?:you know|i mean)\b,?", re.I)
_COMMA_LIKE = re.compile(r"(?:(?<=^)|(?<=[,.;!?]))\s*like\s*,", re.I)
_CORRECTION = re.compile(r"\b(?:actually\s+)?(?:scratch that|strike that|no wait|wait no)\b[,.]?\s*", re.I)
_REPEAT = re.compile(r"\b(\w+)(?:\s+\1\b)+", re.I)
_LIST_MARKER = re.compile(r"^(\s*(?:[-*•]|\d+[.)])\s+|)(.*)$")
_ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth")
_ORDINAL_ITEM = re.compile(
    r"(?:^|(?<=[.!?:;]\s))(?:" + "|".join(_ORDINALS) + r")(?:ly)?\s*[,:]\s*", re.I)


def _remove_disfluencies(text: str) -> str:
    text = " " + text.strip() + " "
    text = _PHRASE_FILLER.sub(",", text)
    text = _FILLER.sub(" ", text)
    text = re.sub(r"\s+,", ",", text)
    text = re.sub(r",(?:\s*,)+", ",", text)
    while (match := _CORRECTION.search(text)):
        before, after = text[:match.start()].rstrip(" ,"), text[match.end():]
        replacement = re.split(r"[,.;!?]", after, maxsplit=1)[0].split()
        segment_start = max(before.rfind(mark) for mark in ",.;!?") + 1
        segment = before[segment_start:].split()
        if replacement and len(replacement) <= 3 and len(segment) > len(replacement):
            # "at 4pm, no wait, 3pm": the correction replaces the trailing words only.
            kept = " ".join(segment[:-len(replacement)])
            text = before[:segment_start] + " " + kept + " " + after
        else:
            text = before[:segment_start] + " " + after
    text = _COMMA_LIKE.sub(" ", text)
    text = _REPEAT.sub(r"\1", text)
    text = re.sub(r"\s+([,.;!?])", r"\1", text)
    text = re.sub(r"([,;])(?:\s*[,;])+", r"\1", text)
    text = re.sub(r",\s*([.!?])", r"\1", text)
    text = re.sub(r"([.!?])(?:\s*[.!?,;])+", r"\1", text)
    text = re.sub(r"(^|[.!?]\s*)[,;]\s*", r"\1", text.strip())
    text = re.sub(r"^[\s.,;!?]+", "", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" ,;")
    text = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), text)
    if text and text[-1].isalnum():
        text += "."
    return text


def _format_ordinal_list(text: str) -> str:
    markers = list(_ORDINAL_ITEM.finditer(text))
    words = [m.group(0).strip(" ,:").lower().removesuffix("ly") for m in markers]
    if len(markers) < 2 or words[:2] != ["first", "second"]:
        return text
    intro = text[:markers[0].start()].strip().rstrip(".:;,")
    items = []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        item = text[marker.end():end].strip().rstrip(";")
        if not item:
            return text
        items.append(item[0].upper() + item[1:])
    lines = [f"{index}. {item}" for index, item in enumerate(items, start=1)]
    return "\n".join(([f"{intro}:"] if intro else []) + lines)


def rule_cleanup(text: str) -> str:
    if not text or not text.strip():
        return ""
    if "\n" in text.strip():
        # Already structured (Gemini SMART formats dictated lists): clean each line, keep the layout.
        lines = []
        for line in text.strip().splitlines():
            marker, body = _LIST_MARKER.match(line).groups()
            lines.append(marker + _remove_disfluencies(body).rstrip(".") if body.strip() else line.strip())
        return "\n".join(lines).replace(":.", ":")
    return _format_ordinal_list(_remove_disfluencies(text))
