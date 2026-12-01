"""Chinese through a hardware keyboard: what to key, and which candidate of the keyboard's bar to take.

Measured on an iPhone with the system pinyin keyboard (issue #8): the whole phrase keyed at once gives the
best first candidate; Space takes the first candidate; a number key does not pick one; a candidate that covers
only the start of the phrase leaves the rest composing with a new bar. So the rest is always read from the
screen: every commit is a candidate whose text is the next characters wanted, and nothing is guessed.
"""

import re

from pypinyin import lazy_pinyin

HAN = r"㐀-䶿一-鿿"
# The pinyin keyboard gives ASCII punctuation from a hardware keyboard; the full-width marks are keyed as these.
MARKS = dict(zip("，。？！：；（）、“”‘’《》…—", ",.?!:;(),\"\"''<>.-", strict=True))
PIECES = 8  # characters keyed before the bar is read: a longer run of syllables is rarely one candidate


def runs(text):
    """The text as [("han" | "latin" | "plain", piece)], and the characters no keyboard here can make.

    "latin": a run of ASCII letters, which a pinyin keyboard would compose, so it needs the English one;
    "plain": other ASCII, which goes in as it is. Full-width punctuation becomes its ASCII mark.
    """
    out, dropped = [], []
    text = "".join(MARKS.get(c, c) for c in text)
    for piece in re.findall(rf"[{HAN}]+|[A-Za-z]+|[^{HAN}A-Za-z]", text):
        if re.match(rf"[{HAN}]", piece):
            out += [
                ("han", piece[i : i + PIECES]) for i in range(0, len(piece), PIECES)
            ]
        elif piece.isalpha() and piece.isascii():
            out.append(("latin", piece))
        elif piece.isascii() and (piece.isprintable() or piece == "\n"):
            if out and out[-1][0] == "plain":
                out[-1] = ("plain", out[-1][1] + piece)
            else:
                out.append(("plain", piece))
        else:
            dropped.append(piece)
    return out, dropped


def letters(han):
    """The keys for Chinese characters: toneless pinyin, ü as v, syllables run together."""
    return "".join(lazy_pinyin(han)).replace("ü", "v")


def keyboard(tokens):
    """The on-screen keyboard's language from what is written on it: "pinyin", "english", "other" or None."""
    low = [t for t in tokens if t["top"] > 0.6]
    words = {t["text"].lower() for t in low}
    if words & {"空格", "拼", "换行", "拼音"}:
        return "pinyin"
    if words & {"空白", "改行", "かな"}:
        return "other"  # Japanese
    # The English space bar says "space" in some apps and nothing in others: letter keys with no other
    # language's marks are English.
    return "english" if len(words & set("qwertyuiopasdfghjklzxcvbnm")) >= 5 else None


def candidates(tokens):
    """The candidate bar, left to right: the line of text just above the keyboard's top row of letters."""
    top_row = [
        t for t in tokens if t["text"].lower() in set("qwertyuiop") and t["top"] > 0.4
    ]
    if len(top_row) < 4:
        return []
    keys = sorted(t["top"] for t in top_row)[len(top_row) // 2]
    bar = [
        t
        for t in tokens
        if 0.03 <= keys - t["top"] <= 0.085 and re.search(rf"[{HAN}]", t["text"])
    ]
    return sorted(bar, key=lambda t: t["left"])


def choose(bar, wanted):
    """The candidate to take for the characters still wanted: (index, token) of the longest that starts them."""
    best = None
    for i, token in enumerate(bar):
        text = token["text"]
        if wanted.startswith(text) and (
            best is None or len(text) > len(best[1]["text"])
        ):
            best = (i, token)
    return best
