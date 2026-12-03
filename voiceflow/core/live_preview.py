"""Revisioned display hints for batch ASR; stable does not mean provider-final."""


class TranscriptPreview:
    def __init__(self):
        self._previous = []
        self._revision = 0

    def finish(self) -> dict:
        self._revision += 1
        return {"segment_id": "utterance", "revision": self._revision, "is_final": True}

    def update(self, text: str, end_sample: int) -> dict:
        words = text.split()
        common = 0
        for before, after in zip(self._previous, words):
            if before != after:
                break
            common += 1
        # Leave a correction tail even when successive hypotheses agree.
        stable_count = max(0, min(common, len(words) - 2))
        self._previous = words
        self._revision += 1
        return {
            "segment_id": "utterance", "revision": self._revision,
            "is_final": False, "end_sample": end_sample,
            "stable_text": " ".join(words[:stable_count]),
            "provisional_text": " ".join(words[stable_count:]),
        }
