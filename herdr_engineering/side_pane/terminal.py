"""Terminal primitives the side pane renders with: ANSI colour, cell widths and the context gauge."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
RESET = "\x1b[0m"
_ASCII = str.maketrans({"·": "-", "…": "~", "→": ">", "←": "<", "↑": "^", "↓": "v", "⏎": "E", "▸": ">", "●": "*", "○": "o",
                        "◆": "!", "×": "x", "✗": "x", "◉": "*", "█": "#", "░": "."})
_COLORS = {"red": (31, 203), "green": (32, 78), "yellow": (33, 215), "blue": (34, 75), "magenta": (35, 141),
           "cyan": (36, 80), "gray": (90, 244), "white": (37, 252), "bold": (1, None), "dim": (2, None),
           "rev": (7, None)}
_DROPPED = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp", "Mn", "Me"})   # controls, bidi/zero-width format chars, combining marks


def _drop(ch: str) -> bool:
    return unicodedata.category(ch) in _DROPPED


def char_width(ch: str) -> int:
    """Terminal cells one (already sanitised) character occupies: 2 for East Asian wide/fullwidth and emoji."""
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def cell_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def fit(text: str, cells: int) -> str:
    """The longest prefix of ``text`` that fits ``cells`` columns; a wide glyph is dropped whole, never split."""
    out, used = [], 0
    for ch in text:
        used += char_width(ch)
        if used > cells:
            break
        out.append(ch)
    return "".join(out)


def visible_width(line: str) -> int:
    return cell_width(_ANSI.sub("", line))


@dataclass(frozen=True)
class RenderOpts:
    color: bool = False
    unicode: bool = True
    reduced_motion: bool = True


def sgr(style: str | None, *, basic: bool = False) -> str:
    codes = []
    for name in (style or "").split("+"):
        if name in _COLORS:
            code, c256 = _COLORS[name]
            codes.append(f"38;5;{c256}" if c256 and not basic else str(code))
    return f"\x1b[{';'.join(codes)}m" if codes else ""


def context_bar(context: object, width: int, opts: RenderOpts) -> str:
    """``[████░░] 68%`` for a measured context, ``ctx ?`` when it is unknown (never a guessed percentage)."""
    used = context.get("used") if isinstance(context, dict) else None
    limit = context.get("limit") if isinstance(context, dict) else None
    if not isinstance(used, (int, float)) or not isinstance(limit, (int, float)) or limit <= 0:
        return "ctx ?" if not isinstance(used, (int, float)) else f"ctx {int(used)}"
    pct = max(0, min(100, round(100 * used / limit)))
    cells = max(width - 6, 3)
    full = round(cells * pct / 100)
    on, off = ("█", "░") if opts.unicode else ("#", ".")
    return f"[{on * full}{off * (cells - full)}] {pct}%"


def ctx_level_style(fraction: float | None) -> str | None:
    return None if fraction is None else "red" if fraction >= 0.9 else "yellow" if fraction >= 0.7 else "green"
