"""/buscar parameter validation and the inline wizard's state codec (pure functions, no Telegram)."""
import pytest

from src.handlers.radar_params import (
    CALLBACK_RE, DEFAULT_STATE, FOCI, TOPS, UMBRALS, WizardState, build_params, decode, encode,
    extract_args, valid_params, wizard_markup, wizard_text,
)

OTHER_PREFIXES = ("cv:", "contact:", "proj:", "lang:", "nav:", "noop", "hist:", "act:", "jr:")


@pytest.mark.parametrize("params", [
    "umbral=55 top=5 foco=ia,wordpress",
    "foco=IA-LLM,FullStack-IA,WordPress-WooCommerce",
    "top=3",
    "umbral=50.5 x_y=1",
    "a" * 120,
])
def test_valid_params_accepted(params):
    assert valid_params(params)


@pytest.mark.parametrize("params", [
    "",
    " ",
    "a" * 121,                      # one over the length cap
    "umbral=1; rm -rf /",           # shell separator
    "umbral=1 && id", "umbral=1 | id", "umbral=1 > /etc/passwd", "umbral=1 & id",
    "`id`", "$(id)", "${HOME}", "umbral='1'", 'umbral="1"', "a\\b",
    "umbral=1\nrm -rf /", "umbral=1\r", "umbral=1\ttop=2", "a\x00b",  # control characters
    "umbral=1\n",                   # a trailing newline must not slip past a '$' anchor
    "-m evil", "--params=x",        # would be read as an option by the child's CLI
    "../../etc/passwd", "/etc/passwd", "~",
    "umbral=５５",                   # non-ASCII digits
    "foco=á",
])
def test_invalid_params_rejected(params):
    assert not valid_params(params)


def test_extract_args_uses_raw_text_so_newlines_are_not_swallowed():
    assert extract_args("/buscar umbral=1 top=2") == "umbral=1 top=2"
    assert extract_args("/buscar@mybot  x=1  ") == "x=1"
    assert extract_args("/buscar") == "" and extract_args("/buscar   ") == ""
    assert extract_args(None) == ""
    # PTB's context.args would turn this into ['umbral=1', 'rm'] (newline == space): the raw text must stay invalid.
    assert not valid_params(extract_args("/buscar umbral=1\nrm"))
    assert not valid_params(extract_args("/buscar\numbral=50"))


def test_default_state_and_params():
    assert DEFAULT_STATE == WizardState(50, 5, 0)
    assert build_params(DEFAULT_STATE) == "umbral=50 top=5"  # no focus = no filter = no foco key


def test_build_params_orders_foci_by_declaration():
    bits = (1 << FOCI.index("wordpress")) | (1 << FOCI.index("ia")) | (1 << FOCI.index("WordPress-WooCommerce"))
    assert build_params(WizardState(60, 10, bits)) == "umbral=60 top=10 foco=ia,wordpress,WordPress-WooCommerce"
    assert valid_params(build_params(WizardState(60, 10, bits)))


def test_every_possible_wizard_params_string_passes_the_whitelist():
    for u in UMBRALS:
        for t in TOPS:
            for f in range(1 << len(FOCI)):
                assert valid_params(build_params(WizardState(u, t, f)))


def test_all_callback_data_fit_telegram_limit_and_use_own_prefix():
    seen = 0
    for u in UMBRALS:
        for t in TOPS:
            for f in range(1 << len(FOCI)):
                for row in wizard_markup(WizardState(u, t, f)).inline_keyboard:
                    for b in row:
                        seen += 1
                        assert len(b.callback_data.encode()) <= 64
                        assert b.callback_data.startswith("rb:")
                        assert CALLBACK_RE.fullmatch(b.callback_data)
                        assert not b.callback_data.startswith(OTHER_PREFIXES)
    assert seen > 0  # guard against a loop over zero buttons


def test_layout_rows_and_check_marks():
    s = WizardState(60, 3, 1 << FOCI.index("php"))
    rows = wizard_markup(s).inline_keyboard
    assert [len(r) for r in rows] == [5, 4, 2, 2, 2, 2, 2]
    umbral_row, top_row = rows[0], rows[1]
    assert [b.text.startswith("✅") for b in umbral_row] == [u == 60 for u in UMBRALS]
    assert [b.text.startswith("✅") for b in top_row] == [t == 3 for t in TOPS]
    foci = [b for r in rows[2:6] for b in r]
    assert [b.text for b in foci if b.text.startswith("✅")] == ["✅ php"]
    assert len(foci) == len(FOCI)
    assert [b.text for b in rows[-1]] == ["🔎 Buscar ahora", "✖️ Cancelar"]


def test_buttons_carry_the_resulting_state_so_a_repeated_press_is_idempotent():
    rows = wizard_markup(WizardState(50, 5, 0)).inline_keyboard
    press = rows[0][3].callback_data  # umbral 60
    st, action = decode(press)
    assert (st, action) == (WizardState(60, 5, 0), "s")
    assert decode(press) == (st, action)  # a redelivered update yields the same state, not a flip


def test_state_survives_several_presses():
    def press(state, label):
        for r in wizard_markup(state).inline_keyboard:
            for b in r:
                if label == b.text.replace("✅ ", "").replace("✅", ""):
                    return decode(b.callback_data)[0]
        raise AssertionError(label)

    s = DEFAULT_STATE
    s = press(s, "≥70")
    s = press(s, "Top 10")
    s = press(s, "ia")
    s = press(s, "wordpress")
    s = press(s, "ia")  # toggled off again
    s = press(s, "FullStack-IA")
    assert s == WizardState(70, 10, (1 << FOCI.index("wordpress")) | (1 << FOCI.index("FullStack-IA")))
    assert build_params(s) == "umbral=70 top=10 foco=wordpress,FullStack-IA"
    assert "wordpress" in wizard_text(s) and "70" in wizard_text(s)


def test_go_and_cancel_carry_current_state():
    s = WizardState(40, 1, 5)
    go, cancel = wizard_markup(s).inline_keyboard[-1]
    assert decode(go.callback_data) == (s, "go")
    assert decode(cancel.callback_data) == (s, "x")


@pytest.mark.parametrize("data", [
    "rb:50:5:0:go;rm", "rb:50:5:0:go\n", "rb:50:5:0:", "rb:50:5:0:zz", "rb:99:5:0:s", "rb:35:5:0:s",
    "rb:50:7:0:s", "rb:50:5:256:s", "rb:50:5:-1:s", "rb:50:5:0:s:extra", "rb:50:5", "jr:a:abc123", "",
    "rb:050:5:0:s", "rb:50:5:00:s",
])
def test_decode_rejects_malformed_or_forged_data(data):
    assert decode(data) is None


def test_encode_decode_roundtrip_for_every_state():
    for u in UMBRALS:
        for t in TOPS:
            for f in (0, 1, 37, 255):
                assert decode(encode(WizardState(u, t, f), "s")) == (WizardState(u, t, f), "s")


# ---------------------------------------------------------------- named-field validation (check_params)
# The tool owns the vocabulary (focus names) and the final word; the bot only rejects what is obviously wrong
# before spawning a process, and names the field so the owner knows what to fix.
from src.handlers.radar_params import check_params  # noqa: E402


@pytest.mark.parametrize("params", [
    "umbral=55 top=5 foco=ia,wordpress",
    "umbral=0 top=1", "umbral=100 top=10",          # both limits are valid
    "top=3", "umbral=55", "foco=ia",
    "foco=IA-LLM,FullStack-IA", "foco=ia, wordpress",
    "UMBRAL=55 Top=5",                              # keys are case-insensitive, like the tool's
    "foco=",                                        # empty focus = no filter, the tool accepts it
])
def test_check_params_accepts_what_the_tool_accepts(params):
    assert check_params(params) is None


@pytest.mark.parametrize("params,field", [
    ("umbral=101", "umbral"), ("umbral=-1", "umbral"), ("umbral=abc", "umbral"), ("umbral=5.5", "umbral"),
    ("umbral=", "umbral"), ("umbral=1000", "umbral"),
    ("top=0", "top"), ("top=11", "top"), ("top=x", "top"), ("top=", "top"), ("top=2.5", "top"),
    ("umbral=50 top=50", "top"),                    # the first field is fine: the error names the second
    ("umbral=500 top=5", "umbral"),
    ("colour=red", "colour"), ("foo", "foo"), ("umbral=50 bar=1", "bar"),
    ("umbral=50 umbral=60", "umbral"), ("top=1 top=2", "top"),    # a repeated key
    ("foco=ia foco=php", "foco"),
])
def test_check_params_names_the_bad_field(params, field):
    msg = check_params(params)
    assert msg is not None and field in msg, (params, msg)
    assert msg.startswith("⚠️")                     # same look as the other bot errors


def test_check_params_says_the_limits():
    assert "0" in check_params("umbral=101") and "100" in check_params("umbral=101")
    assert "1" in check_params("top=11") and "10" in check_params("top=11")


def test_check_params_does_not_judge_focus_names():
    # The tool owns the focus vocabulary (aliases included); duplicating it here would drift. It must pass through.
    assert check_params("foco=ai,wp,woocommerce,nodejs,algo-desconocido") is None
