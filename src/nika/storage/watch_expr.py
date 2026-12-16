"""Total, bounded predicate DSL for Watch match/until expressions.

Grammar:
  or    -> and ('||' and)*
  and   -> cmp ('&&' cmp)*
  cmp   -> unary (('=='|'!='|'<'|'<='|'>'|'>='|'in'|'not in'|'contains'|
                   'startswith'|'endswith') unary)?
  unary -> '!' unary | '(' or ')' | path | literal

Hard totality bounds: input <= 4KB, <= 64 tokens, nesting depth <= 8,
list literals <= 64 items. Zero function calls, zero eval/exec.
Syntax errors raise ValueError at parse/validation time; evaluation never
raises on data (missing paths -> None, type mismatches -> False).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

MAX_EXPR_LEN = 4096
MAX_TOKENS = 64
MAX_DEPTH = 8
MAX_LIST = 64

_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"(?P<op>\|\||&&|==|!=|<=|>=|<|>|!|\(|\)|\[|\]|,|\.)"
    r"|(?P<num>-?\d+(?:\.\d+)?)"
    r"|(?P<str>'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\")"
    r"|(?P<ident>[A-Za-z_][A-Za-z0-9_]*)"
    r")"
)
_KEYWORDS = frozenset(
    {"in", "not", "contains", "startswith", "endswith", "true", "false", "null"}
)
_CMP_OPS = frozenset(
    {
        "==",
        "!=",
        "<",
        "<=",
        ">",
        ">=",
        "in",
        "not in",
        "contains",
        "startswith",
        "endswith",
    }
)


@dataclass(frozen=True)
class _Tok:
    kind: str
    val: str


@dataclass(frozen=True)
class _Node:
    kind: str
    val: Any = None
    left: _Node | None = None
    right: _Node | None = None


def _unescape(raw: str) -> str:
    body = raw[1:-1]
    out: list[str] = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            out.append({"n": "\n", "t": "\t", "r": "\r"}.get(nxt, nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _tokenize(text: str) -> list[_Tok]:
    if len(text) > MAX_EXPR_LEN:
        raise ValueError("expression exceeds 4KB limit")
    toks: list[_Tok] = []
    pos = 0
    while pos < len(text):
        if text[pos:].strip() == "":
            break
        m = _TOKEN_RE.match(text, pos)
        if m is None:
            snippet = text[pos : pos + 12]
            raise ValueError(f"unexpected character at {pos}: {snippet!r}")
        pos = m.end()
        if m.lastgroup == "op":
            toks.append(_Tok("op", m.group("op")))
        elif m.lastgroup == "num":
            toks.append(_Tok("num", m.group("num")))
        elif m.lastgroup == "str":
            toks.append(_Tok("str", m.group("str")))
        else:
            word = m.group("ident")
            toks.append(_Tok("kw" if word in _KEYWORDS else "ident", word))
        if len(toks) > MAX_TOKENS:
            raise ValueError("expression exceeds 64-token limit")
    if not toks:
        raise ValueError("empty expression")
    return toks


class _Parser:
    def __init__(self, toks: list[_Tok]) -> None:
        self.toks = toks
        self.pos = 0

    def peek(self, offset: int = 0) -> _Tok | None:
        idx = self.pos + offset
        return self.toks[idx] if idx < len(self.toks) else None

    def take(self) -> _Tok:
        tok = self.peek()
        if tok is None:
            raise ValueError("unexpected end of expression")
        self.pos += 1
        return tok

    def expect(self, val: str) -> None:
        tok = self.take()
        if tok.val != val:
            raise ValueError(f"expected {val!r}, got {tok.val!r}")

    def parse(self, depth: int = 0) -> _Node:
        if depth > MAX_DEPTH:
            raise ValueError("expression exceeds nesting depth 8")
        return self.parse_or(depth)

    def parse_or(self, depth: int) -> _Node:
        node = self.parse_and(depth)
        while (t := self.peek()) is not None and t.val == "||":
            self.take()
            node = _Node("or", left=node, right=self.parse_and(depth))
        return node

    def parse_and(self, depth: int) -> _Node:
        node = self.parse_cmp(depth)
        while (t := self.peek()) is not None and t.val == "&&":
            self.take()
            node = _Node("and", left=node, right=self.parse_cmp(depth))
        return node

    def parse_cmp(self, depth: int) -> _Node:
        left = self.parse_unary(depth)
        t = self.peek()
        if t is None:
            return left
        op = t.val
        if (
            op == "not"
            and (nxt := self.peek(1)) is not None
            and nxt.val == "in"
        ):
            self.take()
            self.take()
            op = "not in"
        elif op in _CMP_OPS:
            self.take()
        else:
            return left
        return _Node("cmp", val=op, left=left, right=self.parse_unary(depth))

    def parse_unary(self, depth: int) -> _Node:
        if depth > MAX_DEPTH:
            raise ValueError("expression exceeds nesting depth 8")
        t = self.peek()
        if t is None:
            raise ValueError("unexpected end of expression")
        if t.val == "!":
            self.take()
            return _Node("not", left=self.parse_unary(depth + 1))
        if t.val == "(":
            self.take()
            node = self.parse_or(depth + 1)
            self.expect(")")
            return node
        if t.val == "[":
            return self.parse_list(depth + 1)
        if t.kind == "num":
            self.take()
            num = float(t.val) if "." in t.val else int(t.val)
            return _Node("lit", val=num)
        if t.kind == "str":
            self.take()
            return _Node("lit", val=_unescape(t.val))
        if t.val == "true":
            self.take()
            return _Node("lit", val=True)
        if t.val == "false":
            self.take()
            return _Node("lit", val=False)
        if t.val == "null":
            self.take()
            return _Node("lit", val=None)
        if t.kind == "ident":
            return self.parse_path()
        raise ValueError(f"unexpected token {t.val!r}")

    def parse_list(self, depth: int) -> _Node:
        self.expect("[")
        items: list[_Node] = []
        if (t := self.peek()) is not None and t.val == "]":
            self.take()
            return _Node("list", val=items)
        while True:
            items.append(self.parse_unary(depth))
            if len(items) > MAX_LIST:
                raise ValueError("list literal exceeds 64 items")
            nxt = self.take()
            if nxt.val == "]":
                break
            if nxt.val != ",":
                raise ValueError(f"expected ',' or ']', got {nxt.val!r}")
        return _Node("list", val=items)

    def parse_path(self) -> _Node:
        parts: list[str | int] = [self.take().val]
        while (t := self.peek()) is not None:
            if t.val == ".":
                self.take()
                ident = self.take()
                if ident.kind != "ident":
                    raise ValueError(f"expected field name, got {ident.val!r}")
                parts.append(ident.val)
            elif t.val == "[":
                self.take()
                idx = self.take()
                if (
                    idx.kind != "num"
                    or "." in idx.val
                    or idx.val.startswith("-")
                ):
                    raise ValueError(
                        "path index must be a non-negative integer"
                    )
                parts.append(int(idx.val))
                self.expect("]")
            else:
                break
        return _Node("path", val=parts)


def parse_expr(text: str) -> _Node:
    """Validate and parse a predicate; raises ValueError on bad syntax."""
    parser = _Parser(_tokenize(text))
    node = parser.parse()
    if parser.pos != len(parser.toks):
        trailing = parser.toks[parser.pos].val
        raise ValueError(f"unexpected trailing token {trailing!r}")
    return node


def validate_expr(text: str) -> None:
    """Raise ValueError if the expression is invalid or exceeds bounds."""
    parse_expr(text)


def _resolve_path(root: Any, parts: Sequence[str | int]) -> Any:
    cur = root
    for part in parts:
        if isinstance(part, str):
            if not isinstance(cur, Mapping):
                return None
            cur = cur.get(part)
        else:
            if isinstance(cur, (str, bytes)) or not isinstance(cur, Sequence):
                return None
            if part >= len(cur):
                return None
            cur = cur[part]
    return cur


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _child(node: _Node | None) -> _Node:
    if node is None:
        raise ValueError("malformed expression node")
    return node


def _eval(node: _Node, ctx: Any) -> Any:
    k = node.kind
    if k == "lit":
        return node.val
    if k == "list":
        return [_eval(item, ctx) for item in node.val]
    if k == "path":
        return _resolve_path(ctx, node.val)
    if k == "not":
        return not _truthy(_eval(_child(node.left), ctx))
    if k == "and":
        if not _truthy(_eval(_child(node.left), ctx)):
            return False
        return _truthy(_eval(_child(node.right), ctx))
    if k == "or":
        if _truthy(_eval(_child(node.left), ctx)):
            return True
        return _truthy(_eval(_child(node.right), ctx))
    op = node.val
    left = _eval(_child(node.left), ctx)
    right = _eval(_child(node.right), ctx)
    if op == "==":
        if _is_num(left) and isinstance(right, bool):
            return False
        if _is_num(right) and isinstance(left, bool):
            return False
        return left == right
    if op == "!=":
        if _is_num(left) and isinstance(right, bool):
            return True
        if _is_num(right) and isinstance(left, bool):
            return True
        return left != right
    if op in ("<", "<=", ">", ">="):
        if not (_is_num(left) and _is_num(right)):
            return False
        if op == "<":
            return left < right
        if op == "<=":
            return left <= right
        if op == ">":
            return left > right
        return left >= right
    if op in ("in", "not in"):
        if not isinstance(right, (list, tuple, str)) or len(
            right
        ) > MAX_LIST * 16:
            return False
        if isinstance(right, str) and not isinstance(left, str):
            return False
        found = left in right
        return not found if op == "not in" else found
    if op == "contains":
        if not isinstance(left, (list, tuple, str)) or len(
            left
        ) > MAX_LIST * 16:
            return False
        if isinstance(left, str) and not isinstance(right, str):
            return False
        return right in left
    if op == "startswith":
        return (
            isinstance(left, str)
            and isinstance(right, str)
            and left.startswith(right)
        )
    if op == "endswith":
        return (
            isinstance(left, str)
            and isinstance(right, str)
            and left.endswith(right)
        )
    return False


def _truthy(val: Any) -> bool:
    return bool(val)


def evaluate(node: _Node | str, facts: Mapping[str, Any]) -> bool:
    """Evaluate a parsed (or raw) expression against facts (total)."""
    tree = parse_expr(node) if isinstance(node, str) else node
    return _truthy(_eval(tree, facts))
