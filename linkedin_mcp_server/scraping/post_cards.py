"""Match rendered posts to their own permalinks within one page read."""

from __future__ import annotations

from collections import Counter
import json
import re
from typing import Any, Literal, TypedDict
from urllib.parse import urlsplit

from linkedin_mcp_server.core.exceptions import InvalidReferenceError
from linkedin_mcp_server.scraping.identifiers import normalize_post_url
from linkedin_mcp_server.scraping.text import filter_linkedin_noise_lines

# Extend the existing root read. A nested article may be a reshare, and
# ordinary body anchors can link to an entirely different post.
CARD_READ_JS = r"""
                const cards = [];
                if (root && root.matches('main')) {
                    const wrapper = 'article,[data-urn^="urn:li:activity:"],[data-urn^="urn:li:share:"],[data-urn^="urn:li:ugcPost:"],[data-id^="urn:li:activity:"],[data-id^="urn:li:share:"],[data-id^="urn:li:ugcPost:"]';
                    const visible = node => node.getClientRects().length &&
                        getComputedStyle(node).visibility === 'visible';
                    for (const card of root.querySelectorAll(wrapper + ',[role="listitem"]')) {
                        if (cards.length >= 50) break;
                        if (card.parentElement.closest(wrapper + ',nav,footer,aside') || !visible(card)) continue;
                        if (!card.matches(wrapper) &&
                            (card.querySelector(wrapper) || card.parentElement.closest('[role="listitem"]'))) continue;
                        if (card.querySelector(wrapper + ',[role="listitem"],textarea,[contenteditable="true"],[role="textbox"]') ||
                            card.closest('[contenteditable="true"],[role="textbox"]')) continue;
                        const own = el => !el.closest('nav,footer,aside') && visible(el) &&
                            el.closest(wrapper + ',[role="listitem"]') === card;
                        const ids = ['data-urn', 'data-id'].map(k => card.getAttribute(k))
                            .filter(id => id && id.startsWith('urn:li:'));
                        const keys = new Set();
                        for (const el of [card, ...card.querySelectorAll('[componentkey^="update-card-focus"]')]) {
                            if (!own(el)) continue;
                            const key = (el.getAttribute('componentkey') || '')
                                .match(/^update-card-focus([A-Za-z0-9_-]{20,64})FeedType_/);
                            if (key) keys.add(key[1]);
                            if (keys.size > 1) break;
                        }
                        for (const time of card.querySelectorAll('time')) {
                            const link = time.closest('a[href]');
                            if (link && card.contains(link) && own(time)) ids.push(link.href);
                            if (ids.length > 3) break;
                        }
                        if (!ids.length && !keys.size && !card.matches('article')) continue;
                        const excerpt = Array.from((card.innerText || '').trim().slice(0, 962)).slice(0, 480).join('');
                        if (excerpt) cards.push({excerpt, ids, keys: [...keys]});
                    }
                }
                return { source, text, references, cards };
"""

_URN = re.compile(r"urn:li:(?:activity|share|ugcPost):[0-9]{10,30}")
_SLUG_ID = re.compile(r"(?:^|-)(activity|share|ugcPost)-([0-9]+)(?=-|$)")
_KEY = re.compile(r"TranslationState-(?:null)?([A-Za-z0-9_-]{20,64})")
_REACTION = re.compile(r"(?:confirmedReactionState|reactionState)-(urn:li:.+)")
# Only flat, bounded lists of states. Never match two adjacent arrays, or
# a card key in one document to an arbitrary ID later in the listing.
_STATE_LIST = re.compile(r"\[[^\[\]]{1,2048}\]")


class PostCard(TypedDict):
    excerpt: str
    permalink: str | None
    identity_status: Literal["verified", "unresolved"]


class PostKeys:
    """Opaque key associations from the same responses already read for links."""

    def __init__(self) -> None:
        self._ids: dict[str, str | None] = {}
        self._incomplete = False

    def invalidate(self) -> None:
        """An unread response could contradict a key that already matched."""
        self._incomplete = True

    def add(self, text: str) -> None:
        if self._incomplete or "TranslationState-" not in text:
            return
        if len(text) > 8_000_000:
            self.invalidate()
            return
        for match in _STATE_LIST.finditer(text):
            block = match[0]
            if "TranslationState-" not in block:
                continue
            try:
                states = json.loads(block.replace(r"\"", '"'))
            except (ValueError, RecursionError):
                continue
            key = None
            for state in states:
                value = state.get("id") if isinstance(state, dict) else None
                if not isinstance(value, str):
                    key = None
                    continue
                if value.startswith("TranslationState-"):
                    translation = _KEY.fullmatch(value)
                    key = translation[1] if translation else None
                elif key and (reaction := _REACTION.fullmatch(value)):
                    urn = reaction[1]
                    if not _URN.fullmatch(urn) or self._ids.setdefault(key, urn) != urn:
                        self._ids[key] = None
                    if len(self._ids) > 256:
                        self.invalidate()
                        return
                else:
                    key = None

    def lookup(self, key: str) -> str | None:
        return None if self._incomplete else self._ids.get(key)


def _identity(value: str) -> str | None:
    if len(value) > 1024:
        return None
    if _URN.fullmatch(value):
        return value
    try:
        path = urlsplit(normalize_post_url(value)).path
    except (InvalidReferenceError, ValueError):
        return None
    if path.startswith("/posts/"):
        matches = _SLUG_ID.findall(path.removeprefix("/posts/").rstrip("/"))
        if len(matches) != 1:
            return None
        urn = f"urn:li:{matches[0][0]}:{matches[0][1]}"
    else:
        urn = path.removeprefix("/feed/update/").rstrip("/")
    return urn if _URN.fullmatch(urn) else None


def rendered_posts(
    raw: dict[str, Any], page_text: str, keys: PostKeys, limit: int = 50
) -> list[PostCard]:
    """Return only excerpts present in the visible, retained section text."""
    candidates = []
    counts: Counter[str | None] = Counter()
    for card in raw.get("cards", [])[:50]:
        identities = {_identity(value) for value in card["ids"]}
        identities.update(keys.lookup(key) for key in card["keys"])
        counts.update(identities)
        candidates.append((card, identities))

    result: list[PostCard] = []
    for card, identities in candidates[:limit]:
        excerpt = filter_linkedin_noise_lines(card["excerpt"][:480])
        if not excerpt or excerpt not in page_text:
            continue
        urn = (
            next(iter(identities))
            if len(identities) == 1 and len(card["keys"]) <= 1
            else None
        )
        if counts[urn] > 1:
            urn = None
        result.append(
            {
                "excerpt": excerpt,
                "permalink": f"/feed/update/{urn}/" if urn else None,
                "identity_status": "verified" if urn else "unresolved",
            }
        )
    return result
