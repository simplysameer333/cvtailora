"""Contact details and links in AI output must come from the candidate.

Hidden text in a job advert can ask the model to swap in someone else's email,
phone or link. Recruiters would then write to the attacker, so this is checked in
code rather than left to a model.
"""
from __future__ import annotations

import re

_LINK = re.compile(r"(?:https?://|www\.)[^\s<>\"')\]]+|[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+", re.I)
_URL_FIELDS = ("linkedin", "github", "website")


def _squash(text: str) -> str:
    """Lower-case, no whitespace (PDF text breaks long links), no scheme or www."""
    return re.sub(r"https?://|www\.|\s", "", str(text).lower())


def _known(link: str, source: str) -> bool:
    return _squash(link).rstrip("/.,;") in source


def remove_foreign_links(value, source_text: str):
    """Strip emails and URLs absent from the source, at any depth of `value`."""
    source = _squash(source_text)

    def clean(v):
        if isinstance(v, str):
            return _LINK.sub(lambda m: m[0] if _known(m[0], source) else "", v)
        if isinstance(v, list):
            return [clean(i) for i in v]
        if isinstance(v, dict):
            return {k: clean(i) for k, i in v.items()}
        return v
    return clean(value)


def keep_candidate_contacts(resume: dict, source_text: str) -> dict:
    resume = remove_foreign_links(resume, source_text)
    contact = resume.get("contact")
    if not isinstance(contact, dict):
        return resume
    source, digits = _squash(source_text), re.sub(r"\D", "", source_text)
    contact = dict(contact)
    for field in _URL_FIELDS:        # these may be bare domains, which _LINK doesn't match
        if contact.get(field) and not _known(contact[field], source):
            contact[field] = ""
    # Last 8 digits: the model may add or drop a country code or leading zero.
    phone = re.sub(r"\D", "", str(contact.get("phone") or ""))[-8:]
    if phone and phone not in digits:
        contact["phone"] = ""
    return {**resume, "contact": contact}
