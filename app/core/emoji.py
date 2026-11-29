"""Emoji avatar check (D18): is a string one emoji a profile can show instead of a picture?

The database stores no image file, so an avatar is a picture URL or this short string. The
check is made of explicit code point ranges (no dependency, no Unicode data file): every
code point must be a pictograph or one of the joiners and modifiers emoji are built with,
and at least one must be a pictograph. ASCII is excluded as a whole, which also excludes
keycaps (`1️⃣` starts with the digit) and any markup.
"""

AVATAR_EMOJI_MAX_CODE_POINTS = 16

ZERO_WIDTH_JOINER = 0x200D
VARIATION_SELECTOR_16 = 0xFE0F
_SKIN_TONES = (0x1F3FB, 0x1F3FF)
_REGIONAL_INDICATORS = (0x1F1E6, 0x1F1FF)
_TAGS = (0xE0020, 0xE007F)
# Tag characters are invisible copies of ASCII. They are accepted only in the one place
# emoji use them: after the black flag, closed by the cancel tag (England, Scotland, Wales).
_TAG_BASE = 0x1F3F4
_CANCEL_TAG = 0xE007F

# Blocks that hold emoji pictographs. Skin tones and regional indicators sit inside two of
# them and are told apart below.
_PICTOGRAPH_RANGES: tuple[tuple[int, int], ...] = (
    (0x203C, 0x203C),  # double exclamation mark
    (0x2049, 0x2049),  # exclamation question mark
    (0x2122, 0x2122),  # trade mark
    (0x2139, 0x2139),  # information
    (0x2190, 0x21FF),  # arrows
    (0x2300, 0x23FF),  # miscellaneous technical (watch, hourglass, media buttons)
    (0x24C2, 0x24C2),  # circled M
    (0x25A0, 0x25FF),  # geometric shapes
    (0x2600, 0x26FF),  # miscellaneous symbols
    (0x2700, 0x27BF),  # dingbats
    (0x2900, 0x297F),  # supplemental arrows
    (0x2B00, 0x2BFF),  # miscellaneous symbols and arrows (star, squares)
    (0x3030, 0x3030),  # wavy dash
    (0x303D, 0x303D),  # part alternation mark
    (0x3297, 0x3297),  # circled ideograph congratulation
    (0x3299, 0x3299),  # circled ideograph secret
    (0x1F000, 0x1F0FF),  # mahjong tiles, dominoes, playing cards
    # Enclosed alphanumerics and ideographs: only the emoji, not the squared letters that
    # could spell a word (regional indicators, U+1F1E6 to U+1F1FF, are handled apart).
    (0x1F170, 0x1F171),  # A and B buttons
    (0x1F17E, 0x1F17F),  # O button, P button
    (0x1F18E, 0x1F18E),  # AB button
    (0x1F191, 0x1F19A),  # CL, COOL, FREE, ID, NEW, NG, OK, SOS, UP!, VS
    (0x1F201, 0x1F202),
    (0x1F21A, 0x1F21A),
    (0x1F22F, 0x1F22F),
    (0x1F232, 0x1F23A),
    (0x1F250, 0x1F251),
    (0x1F300, 0x1F5FF),  # miscellaneous symbols and pictographs
    (0x1F600, 0x1F64F),  # emoticons
    (0x1F680, 0x1F6FF),  # transport and map symbols
    (0x1F780, 0x1F7FF),  # geometric shapes extended (coloured circles and squares)
    (0x1F900, 0x1F9FF),  # supplemental symbols and pictographs
    (0x1FA70, 0x1FAFF),  # symbols and pictographs extended-A
)


def _within(code_point: int, bounds: tuple[int, int]) -> bool:
    return bounds[0] <= code_point <= bounds[1]


def normalize_avatar_emoji(value: str) -> str | None:
    """The trimmed emoji when `value` is a valid avatar, otherwise `None`."""
    emoji = value.strip()
    if not 1 <= len(emoji) <= AVATAR_EMOJI_MAX_CODE_POINTS:
        return None
    code_points = [ord(char) for char in emoji]
    if any(_within(code_point, _TAGS) for code_point in code_points) and not (
        code_points[0] == _TAG_BASE
        and code_points[-1] == _CANCEL_TAG
        and all(_within(code_point, _TAGS) for code_point in code_points[1:])
    ):
        return None
    pictographs = 0
    regional_indicators = 0
    for char in emoji:
        code_point = ord(char)
        if code_point in (ZERO_WIDTH_JOINER, VARIATION_SELECTOR_16):
            continue
        if _within(code_point, _SKIN_TONES) or _within(code_point, _TAGS):
            continue
        if _within(code_point, _REGIONAL_INDICATORS):
            regional_indicators += 1
            continue
        if any(_within(code_point, bounds) for bounds in _PICTOGRAPH_RANGES):
            pictographs += 1
            continue
        # ASCII, whitespace, letters of any script, keycap marks, controls.
        return None
    # A flag is two regional indicators; one alone is a boxed letter, and more spell words.
    if regional_indicators not in (0, 2):
        return None
    if pictographs == 0 and regional_indicators == 0:
        return None
    return emoji
