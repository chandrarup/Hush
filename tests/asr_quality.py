"""Transcript quality scoring for the expanded ASR benchmark set.

WER uses a normalizer that treats spoken and written forms as equal where a
dictation tool may legitimately render either: numbers, times, symbols spoken
as words ("dash m" / "-m", "dot com" / ".com"), and code identifiers
("get_user_profile" / "get user profile", "userId" / "user id").
"""

from __future__ import annotations

import re

_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
         "fourteen fifteen sixteen seventeen eighteen nineteen").split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
FILLERS = {"um", "uh", "er", "ah", "hmm", "erm", "uhm"}
FILLER_PHRASES = ("you know",)


def _int_words(value: int) -> str:
    if value < 20:
        return _ONES[value]
    if value < 100:
        tens, ones = divmod(value, 10)
        return _TENS[tens] + ("" if not ones else " " + _ONES[ones])
    if value < 1000:
        hundreds, rest = divmod(value, 100)
        return _ONES[hundreds] + " hundred" + ("" if not rest else " " + _int_words(rest))
    if value < 1_000_000:
        thousands, rest = divmod(value, 1000)
        return _int_words(thousands) + " thousand" + ("" if not rest else " " + _int_words(rest))
    return " ".join(_ONES[int(digit)] for digit in str(value))


def _split_identifier(match: re.Match) -> str:
    word = match.group(0)
    word = word.replace("_", " ")
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", word)


def normalize(text: str) -> list[str]:
    text = re.sub(r"\b\w*(?:_\w+|[a-z][A-Z])\w*\b", _split_identifier, text)
    text = text.casefold()
    text = re.sub(r"([\w.]+)@([\w-]+)\.(\w+)", lambda m: f"{m.group(1)} at {m.group(2)} dot {m.group(3)}", text)
    text = re.sub(r"\bp\.?\s?m\b\.?", " pm ", text)
    text = re.sub(r"\ba\.?\s?m\b\.?", " am ", text)
    text = re.sub(r"(?<=\w)\.(?=[a-z])", " dot ", text)
    text = re.sub(r"(?<=\w)/(?=\w)", " slash ", text)
    text = re.sub(r"(?<=[a-z]):(?=[a-z])", " colon ", text)
    text = re.sub(r"(?:^|(?<=\s))--(?=\w)", "dash dash ", text)
    text = re.sub(r"(?:^|(?<=\s))-(?=\w)", "dash ", text)
    text = re.sub(r"(?<=[a-z])-(?=[a-z])", " dash ", text)
    text = re.sub(r"(\d+):00\b", r"\1", text)
    text = re.sub(r"\$(\d[\d,]*)(?:\.(\d\d))?", lambda m: f"{m.group(1)} dollars" + (f" and {m.group(2)} cents" if m.group(2) else ""), text)
    text = re.sub(r"€\s?(\d+)", r"\1 euros", text)
    text = re.sub(r"(\d),(\d{3})", r"\1\2", text)
    text = re.sub(r"(\d+)\.(\d+)", lambda m: f"{m.group(1)} point {' '.join(m.group(2))}", text)
    text = re.sub(r"(\d+)\s?%", r"\1 percent", text)
    text = re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", text)
    text = re.sub(r"(\d+)(pm|am|ms|s)\b", r"\1 \2", text)
    text = re.sub(r"\d+", lambda m: f" {_int_words(int(m.group()))} ", text)
    text = text.replace("milliseconds", "millisecond").replace("millicores", "millicore")
    text = re.sub(r"\bstand ?up\b", "standup", text)
    text = re.sub(r"[^\w\s']", " ", text)
    return text.split()


def wer(reference: str, hypothesis: str) -> float | None:
    ref, hyp = normalize(reference), normalize(hypothesis)
    if not ref:
        return None
    previous = list(range(len(hyp) + 1))
    for i, ref_word in enumerate(ref, start=1):
        current = [i] + [0] * len(hyp)
        for j, hyp_word in enumerate(hyp, start=1):
            current[j] = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ref_word != hyp_word))
        previous = current
    return round(previous[-1] / len(ref), 4)


def content_wer(reference: str, hypothesis: str, expected_clean: str | list[str] | None = None) -> float | None:
    """Recognition accuracy independent of cleanup style.

    Fillers are dropped from both sides, and when the clip has a cleaned
    reference (self-corrections applied) the better of the two scores counts,
    so a model that applies "scratch that" is not penalised for it.
    """
    def strip(text: str) -> str:
        words = [w for w in normalize(text) if w not in FILLERS]
        return re.sub(r"\byou know\b", " ", " ".join(words))

    cleaned = [expected_clean] if isinstance(expected_clean, str) else (expected_clean or [])
    scores = [wer(strip(reference), strip(hypothesis))]
    scores += [wer(strip(option), strip(hypothesis)) for option in cleaned]
    scores = [s for s in scores if s is not None]
    return min(scores) if scores else None


def fillers_left(text: str) -> list[str]:
    words = normalize(text)
    found = [word for word in words if word in FILLERS]
    joined = " ".join(words)
    return found + [phrase for phrase in FILLER_PHRASES if f" {phrase} " in f" {joined} "]


def _squash(text: str) -> str:
    return re.sub(r"[\s_\-]", "", text.casefold())


def keyword_hits(text: str, keywords: list[str]) -> dict[str, bool]:
    squashed = _squash(text)
    return {keyword: _squash(keyword) in squashed for keyword in keywords}


def entity_hits(text: str, patterns: list[str]) -> dict[str, bool]:
    lowered = text.casefold()
    return {pattern: re.search(pattern, lowered) is not None for pattern in patterns}


def phrase_checks(text: str, must_include: list[str], must_exclude: list[str]) -> dict[str, bool]:
    joined = f" {' '.join(normalize(text))} "
    results = {f"+{p}": f" {' '.join(normalize(p))} " in joined for p in must_include}
    results.update({f"-{p}": f" {' '.join(normalize(p))} " not in joined for p in must_exclude})
    return results


def leaked_words(text: str, other_references: list[str], own_reference: str) -> list[str]:
    own = set(normalize(own_reference))
    hyp = set(normalize(text))
    leaks: set[str] = set()
    for other in other_references:
        leaks |= {w for w in normalize(other) if len(w) > 3 and w not in own} & hyp
    return sorted(leaks)


def looks_structured(text: str) -> bool:
    """True when list dictation came back as a list (newlines with bullets or numbers)."""
    return bool(re.search(r"(^|\n)\s*(?:[-*•]|\d+[.)])\s+\S", text)) and text.count("\n") >= 2


def score(item: dict, raw: str, final: str) -> dict:
    """All quality checks for one turn. ``final`` is the text Hush would type."""
    out: dict = {}
    if item.get("expect_empty"):
        out["hallucination"] = bool(final.strip() or raw.strip())
        return out
    out["wer_raw"] = wer(item["reference"], raw)
    out["wer_final"] = wer(item["reference"], final)
    out["content_wer_raw"] = content_wer(item["reference"], raw, item.get("expected_clean"))
    out["content_wer_final"] = content_wer(item["reference"], final, item.get("expected_clean"))
    if item.get("expected_clean"):
        options = item["expected_clean"] if isinstance(item["expected_clean"], list) else [item["expected_clean"]]
        out["wer_vs_clean"] = min(wer(option, final) for option in options)
    out["fillers_left"] = len(fillers_left(final))
    if item.get("keywords"):
        hits = keyword_hits(final, item["keywords"])
        out["keyword_accuracy"] = round(sum(hits.values()) / len(hits), 4)
        out["keywords_missed"] = [k for k, ok in hits.items() if not ok]
    if item.get("entities"):
        hits = entity_hits(final, item["entities"])
        out["entity_accuracy"] = round(sum(hits.values()) / len(hits), 4)
        out["entities_missed"] = [k for k, ok in hits.items() if not ok]
    if item.get("must_include") or item.get("must_exclude"):
        checks = phrase_checks(final, item.get("must_include", []), item.get("must_exclude", []))
        out["correction_checks_passed"] = round(sum(checks.values()) / len(checks), 4)
        out["correction_checks_failed"] = [k for k, ok in checks.items() if not ok]
    if item.get("list_items"):
        out["list_structured"] = looks_structured(final)
        out["list_items_present"] = all(
            f" {' '.join(normalize(i))} " in f" {' '.join(normalize(final))} " for i in item["list_items"])
    return out
