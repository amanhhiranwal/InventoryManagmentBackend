"""One way to compare people's names.

Older orders and every proforma invoice carry the person they are assigned to
only as a name, and the bell and the customer's owner find the person by it,
while the rules that stop one person taking another's name compare names too.
If those places compared them differently - one in Python, one in the
database, one lower-casing and one not - a name could pass the guard and still
match, which is how a "Turkish dotted I" got past a check that the database
then read as an ordinary "i". So every place that compares a name uses this.

Two names are the same when they are the same after Unicode compatibility
folding (full-width letters become ordinary ones), case folding, removing the
invisible characters that look like nothing (zero-width spaces and joiners,
control characters) and collapsing any run of spaces - however it was typed.
"""

import unicodedata

#: Characters that draw nothing but are not "format" or "control" characters, so
#: they have to be named: the Hangul and Khmer fillers, the combining grapheme
#: joiner, and the variation selectors.
INVISIBLE = frozenset(
    {"\u034f", "\u115f", "\u1160", "\u17b4", "\u17b5", "\u3164", "\uffa0"}
    | {chr(code) for code in range(0xFE00, 0xFE10)}
    | {chr(code) for code in range(0xE0100, 0xE01F0)}
)


def _folded(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def name_key(*parts) -> str:
    """The comparable form of a name, or of a first and last name together."""

    text = _folded(" ".join(str(part or "") for part in parts))

    # Zero-width space/joiners, control characters and the fillers above read as
    # nothing on the screen and would otherwise make "Anil" and "Ani\u200bl"
    # two different people.
    text = "".join(
        character
        for character in text
        if character not in INVISIBLE
        and (unicodedata.category(character) not in ("Cf", "Cc") or character.isspace())
    )

    # Folded again after the strip and after the case fold: removing a character
    # can leave two marks side by side that now compose, and case folding can
    # produce characters that were not there.
    text = _folded(_folded(text).casefold())

    return " ".join(text.split())
