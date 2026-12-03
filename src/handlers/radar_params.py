"""Parameters of the external search tool: strict validation and the inline wizard's state.

Validation is deliberately dumb: a character whitelist and a length cap. The tool itself validates the
SEMANTICS (ranges, known focus names). The string is later passed as ONE argv element (never through a
shell), so the whitelist is a second line of defence, not the only one.

Wizard state lives entirely in each button's ``callback_data`` (no server-side state, so it survives a
restart and several open wizards). Every button carries the RESULTING state, which makes a repeated or
redelivered press idempotent instead of flipping a toggle back:

    rb:<umbral>:<top>:<foci bitmask>:<action>      e.g.  rb:60:5:3:s      (always <= 64 bytes)

action: ``s`` = set this state and redraw, ``go`` = run the search, ``x`` = cancel.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

MAX_PARAMS_CHARS = 120
# First char must be alphanumeric so the value can never be read as an option (-x / --foo) by the child.
_PARAMS_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9=,._\- ]*")

UMBRALS = (30, 40, 50, 60, 70)
TOPS = (1, 3, 5, 10)
FOCI = ("ia", "wordpress", "php", "node", "data", "IA-LLM", "FullStack-IA", "WordPress-WooCommerce")

CALLBACK_PREFIX = "rb:"
CALLBACK_RE = re.compile(r"rb:([0-9]{1,3}):([0-9]{1,2}):([0-9]{1,3}):(s|go|x)")  # [0-9]: \d also matches non-ASCII digits


@dataclass(frozen=True)
class WizardState:
    umbral: int
    top: int
    foci: int  # bitmask over FOCI


DEFAULT_STATE = WizardState(50, 5, 0)


def valid_params(params: str | None) -> bool:
    """True if ``params`` is safe to hand to the tool as one argv element."""
    return bool(params) and len(params) <= MAX_PARAMS_CHARS and _PARAMS_RE.fullmatch(params) is not None


# Same pair grammar as the tool's own parser: a value runs until the next " key=", so "foco=ia, wordpress" works.
_PAIR_RE = re.compile(r"(\S*?)\s*=(.*?)(?=\s+\S*?=|$)", re.S)
_KEYS = ("umbral", "top", "foco")
_RANGES = {"umbral": (0, 100), "top": (1, 10)}


def check_params(params: str) -> str | None:
    """None if the text looks right, else ONE Spanish sentence naming the field at fault.

    Runs after ``valid_params`` (so the characters are already safe) and BEFORE a process is spawned, so a typo
    answers at once instead of costing a launch. It checks only what is certain: known keys, no repeats, integer
    ranges. The focus NAMES are the tool's vocabulary (aliases included) and stay its decision: copying the list
    here would drift. The tool remains the final validator (exit code 2 + its own message).
    """
    seen: set[str] = set()
    pos, text = 0, params.strip()
    while pos < len(text):
        m = _PAIR_RE.match(text, pos)
        if not m:
            word = text[pos:].split()[0]
            return f"⚠️ «{word}» no tiene el formato clave=valor. Claves: {', '.join(_KEYS)}."
        key, value = m.group(1).lower(), m.group(2).strip()
        if key not in _KEYS:
            return f"⚠️ clave «{m.group(1) or '='}» desconocida. Claves válidas: {', '.join(_KEYS)}."
        if key in seen:
            return f"⚠️ {key}: aparece más de una vez."
        seen.add(key)
        if key in _RANGES:
            lo, hi = _RANGES[key]
            if not value:
                return f"⚠️ {key}: falta el valor (por ejemplo {key}={hi if key == 'umbral' else 5})."
            if not re.fullmatch(r"-?[0-9]+", value):
                return f"⚠️ {key}: «{value}» no es un número entero."
            if not lo <= int(value) <= hi:
                return f"⚠️ {key}: {value} está fuera de rango, debe estar entre {lo} y {hi}."
        pos = m.end()
        while pos < len(text) and text[pos].isspace():
            pos += 1
    return None


def extract_args(text: str | None) -> str:
    """Everything after the command in the RAW message text.

    ``context.args`` would hide a newline (it splits on any whitespace), so ``umbral=1\\nrm`` would look
    like two harmless words. Only plain spaces are trimmed; any other whitespace stays and fails validation.
    """
    m = re.match(r"/\S+", text or "")
    return (text or "")[m.end():].strip(" ") if m else ""


def build_params(state: WizardState) -> str:
    """The compact string for ``--params``. Built only from constants, so it cannot carry user text."""
    parts = [f"umbral={state.umbral}", f"top={state.top}"]
    foci = [name for i, name in enumerate(FOCI) if state.foci >> i & 1]
    if foci:  # no focus selected = no filter = no key at all
        parts.append("foco=" + ",".join(foci))
    return " ".join(parts)


def encode(state: WizardState, action: str) -> str:
    return f"{CALLBACK_PREFIX}{state.umbral}:{state.top}:{state.foci}:{action}"


def decode(data: str | None) -> tuple[WizardState, str] | None:
    """Parse and validate callback data; None for anything forged, stale-format or out of range."""
    m = CALLBACK_RE.fullmatch(data or "")
    if not m:
        return None
    raw_u, raw_t, raw_f, action = m.groups()
    # Canonical decimal only (no leading zeros): there is exactly one valid spelling of each state.
    if any(len(x) > 1 and x.startswith("0") for x in (raw_u, raw_t, raw_f)):
        return None
    u, t, f = int(raw_u), int(raw_t), int(raw_f)
    if u not in UMBRALS or t not in TOPS or f >= 1 << len(FOCI):
        return None
    return WizardState(u, t, f), action


def wizard_text(state: WizardState) -> str:
    foci = [name for i, name in enumerate(FOCI) if state.foci >> i & 1]
    return ("🔎 Búsqueda de ofertas\n"
            f"Umbral: {state.umbral} · Top: {state.top} · Foco: {', '.join(foci) if foci else 'todos'}\n"
            "Elige y pulsa «Buscar ahora».")


def wizard_markup(state: WizardState) -> InlineKeyboardMarkup:
    def mark(on: bool, label: str) -> str:
        return f"✅ {label}" if on else label

    rows = [
        [InlineKeyboardButton(mark(state.umbral == u, f"≥{u}"),
                              callback_data=encode(WizardState(u, state.top, state.foci), "s")) for u in UMBRALS],
        [InlineKeyboardButton(mark(state.top == t, f"Top {t}"),
                              callback_data=encode(WizardState(state.umbral, t, state.foci), "s")) for t in TOPS],
    ]
    toggles = [
        InlineKeyboardButton(mark(bool(state.foci >> i & 1), name),
                             callback_data=encode(WizardState(state.umbral, state.top, state.foci ^ (1 << i)), "s"))
        for i, name in enumerate(FOCI)
    ]
    rows += [toggles[i:i + 2] for i in range(0, len(toggles), 2)]
    rows.append([InlineKeyboardButton("🔎 Buscar ahora", callback_data=encode(state, "go")),
                 InlineKeyboardButton("✖️ Cancelar", callback_data=encode(state, "x"))])
    return InlineKeyboardMarkup(rows)
