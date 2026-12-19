"""Answer-role validation (code, not prompts).

A verbatim quote proves only that some text exists. It does not prove that the text *answers* a
field for the right party. Two checks close that gap for the Contractor's forms:

* A value that merely repeats the field's own prompt (or reads as an instruction to the person
  filling the form) is not an answer.
* A field about the Manufacturer itself (contact, signature, company identity) can only be
  answered from text that is about the Manufacturer. Tender documents are written by the
  Contractor, so their contacts and names belong to the Contractor. Evidence that names the
  Contractor, or names no party at all, fails closed.

Both checks return a ``RejectionReason`` code; text is never kept or logged.
"""

from __future__ import annotations

import re
from typing import Final, Literal

from src.shared.schemas import FieldDef, RejectionReason

PartyKind = Literal["signature", "contact", "identity"]

_MANUFACTURER_PARTY = re.compile(
    r"\b(?:manufacturer|supplier|vendor|bidder|tenderer|seller|offeror|respondent)\b",
    re.IGNORECASE,
)
_CONTRACTOR_PARTY = re.compile(
    r"\b(?:contractor|purchaser|buyer|client|employer|owner|principal|end[- ]user|operator"
    r"|procurement|issuer|enquirer|inquirer|epc)\b",
    re.IGNORECASE,
)
_SIGNATURE = re.compile(
    r"\b(?:signature|signed|signatory|sign(?:ing)?\s+(?:by|off)"
    r"|authori[sz]ed\s+(?:person|representative|signatory))\b",
    re.IGNORECASE,
)
_CONTACT = re.compile(r"\b(?:contact|e-?mail|phone|telephone|tel|fax|mobile)\b", re.IGNORECASE)
_IDENTITY = re.compile(
    r"\b(?:company|legal|trading|registered)\s+(?:name|address)\b"
    r"|\b(?:company|bidder|supplier|manufacturer|vendor)\s+(?:name|address)\b"
    r"|\bname\s+of\s+(?:the\s+)?(?:company|bidder|supplier|manufacturer|vendor|representative)\b"
    r"|\b(?:registration|vat|tax)\s+(?:no|number|id)\b"
    r"|\bbank\b|\brepresentative\b",
    re.IGNORECASE,
)
# Which Manufacturer profile attributes can answer which kind of party field. The first matching
# hint decides; a signature has none, because only the Manufacturer can give it.
_ATTRIBUTE_HINTS: Final[tuple[tuple[re.Pattern[str], frozenset[str]], ...]] = (
    (re.compile(r"e-?mail", re.IGNORECASE), frozenset({"contact_email"})),
    (
        re.compile(r"\b(?:phone|telephone|tel|fax|mobile)\b", re.IGNORECASE),
        frozenset({"contact_phone"}),
    ),
    (re.compile(r"address", re.IGNORECASE), frozenset({"registered_address"})),
    (re.compile(r"\b(?:vat|tax)\b", re.IGNORECASE), frozenset({"vat_no"})),
    (re.compile(r"registration", re.IGNORECASE), frozenset({"company_registration_no"})),
    (re.compile(r"\bbank\b", re.IGNORECASE), frozenset({"bank_details"})),
    (
        re.compile(r"\b(?:contact|representative|person)\b", re.IGNORECASE),
        frozenset({"contact_name"}),
    ),
    (re.compile(r"\bname\b", re.IGNORECASE), frozenset({"legal_name", "trading_name"})),
)
# A value that starts like an instruction to the form's filler is the form's own text.
_INSTRUCTION = re.compile(
    r"^\s*(?:please\s+|kindly\s+)?(?:state|provide|enter|specify|indicate|describe|insert"
    r"|fill\s+in|advise|attach)\s+\w+"
    r"|\bto\s+be\s+(?:filled|completed)\s+(?:in\s+|out\s+)?by\b",
    re.IGNORECASE,
)
_WORDS = re.compile(r"[a-z0-9]+")
MIN_SUBSET_WORDS: Final = 4


def _text(field_def: FieldDef) -> str:
    return " ".join([field_def.label, *field_def.synonyms])


def _words(text: str) -> list[str]:
    return _WORDS.findall(text.casefold())


def manufacturer_party_field(field_def: FieldDef) -> PartyKind | None:
    """What kind of Manufacturer-side field this is (contact, signature or company identity),
    or None for any other field, including fields that name a Contractor-side party."""
    text = _text(field_def)
    if _CONTRACTOR_PARTY.search(text):
        return None
    if _SIGNATURE.search(text):
        return "signature"
    if _CONTACT.search(text):
        return "contact"
    if _IDENTITY.search(text):
        return "identity"
    return None


def profile_attributes_for(field_def: FieldDef) -> frozenset[str] | None:
    """The profile attributes that may answer a Manufacturer-side field; None when the field is
    not one (any attribute the model points to is then left to the existing rules)."""
    kind = manufacturer_party_field(field_def)
    if kind is None:
        return None
    if kind == "signature":
        return frozenset()
    text = _text(field_def)
    return next((names for rx, names in _ATTRIBUTE_HINTS if rx.search(text)), frozenset())


def repeats_prompt(field_def: FieldDef, value: str | None) -> bool:
    """The value is the field's own label or synonym, only words of it, or an instruction."""
    words = _words(value or "")
    if not words:
        return False
    if _INSTRUCTION.search(value or ""):
        return True
    prompts = [_words(t) for t in (field_def.label, *field_def.synonyms)]
    if any(words == p for p in prompts):
        return True
    vocabulary = {w for p in prompts for w in p}
    return len(words) >= MIN_SUBSET_WORDS and set(words) <= vocabulary


def about_manufacturer(evidence: str) -> bool:
    """The evidence names the Manufacturer's side and not the Contractor's; anything else
    (no party, or both) cannot tell whose contact or name it is."""
    return bool(_MANUFACTURER_PARTY.search(evidence)) and not _CONTRACTOR_PARTY.search(evidence)


def role_failure(
    field_def: FieldDef, value: str | None, quote: str, record: str | None = None
) -> RejectionReason | None:
    """Why verified text still does not answer the field for the right party, else None.

    ``record`` is the sentence or table row holding the quote; the quote alone stands in for it.
    """
    if repeats_prompt(field_def, value):
        return RejectionReason.PROMPT_AS_ANSWER
    if manufacturer_party_field(field_def) is not None and not about_manufacturer(record or quote):
        return RejectionReason.WRONG_PARTY
    return None
