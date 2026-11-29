"""D18 emoji avatar: the pure check behind `PATCH /api/me` `avatarEmoji`.

The route tests (key order, null removes, missing key keeps) are with the other `/api/me`
tests in `tests/test_checkin_mission_reward.py`.
"""

import pytest

from app.core.emoji import AVATAR_EMOJI_MAX_CODE_POINTS, normalize_avatar_emoji

FAMILY = "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466"
ENGLAND = "\U0001f3f4\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f"


@pytest.mark.parametrize(
    "emoji",
    [
        "\U0001f600",  # grinning face
        "\U0001f44d\U0001f3fd",  # thumbs up, medium skin tone
        FAMILY,
        "\U0001f1f0\U0001f1f7",  # flag of Korea
        "\u2764\ufe0f",  # red heart with variation selector 16
        ENGLAND,
        "\u2b50",  # star
        "\U0001fae0",  # melting face (extended-A)
        "\U0001f7e2",  # green circle
        "\U0001f170",  # A button (blood type)
        "\U0001f251",  # circled ideograph accept
    ],
)
def test_valid_emoji_is_returned_unchanged(emoji: str) -> None:
    assert normalize_avatar_emoji(emoji) == emoji


def test_surrounding_whitespace_is_trimmed() -> None:
    assert normalize_avatar_emoji(" \U0001f600\t\n") == "\U0001f600"


@pytest.mark.parametrize(
    "bad",
    [
        "a",
        "\U0001f600a",
        "\U0001f600 \U0001f600",
        "",
        "   ",
        "\u200d",
        "\ufe0f",
        "\ufe0f\u200d",
        "\U0001f3fd",  # a skin tone alone
        "\U000e0067",  # a tag character alone
        "\U0001f1f0",  # one regional indicator
        "1\ufe0f\u20e3",  # keycap: starts with an ASCII digit
        "#\ufe0f\u20e3",
        "\u20e3",
        "\uac00",  # hangul
        "\u3042",  # hiragana
        "\u00e9",
        "\U0001f600\u3000\U0001f600",  # ideographic space
        "\U0001f600\u00a0",  # trailing no-break space is trimmed, so this one is valid: see below
        "\U0001f600\u200b",  # zero width space is not a joiner
        "<script>",
        "\U0001f130\U0001f133",  # squared letters spell words; they are not emoji
        "\U0001f1f0\U0001f1f7\U0001f1f0",  # three regional indicators
        "\U0001f1f0\U0001f1f7\U0001f1ef\U0001f1f5",  # two flags
        "\U0001f600\U000e0068\U000e0069",  # invisible tag text behind an emoji
        "\U0001f600\U000e0068\U000e007f",
        "\U0001f3f4\U000e0067\U000e0062",  # tag sequence without its cancel tag
    ],
)
def test_invalid_values_are_rejected(bad: str) -> None:
    if bad == "\U0001f600\u00a0":
        assert normalize_avatar_emoji(bad) == "\U0001f600"
        return
    assert normalize_avatar_emoji(bad) is None


def test_length_is_counted_in_code_points() -> None:
    assert AVATAR_EMOJI_MAX_CODE_POINTS == 16
    assert normalize_avatar_emoji("\U0001f600" * 16) == "\U0001f600" * 16
    assert normalize_avatar_emoji("\U0001f600" * 17) is None
    # Trimming comes first: 16 code points with spaces around them still fit.
    assert normalize_avatar_emoji("  " + "\U0001f600" * 16 + "  ") == "\U0001f600" * 16
