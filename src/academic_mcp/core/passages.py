"""Bind indexed passages to a particular article text revision."""

from .. import text_cache


def align_hit(hit: dict, article) -> dict:
    """Return usable offsets only when verified against the current text.

    Legacy ft-cache hits and stale article chunks may use another extraction.
    Recover a unique snippet in current text, or omit offsets and keep the hit
    available for discovery. Never silently reinterpret old coordinates.
    """
    result = dict(hit)
    result.update(char_start=None, char_end=None, offsets_valid=False, passage_id=None)
    if article is None:
        return result
    text = article.text
    revision = text_cache.content_hash(text)
    start, end = hit.get("char_start"), hit.get("char_end")
    if not (hit.get("content_hash") == revision and isinstance(start, int)
            and isinstance(end, int) and 0 <= start < end <= len(text)):
        snippet = (hit.get("snippet") or "").split("\n\n", 1)[-1].strip()
        if len(snippet) < 20:
            return result
        start = text.find(snippet)
        if start < 0 or text.find(snippet, start + 1) >= 0:
            return result
        end = start + len(snippet)
    result.update(char_start=start, char_end=end, offsets_valid=True, content_hash=revision,
                  passage_id=f"{text_cache._cache_key(article.doi)}:{revision}:{start}:{end}")
    return result
