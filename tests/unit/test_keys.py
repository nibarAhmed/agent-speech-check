import pytest

from agent_speech_check.daemon import ipc
from agent_speech_check.errors import BadGesture, UnknownKey, UsageError
from agent_speech_check.inputs.keys import (
    PANIC_KEY,
    Hotkey,
    parse_gesture,
    parse_hotkey,
    parse_key,
    text_gestures,
)
from agent_speech_check.system import winapi


def test_nvda_key_is_extended_insert() -> None:
    key = parse_key("NVDA")
    assert (key.vk, key.extended) == (0x2D, True)


@pytest.mark.parametrize(
    ("name", "canonical"),
    [
        ("ctrl", "Control"),
        ("Esc", "Escape"),
        ("return", "Enter"),
        ("PgDn", "PageDown"),
        ("win", "Windows"),
        ("downarrow", "Down"),
        ("f12", "F12"),
        ("a", "A"),
        ("7", "7"),
    ],
)
def test_aliases_and_case(name: str, canonical: str) -> None:
    assert parse_key(name).name == canonical


def test_letters_digits_function_keys() -> None:
    assert parse_key("h").vk == ord("H")
    assert parse_key("0").vk == ord("0")
    assert parse_key("F1").vk == 0x70
    assert parse_key("F24").vk == 0x87


def test_numpad_with_num_lock_off() -> None:
    five = parse_key("Numpad5")
    assert (five.vk, five.extended) == (0x0C, False)
    assert parse_key("Numpad8").extended is False
    assert parse_key("Up").extended is True


def test_unknown_key_suggests() -> None:
    with pytest.raises(UnknownKey) as exc:
        parse_key("Escap")
    assert exc.value.message == 'unknown key "Escap"'
    assert exc.value.hint is not None
    assert "Escape" in exc.value.hint
    # PageUp and its alias pgup are both close, and are one key.
    with pytest.raises(UnknownKey) as exc:
        parse_key("Page_Up")
    assert exc.value.hint is not None
    assert exc.value.hint.count("PageUp") == 1


def test_punctuation_keys_by_character() -> None:
    names = [parse_gesture(f"Ctrl+{char}").key.name for char in ",./\\;'[]-=`"]
    assert " ".join(names) == (
        "Comma Period Slash Backslash Semicolon Apostrophe LeftBracket RightBracket"
        " Minus Equals Grave"
    )


def test_insert_as_a_modifier_suggests_nvda() -> None:
    with pytest.raises(BadGesture, match="Insert is not a modifier") as exc:
        parse_gesture("insert+shift+t")
    assert exc.value.hint == "did you mean NVDA+Shift+T?"
    with pytest.raises(BadGesture) as exc:
        parse_gesture("insert+nvda+t")
    assert exc.value.hint is None


def test_gesture_order() -> None:
    gesture = parse_gesture("NVDA+Shift+Down")
    assert [k.name for k in gesture.strokes] == ["NVDA", "Shift", "Down"]
    assert str(gesture) == "NVDA+Shift+Down"
    assert str(parse_gesture("tab")) == "Tab"


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("NVDA+", "empty key name"),
        ("+Tab", "empty key name"),
        ("Tab+A", "Tab is not a modifier"),
        ("Shift+Shift", "repeated"),
    ],
)
def test_bad_gestures(text: str, reason: str) -> None:
    with pytest.raises(BadGesture, match=reason):
        parse_gesture(text)


def test_hotkey_as_register_hotkey_takes_it() -> None:
    mods = winapi.MOD_CONTROL | winapi.MOD_SHIFT | winapi.MOD_ALT
    assert parse_hotkey(PANIC_KEY) == Hotkey("Control+Shift+Alt+F12", mods, 0x7B)
    assert parse_hotkey("win+ctrl+f23") == Hotkey(
        "Windows+Control+F23", winapi.MOD_WIN | winapi.MOD_CONTROL, 0x86
    )


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("F12", "needs Control, Alt or Windows"),
        # Shift alone would catch typed capitals: asc type "A" is Shift+A.
        ("Shift+A", "needs Control, Alt or Windows"),
        ("NVDA+F12", "NVDA can't be part of a hotkey"),
        ("Control+NVDA+F12", "NVDA can't be part of a hotkey"),
        ("Control+Shift", "Shift is a modifier, so it can't end a hotkey"),
        ("Control+Nope", "unknown key"),
    ],
)
def test_bad_hotkeys(text: str, reason: str) -> None:
    with pytest.raises(UsageError, match=reason):
        parse_hotkey(text)


def test_all_parsed_before_any_used() -> None:
    raw = {"expect": None, "settle_ms": 400, "timeout_ms": 1000}
    with pytest.raises(UnknownKey):
        ipc.parse_request("press", {**raw, "gestures": ["Tab", "Nope"]})
    args = ipc.parse_request("press", {**raw, "gestures": ["Tab", "H"]}).args
    assert isinstance(args, ipc.PressArgs)
    assert len(args.parsed) == 2


# Text becomes keys through the Windows keyboard layout.
@pytest.mark.windows
def test_text_gestures_use_the_keyboard_layout() -> None:
    gestures = text_gestures("aB1")
    assert [str(g) for g in gestures] == ["a", "Shift+B", "1"]
    assert [g.key.vk for g in gestures] == [ord("A"), ord("B"), ord("1")]


# A Nordic layout, as the other machine in remote mode may have: ':' is Shift+Period,
# and '\' is AltGr (Control+Alt) on the key right of 0.
def test_text_gestures_use_the_layout_they_are_given() -> None:
    nordic = {"C": (0x43, 1), ":": (0xBE, 1), "\\": (0xBB, 6)}
    gestures = text_gestures("C:\\", nordic)
    assert [str(g) for g in gestures] == ["Shift+C", "Shift+:", "Control+Alt+\\"]
    assert [g.key.vk for g in gestures] == [0x43, 0xBE, 0xBB]
    with pytest.raises(UsageError, match="cannot type these characters"):
        text_gestures("C/", nordic)


@pytest.mark.windows
def test_text_gestures_newline_and_tab() -> None:
    assert [str(g) for g in text_gestures("a\tb\r\nc")] == ["a", "Tab", "b", "Enter", "c"]


@pytest.mark.windows
def test_untypable_characters_listed_once() -> None:
    emoji = chr(0x1F600)
    with pytest.raises(UsageError, match="cannot type these characters") as exc:
        text_gestures(f"a{emoji}b{emoji}")
    assert exc.value.message.count(emoji) == 1
    assert exc.value.hint == "nothing was sent; use asc press for special keys"
