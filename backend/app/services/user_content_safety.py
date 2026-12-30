"""Shared validation for operator/customer-authored free text.

The admin notes and saved-view services originally each carried their own
copy of the same risky regexes. Product feedback needs stricter markup
rejection, so the patterns and checks live here to keep one audited copy.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Type


class UserContentSafetyError(ValueError):
    """A free-text value looked like PII, a credential or document content."""

    code = "user_content_unsafe"


EMAIL_RE = re.compile(r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.IGNORECASE)
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
SECRET_RE = re.compile(
    r"(?i)(?:\bbearer\s+[a-z0-9._\-]{12,}|"
    r"\bsk_(?:live|test)_[a-z0-9]{8,}|\bsk-[a-z0-9_-]{16,}|"
    r"\brk_(?:live|test)_[a-z0-9]{8,}|"
    r"\bghp_[a-z0-9]{20,}|\bgithub_pat_[a-z0-9_]{20,}|"
    r"\bxox[baprs]-[a-z0-9\-]{10,}|\bAKIA[0-9A-Z]{16}|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|"
    r"\b-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"(?:\bapi[_-]?key|\bsecret|\btoken|\bpassword|\bpasswd|\bpwd)['\"]?\s*[:=]\s*"
    r"(?:['\"][^'\"\n]{1,}['\"]|(?=\S*[0-9!@#$%^&*()_+\-=])[^\s]{4,}))"
)
DOCUMENT_RE = re.compile(
    r"\\(?:documentclass|begin\s*\{\s*(?:document|resume|coverletter)|section\s*\{)",
    re.IGNORECASE,
)
LATEX_COMMAND_RE = re.compile(
    r"\\[A-Za-z]{2,}(?:\*|\s*\[|\s*\{|\s*[A-Za-z]|\b)|\\[A-Za-z]\s*\{"
)
HTML_TAG_RE = re.compile(r"<\s*/?\s*[A-Za-z][A-Za-z0-9:-]*(?:\s+[^<>]*)?/?>|<!--", re.IGNORECASE)
EXECUTABLE_HTML_RE = re.compile(
    r"<\s*(?:script|iframe|object|embed|img|svg|style|link|meta|form|input)\b",
    re.IGNORECASE,
)
PHONE_SHAPE_RE = re.compile(r"[+\d][\d\s().-]{7,}\d")
CONTROL_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def reject_unsafe_user_content(
    text: str,
    *,
    field: str,
    reject_all_markup: bool = False,
    check_phone: bool = True,
    error_cls: Type[Exception] = UserContentSafetyError,
) -> None:
    """Raise ``error_cls`` with a clear message when text is unsafe."""

    def fail(message: str) -> None:
        raise error_cls(message)

    if CONTROL_CHARS_RE.search(text):
        fail(f"{field} must not contain control characters")
    normalized = unicodedata.normalize("NFKC", text)
    if EMAIL_RE.search(normalized):
        fail(f"{field} must not contain email addresses")
    if SSN_RE.search(normalized):
        fail(f"{field} must not contain national identifiers")
    if SECRET_RE.search(normalized):
        fail(f"{field} must not contain credentials or secrets")
    if DOCUMENT_RE.search(normalized) or LATEX_COMMAND_RE.search(normalized):
        fail(f"{field} must not contain document content or LaTeX markup")
    if reject_all_markup:
        if HTML_TAG_RE.search(normalized):
            fail(f"{field} must not contain HTML markup")
    elif EXECUTABLE_HTML_RE.search(normalized):
        fail(f"{field} must not contain executable markup")
    if check_phone and len(re.sub(r"\D", "", normalized)) >= 9 and PHONE_SHAPE_RE.search(normalized):
        fail(f"{field} must not contain customer phone numbers")


def clean_slug_tag(
    value: Any,
    *,
    field: str = "tag",
    max_length: int = 32,
    error_cls: Type[Exception] = UserContentSafetyError,
) -> str:
    if not isinstance(value, str):
        raise error_cls(f"{field} must be text")
    tag = value.strip().lower()
    if not 1 <= len(tag) <= max_length or not TAG_RE.fullmatch(tag):
        raise error_cls(
            f"{field} must start with a letter or digit and contain only a-z, 0-9, _ or -"
        )
    reject_unsafe_user_content(tag, field=field, error_cls=error_cls, check_phone=False)
    return tag


def clean_slug_tags(
    value: Any,
    *,
    max_tags: int = 8,
    error_cls: Type[Exception] = UserContentSafetyError,
) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise error_cls("tags must be a list")
    cleaned: list[str] = []
    for raw in value:
        tag = clean_slug_tag(raw, field="tag", error_cls=error_cls)
        if tag not in cleaned:
            cleaned.append(tag)
    if len(cleaned) > max_tags:
        raise error_cls(f"at most {max_tags} tags are allowed")
    return cleaned
