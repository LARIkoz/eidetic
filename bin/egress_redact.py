#!/usr/bin/env python3
"""Redact secrets and personal data from text before it leaves the machine.

Eidetic sends transcript excerpts to external models (the M3 judge calls a hosted
API). Owner rule 2026-10-01: only redacted text goes out. `redact()` replaces each
match with a typed placeholder, so a reader still sees that something was there.

The judge's verbatim-quote gate compares the model's quote with the spans it was
sent, so callers must redact the spans once and use the redacted spans for both
the prompt and the gate.
"""
from __future__ import annotations

import re

_PLACEHOLDER = "[REDACTED-{}]"

# A credential is known by its name: DB_PASSWORD="...", clientSecret: '...', AWS_SECRET_ACCESS_KEY=...,
# password_confirmation=..., --db-password .... Any part of the name counts; too much is better than too little.
_NAMED = (r"(?:(?:api|access|private|signing|encryption)[ _-]?key|secret|passphrase|password|passwd|pwd|credential"
          r"|\u043f\u0430\u0440\u043e\u043b\u044c)")
# These also stand in ordinary text (pass: 19, tokens: 512), so a short bare value stays.
_MAYBE = r"(?:token|pass|\u0442\u043e\u043a\u0435\u043d)"
# name: value, name = value, name => value, name: str = value; name "value", name("value"), "name", "value" only with quotes
_IS = (
    r"(?:(?:\\{0,3}[\"'`]|\*\*|__)?\]?\s*(?::\s*[\w.\[\]| ?]{1,40}=(?!=)|[:=]{1,3}>?)(?:(?:\*\*|__)(?=\s))?"
    # a value on the next line, unless that line is a name of its own (credentials: / password: x)
    r"(?:[ \t]{0,40}|\s{0,80}(?![ \t]{0,40}[\w\"'-]{1,60}[ \t]{0,9}[:=]))"
    # os.environ.get("..."), f"...", @"...", $@"...", u8"...", #"..."#
    r"(?:[\w.&\[\]]{0,30}[\[(]\s*(?=[\"'])|[a-z0-9@$#]{1,4}(?=[\"']))?"
    r"|\s+is\s+(?=[\"'`\u201c\u00ab*])|(?:\(\s*|[ \t]+|\\?[\"']\s*,\s*)(?=[\"'`\u201c\u00ab]))")
# In quotes: all of it, spaces, short words and escaped quotes too. First a value between \" and \"
# (JSON inside JSON), then a plain one; a quote that never closes takes the rest of the line. Backticks, bold and
# typographic quotes as people write them in a chat; a YAML block with the indented lines below it. Triple quotes may
# span lines; a doubled quote inside is one quote in SQL and in the verbatim strings of C#.
_QUOTED = (r"(?:[|>][+-]?\d?[ \t]*(?:\n[ \t]+[^\n]*)+|`[^`\n]*`|\*\*[^*\n]+\*\*"
           r"|\"{3}[\s\S]*?(?:\"{3}|\Z)|'{3}[\s\S]*?(?:'{3}|\Z)"
           r"|[\u201c\u00ab][^\u201d\u00bb\n]{0,200}[\u201d\u00bb]|\\(?P<q>[\"']).*?(?<!\\)\\(?P=q)|\"(?:\\.|\"\"|[^\"\\\n])*\"|'(?:\\.|''|[^'\\\n])*'|\\?[\"'].*")

# Order matters: whole blocks and credential-bearing URLs first, so a later, looser
# pattern cannot split them.
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("KEY", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)),
    ("URL-CREDENTIALS", re.compile(r"(?<=://)[^\s/:@]*:[^\s/@]+(?=@)")),
    ("AUTH-HEADER", re.compile(r"(?i)(?P<keep>\bauthorization\\?[\"'`]?\]?\s*[:=]\s*\\?[\"'`]?)(?:(?:bearer|basic|token|apikey|digest)\s+)?[^\s,;'\"`]+")),
    ("TOKEN", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("TOKEN", re.compile(
        r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
        r"|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,}|gsk_[A-Za-z0-9]{20,}"
        r"|glpat-[A-Za-z0-9_-]{20,}|hf_[A-Za-z0-9]{20,}|pa-[A-Za-z0-9_-]{30,})")),
    # Cookie: ..., curl -u name:..., IDENTIFIED BY '...', env.SECRET || '...', name: X / value: ..., | password | ... |
    ("SECRET", re.compile(r"(?i)(?P<keep>\b(?:set-)?cookie\\?[\"']?\]?\s*[:=]\s*\\?[\"']?)[^\"'\n]+")),
    ("SECRET", re.compile(r"(?i)(?P<keep>(?<![\w-])(?:-u|--user)[ =]?[\"']?[^\s:'\"/]+:)(?!//)[^\s'\"]+")),
    ("SECRET", re.compile(r"(?i)(?P<keep>\bidentified\s+(?:with\s+\S+\s+)?(?:by|as)\s+)" + _QUOTED + ")")),
    ("SECRET", re.compile(r"(?i)(?P<keep>" + _NAMED + r"[\w-]{0,40}[\"'`]?[\])]{0,2}\s*(?:\|\||\?\?|or\b)\s*)" + _QUOTED + ")")),
    ("SECRET", re.compile(r"(?i)(?P<keep>\b(?:name|key)\\?[\"']?\s*[:=]\s*\\?[\"']?[\w-]{0,40}(?:" + _NAMED + r"|token|pass)[\w-]{0,40}"
                          r"\\?[\"']?,?\s+\\?[\"']?value\\?[\"']?\s*[:=]\s*)" + _QUOTED + r"|[^\s,;'\"]+)")),
    ("SECRET", re.compile(r"(?i)(?P<keep>" + _NAMED + r"[\w-]{0,40}[`*]{0,3}[ \t]*\|[ \t]*)[^|\n]+(?=\|)")),
    ("SECRET", re.compile(r"(?i)(?P<keep>" + _NAMED + r"[\w-]{0,40}" + _IS + ")" + _QUOTED + r"|[^\s,;'\"]+)")),
    ("SECRET", re.compile(r"(?i)(?P<keep>" + _MAYBE + r"[\w-]{0,40}" + _IS + ")" + _QUOTED + r"|[^\s,;'\"]{6,})")),
    ("SECRET", re.compile(r"(?i)(?P<keep>(?<![\w-])--?[\w-]{0,40}(?:" + _NAMED + r"|token|pass)[\w-]{0,40}[ \t]+)"
                          + _QUOTED + r"|(?!-)[^\s'\"]+)")),
    ("SECRET", re.compile(r"(?i)(?P<keep><[\w:-]{0,40}(?:" + _NAMED + r"|token|pass)[\w:-]{0,40}>)[^<\n]+")),
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}\.[A-Za-z]{2,}\b")),
    ("PHONE", re.compile(r"(?<![\w+])\+\d[\d\s().-]{7,}\d(?!\w)")),
    ("IP", re.compile(r"\b(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}\b")),
    ("SECRET", re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/_-]{48,}={0,2}(?![A-Za-z0-9+/=_-])")),
)

_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_HOME = re.compile(r"(?<=/)(Users|home)/(?!user\b|Shared\b)[A-Za-z0-9._-]+")


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def _card_sub(m: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", m.group(0))
    if 13 <= len(digits) <= 19 and _luhn_ok(digits):
        return _PLACEHOLDER.format("CARD")
    return m.group(0)


def redact(text: str) -> str:
    """Return `text` with secrets and personal data replaced by placeholders."""
    if not text:
        return text or ""
    out = text
    for label, rx in _RULES:
        ph = _PLACEHOLDER.format(label)
        # A rule may keep a leading `keep` group (the key name) and replace only the value.
        out = rx.sub(lambda m, ph=ph: (m.groupdict().get("keep") or "") + ph, out)
    out = _CARD.sub(_card_sub, out)
    out = _HOME.sub(lambda m: f"{m.group(1)}/user", out)
    return out


if __name__ == "__main__":
    import sys
    sys.stdout.write(redact(sys.stdin.read()))
