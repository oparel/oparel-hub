"""A tolerant T-SQL scanner: tokens with exact positions, never a parse failure.

Exports contain fragments, old syntax and vendor options no grammar covers completely. Structure
(batches, statements, table references) is therefore read from tokens; a full parser is only
needed for the output columns of a view.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

WORD = "word"
NAME = "name"  # [quoted] or "quoted": never a keyword
STRING = "string"
NUMBER = "number"
SYMBOL = "symbol"

_TOKEN = re.compile(
    r"""
    (?P<space>\s+)
  | (?P<line_comment>--[^\n]*)
  | (?P<block_comment>/\*)
  | (?P<string>[Nn]?'(?:[^']|'')*(?:'|\Z))
  | (?P<bracket>\[(?:[^\]]|\]\])*\])
  | (?P<quoted>"(?:[^"]|"")*")
  | (?P<variable>\$\(\w+\))
  | (?P<number>0[xX][0-9A-Fa-f]*|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)
  | (?P<word>[^\W\d][\w@\#$]*|[@\#]+[\w@\#$]*)
  | (?P<symbol>::|<=|>=|<>|!=|[+\-*/%&|^]=|.)
    """,
    re.VERBOSE | re.DOTALL,
)
_COMMENT_EDGE = re.compile(r"/\*|\*/")
# Python and Oparel's evidence check treat these as line ends; SQL files number lines by "\n" only.
_OTHER_LINE_ENDS = re.compile("[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


@dataclass(frozen=True, slots=True)
class Token:
    kind: str
    text: str
    start: int
    end: int
    line: int
    first: bool  # the first token on its line

    @property
    def key(self) -> str:
        """The keyword this token could be; empty for quoted names, strings and symbols."""
        return self.text.upper() if self.kind == WORD else ""

    @property
    def is_name(self) -> bool:
        return self.kind in (WORD, NAME)

    def is_symbol(self, text: str) -> bool:
        return self.kind == SYMBOL and self.text == text


def normalize_source(text: str) -> str:
    """One newline convention, so line numbers agree everywhere."""
    text = text.removeprefix("﻿").replace("\r\n", "\n").replace("\r", "\n")
    return _OTHER_LINE_ENDS.sub(" ", text)


def scan(source: str) -> list[Token]:
    tokens: list[Token] = []
    position = 0
    line = 1
    last_line = 0
    length = len(source)
    while position < length:
        match = _TOKEN.match(source, position)
        assert match is not None  # the last alternative accepts any character
        kind = match.lastgroup or ""
        end = match.end()
        if kind == "block_comment":
            end = _comment_end(source, end)
        elif kind not in {"space", "line_comment"}:
            tokens.append(
                Token(*_value(kind, match.group()), position, end, line, line != last_line)
            )
            last_line = line
        breaks = source.count("\n", position, end)
        line += breaks
        if breaks and kind in {"string", "bracket", "quoted"}:
            last_line = line
        position = end
    return tokens


def matching_parentheses(tokens: list[Token]) -> dict[int, int]:
    """Index of each opening parenthesis to its closing one; unbalanced ones close at the end."""
    pairs: dict[int, int] = {}
    stack: list[int] = []
    for index, token in enumerate(tokens):
        if token.kind != SYMBOL:
            continue
        if token.text == "(":
            stack.append(index)
        elif token.text == ")" and stack:
            pairs[stack.pop()] = index
    for index in stack:
        pairs[index] = len(tokens)
    return pairs


def string_value(token: Token) -> str:
    text = token.text[1:] if token.text[:1] in "Nn" else token.text
    text = text[1:-1] if len(text) > 1 and text.endswith("'") else text[1:]
    return text.replace("''", "'")


def _value(kind: str, text: str) -> tuple[str, str]:
    if kind == "bracket":
        return NAME, text[1:-1].replace("]]", "]")
    if kind == "quoted":
        return NAME, text[1:-1].replace('""', '"')
    if kind == "variable":
        return NAME, text
    return kind, text


def _comment_end(source: str, position: int) -> int:
    """T-SQL block comments nest."""
    depth = 1
    while depth:
        match = _COMMENT_EDGE.search(source, position)
        if match is None:
            return len(source)
        depth += 1 if match.group() == "/*" else -1
        position = match.end()
    return position
