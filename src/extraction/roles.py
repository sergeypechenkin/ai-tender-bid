"""Answer-role validation (code, not prompts).

A verbatim quote proves only that some text exists. It does not prove that the text *answers* a
field for the right party. Three narrow checks close that gap for the Contractor's forms:

* A value that merely repeats the field's own question (or an instruction to the person filling
  the form) is not an answer.
* A field about the Manufacturer itself (contact, signature, company identity) is answered only
  from text that *labels* the value as the Manufacturer's (``Supplier e-mail: ...``). A party
  word that merely appears nearby does not count, and a quote that spans records, or a field
  whose owner is unclear, fails closed.
* A Manufacturer signature is never written automatically: it stays an open decision.

Whose field it is comes from the field's own label, else its section title. Each check returns a
``RejectionReason`` code; text is never kept or logged.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Final, Literal

from src.extraction.quotes import normalise_text, token_edges
from src.shared.schemas import ExpectedType, FieldDef, FieldValue, RejectionReason, Status

FieldKind = Literal["signature", "contact", "identity"]
Owner = Literal["manufacturer", "contractor", "ambiguous"]

_MANUFACTURER = r"(?:manufacturer|supplier|vendor|bidder|tenderer|seller|offeror|respondent)"
_CONTRACTOR = (
    r"(?:contractor|customer|purchaser|buyer|client|employer|owner"
    r"|principal(?!\s+(?:contact|representative|signatory)\b)|end[- ]user"
    r"|operator|procurement|issuer|enquirer|inquirer|epc)"
)
_MANUFACTURER_WORD = re.compile(rf"\b{_MANUFACTURER}\b", re.IGNORECASE)
_CONTRACTOR_WORD = re.compile(rf"\b{_CONTRACTOR}\b", re.IGNORECASE)
_LEADING_PARTY = re.compile(rf"^\W*(?:the\s+)?({_MANUFACTURER}|{_CONTRACTOR})\b", re.IGNORECASE)

# Field kinds name personal communication or company/account details, never a bare word such as
# "contact", "bank" or "representative" (``Material in contact with process fluid``,
# ``Performance bank guarantee``, ``Representative sample size`` are technical or commercial).
_SIGNATURE = re.compile(r"\b(?:signature|signatory|sign(?:ed|ing)?\s+(?:by|off))\b", re.IGNORECASE)
_CONTACT = re.compile(
    r"\b(?:e-?mail|phone|telephone|tel|fax)\b"
    r"|\bmobile\s+(?:phone|number|no)\b"
    r"|\bcontact\s+(?:person|name|details|information|info|number|no|for|at)\b"
    r"|\b(?:name|person)\s+of\s+(?:the\s+)?contact\b"
    r"|^\W*(?:\w+(?:'s)?\s+)?contact\W*$",
    re.IGNORECASE,
)
_IDENTITY = re.compile(
    r"\b(?:company|legal|trading|registered|business)\s+(?:office\s+)?(?:name|address)\b"
    rf"|\b(?:{_MANUFACTURER}|{_CONTRACTOR})(?:'s)?\s+(?:name|address)\b"
    rf"|\bname\s+of\s+(?:the\s+)?(?:company|{_MANUFACTURER}|{_CONTRACTOR}|representative)\b"
    r"|\b(?:authori[sz]ed\s+)?representative(?:'s)?\s+name\b"
    r"|\b(?:company\s+)?registration\s+(?:no|number|id)\b|\b(?:vat|tax)\s+(?:no|number|id)\b"
    r"|\bbank\s+(?:name|account|details|address)\b|\b(?:iban|swift)\b",
    re.IGNORECASE,
)
# A bare label (``Name``, ``Address``) is the party's own detail only under a section that says
# so (``Supplier details``).
_BARE_IDENTITY = re.compile(r"^\W*(?:name|address|name\s+and\s+address)\W*$", re.IGNORECASE)
_SUBORDINATE = re.compile(r"\bsub[- ]?(?:supplier|vendor|contractor)\b", re.IGNORECASE)
_PARTY_SECTION = re.compile(r"\b(?:details|information|particulars|data|profile)\b", re.IGNORECASE)
# Wording that is not a request for the party's own detail: a communication method (``Delivery
# notification by e-mail``), a question about a requirement (``Is a signature required ...?``).
_METHOD = re.compile(r"\b(?:by|via|through|using|per)\s+(?:e-?mail|phone|telephone|fax)\b", re.I)
_REQUIREMENT_QUESTION = re.compile(
    r"^\W*(?:is|are|does|do|can|will|must|should|has|have|shall)\b", re.IGNORECASE
)
_REQUIREMENT_CONTEXT = re.compile(
    r"\b(?:required|needed|necessary|mandatory)\s+(?:on|for|in|at)\b",
    re.IGNORECASE,
)
# Recipient wording (``Contact person for Contractor correspondence``) names who receives, not
# whose details are asked for.
_RECIPIENT = re.compile(
    rf"\b(?:for|to)\s+(?:the\s+)?(?:{_MANUFACTURER}|{_CONTRACTOR})(?:['\u2019]s)?\s+"
    r"(?:correspondence|communications?|notices?|queries|enquiries|inquiries|questions"
    r"|clarifications?|matters)\b",
    re.IGNORECASE,
)
_ALTERNATIVE = re.compile(
    rf"\b(?:{_MANUFACTURER}|{_CONTRACTOR})\b\s*(?:/|&|\b(?:or|and|and/or)\b)\s*(?:the\s+)?"
    rf"(?:{_MANUFACTURER}|{_CONTRACTOR})\b",
    re.IGNORECASE,
)

# Which Manufacturer profile attributes can answer a field. The first matching hint decides.
# There is no fax attribute, so a fax field stays open; a legal or trading qualifier picks its
# own name, and only an unqualified name accepts either. Only a whole bank-details field takes
# ``bank_details``: IBAN, SWIFT, bank name or bank address are parts of it and stay open.
_FAX = re.compile(r"\bfax\b", re.IGNORECASE)
_BANK_DETAILS = re.compile(
    r"^\W*(?:\w+\s+)?bank(?:ing)?\s+(?:account\s+)?(?:details|information)\W*$", re.IGNORECASE
)
_BANK = re.compile(r"\bbank(?:ing)?\b|\b(?:iban|swift)\b", re.IGNORECASE)
_HINTS: Final[tuple[tuple[re.Pattern[str], frozenset[str]], ...]] = (
    (re.compile(r"e-?mail", re.IGNORECASE), frozenset({"contact_email"})),
    (
        re.compile(
            r"\b(?:phone|telephone|tel|mobile)\b|\bcontact\s+(?:number|no)\b", re.IGNORECASE
        ),
        frozenset({"contact_phone"}),
    ),
    (re.compile(r"address", re.IGNORECASE), frozenset({"registered_address"})),
    (re.compile(r"\b(?:vat|tax)\b", re.IGNORECASE), frozenset({"vat_no"})),
    (re.compile(r"registration", re.IGNORECASE), frozenset({"company_registration_no"})),
    (
        re.compile(r"\b(?:contact|representative|person)\b", re.IGNORECASE),
        frozenset({"contact_name"}),
    ),
)
_LEGAL = re.compile(r"\blegal\b", re.IGNORECASE)
_TRADING = re.compile(r"\btrading\b", re.IGNORECASE)
_NAME = re.compile(r"\bname\b", re.IGNORECASE)


@dataclass(frozen=True)
class PartyField:
    """A field about one party's own details: what it asks for, and whether whose is unclear."""

    kind: FieldKind
    owner: Owner | None = None

    @property
    def contractor(self) -> bool:
        return self.owner == "contractor"

    @property
    def ambiguous(self) -> bool:
        return self.owner == "ambiguous"


def _owner(text: str) -> Owner | None:
    """Which party ``text`` names. Both parties named: unclear when they are offered as
    alternatives (``Supplier or Contractor``), else the one it starts with."""
    text = _RECIPIENT.sub(" ", text)
    if _SUBORDINATE.search(text):
        return "ambiguous"
    manufacturer = bool(_MANUFACTURER_WORD.search(text))
    contractor = bool(_CONTRACTOR_WORD.search(text))
    if manufacturer != contractor:
        return "manufacturer" if manufacturer else "contractor"
    if not manufacturer:
        return None
    if _ALTERNATIVE.search(text):
        return "ambiguous"
    lead = _LEADING_PARTY.match(text)
    if lead is None:
        return "ambiguous"
    return "manufacturer" if _MANUFACTURER_WORD.fullmatch(lead.group(1)) else "contractor"


def _text(field_def: FieldDef) -> str:
    return " ".join([field_def.label, *field_def.synonyms])


def classify(field_def: FieldDef, section_title: str | None = None) -> PartyField | None:
    """The kind of party-details field (contact, signature, identity) and whose it is, or None
    for any other (technical or commercial) field. The label decides who owns the field; the
    section title is consulted only when the label names no party. A form fills in the
    Manufacturer's own details, so a field naming no party at all is the Manufacturer's; a
    Contractor-owned one is reported as such, never treated like a technical field. A yes/no
    question, a requirement (``Is a signature required?``) and a communication method
    (``Delivery notification by e-mail``) are not requests for a party's own details."""
    text = _text(field_def)
    if field_def.expected_type is ExpectedType.BOOLEAN or _REQUIREMENT_QUESTION.search(text):
        return None
    if requirement := _REQUIREMENT_CONTEXT.search(text):
        text = text[: requirement.start()]
        if not _owner(text):
            return None
    text = _METHOD.sub(" ", text)
    in_party_section = bool(
        section_title and _owner(section_title) is not None and _PARTY_SECTION.search(section_title)
    )
    if _SIGNATURE.search(text):
        kind: FieldKind = "signature"
    elif _CONTACT.search(text):
        kind = "contact"
    elif _IDENTITY.search(text) or (in_party_section and _BARE_IDENTITY.match(field_def.label)):
        kind = "identity"
    else:
        return None
    owner = _owner(text) or (_owner(section_title) if section_title else None)
    return PartyField(kind, owner or "manufacturer")


def manufacturer_party_field(
    field_def: FieldDef, section_title: str | None = None
) -> FieldKind | None:
    found = classify(field_def, section_title)
    return found.kind if found and not found.contractor else None


def is_contractor_party_field(field_def: FieldDef, section_title: str | None = None) -> bool:
    """A contact, signature or identity field asking for the Contractor's own details: its
    answer is Contractor evidence, never Manufacturer profile or catalog data."""
    found = classify(field_def, section_title)
    return bool(found and found.contractor)


def is_manufacturer_signature(field_def: FieldDef, section_title: str | None = None) -> bool:
    return manufacturer_party_field(field_def, section_title) == "signature"


def profile_attributes_for(
    field_def: FieldDef, section_title: str | None = None
) -> frozenset[str] | None:
    """The profile attributes that may answer a Manufacturer-side field; None when the field is
    not one. A signature, a field of unclear ownership and one without a matching attribute
    (fax) get an empty set: they are never filled automatically."""
    found = classify(field_def, section_title)
    if found is None or found.contractor:
        return None
    if found.kind == "signature" or found.ambiguous:
        return frozenset()
    text = _text(field_def)
    if _FAX.search(text):
        return frozenset()
    if _BANK.search(text):
        return frozenset({"bank_details"}) if _BANK_DETAILS.match(field_def.label) else frozenset()
    for rx, names in _HINTS:
        if rx.search(text):
            return names
    if _NAME.search(text):
        legal, trading = bool(_LEGAL.search(text)), bool(_TRADING.search(text))
        if legal != trading:
            return frozenset({"legal_name" if legal else "trading_name"})
        return frozenset() if legal else frozenset({"legal_name", "trading_name"})
    return frozenset()


def signature_decision(key: tuple[str, str | None]) -> FieldValue:
    """A signature is the Manufacturer's to give: open, never taken from a document, the profile
    or the catalog."""
    return FieldValue(
        field_id=key[0],
        line_item_key=key[1],
        status=Status.MANUFACTURER_DECISION,
        notes="Signature or authorisation by the Manufacturer; left open.",
    )


# --- the field's own question ------------------------------------------------------------------

_INSTRUCTION = re.compile(
    r"^\s*(?:(?:please|kindly)\s+)?(?:state|provide|enter|specify|indicate|describe|insert"
    r"|fill\s+in|advise|attach|confirm|give)\b",
    re.IGNORECASE,
)
_PLACEHOLDER = re.compile(
    r"^\s*to\s+be\s+(?:filled|completed)(?:\s+(?:in|out))?\s+by(?:\s+the)?\s+\w+[\s.!:;]*$",
    re.IGNORECASE,
)
_LEAD_WORDS = frozenset(
    "please kindly state provide enter specify indicate describe insert fill in advise attach "
    "confirm give the a an your".split()
)
_WORDS = re.compile(r"[a-z0-9]+")
_PARENTHESES = re.compile(r"\([^)]*\)")
_SIGNOFF_SEPARATOR = re.compile(r"\s*[/&]\s*|\s+and\s+", re.IGNORECASE)
_SIGNOFF_PARTS = frozenset({"name", "title", "date", "position", "signature", "designation"})
_SCOPE_DEFINITION = re.compile(
    r"^(?:scope of supply )?(?:means |is )?all "
    r"(?:activities|goods|materials|obligations|services|works?)"
    r"(?: and (?:activities|goods|materials|obligations|services|works?))* "
    r"to be (?:carried out|performed|provided|supplied) by (?:or on behalf of )?"
    r"(?:the )?(?:manufacturer|supplier|vendor) under (?:the |this )?"
    r"(?:contract|purchase order|agreement)$"
)


def _words(text: str) -> list[str]:
    return _WORDS.findall(text.casefold())


def _question(text: str, *, label: bool = True) -> list[str]:
    """The words of the question itself: for a label, without a parenthesised hint (``Design
    code (ASME VIII Div 1)`` asks for the code; the standard is what an answer says), and in
    both cases without leading instruction wording. A value keeps its parentheses: ``Material
    (316L)`` is an answer."""
    words = _words(_PARENTHESES.sub(" ", text) if label else text)
    start = 0
    while start < len(words) and words[start] in _LEAD_WORDS:
        start += 1
    return words[start:]


def _contained(part: list[str], whole: list[str]) -> bool:
    return any(whole[i : i + len(part)] == part for i in range(len(whole) - len(part) + 1))


def repeats_prompt(field_def: FieldDef, value: str | None) -> bool:
    """The value is the field's own question or a placeholder, not an answer to it.

    A value that only starts like an instruction (``Provide EN 10204 3.1 certificates``,
    ``State Street 12``) is an answer unless everything it says is already in the question. A
    fragment copied out of an instruction-led label (``Please state the delivery period`` with
    the value ``delivery period``) is the prompt too, unless it adds a number.
    """
    text = value or ""
    words = _words(text)
    if not words:
        return False
    if _PLACEHOLDER.match(text):
        return True
    labels = [field_def.label, *field_def.synonyms]
    if words in [_words(t) for t in labels]:
        return True
    if len(words) == 1 and words[0] in _SIGNOFF_PARTS:
        for label in labels:
            parts = {" ".join(_question(part)) for part in _SIGNOFF_SEPARATOR.split(label)}
            if {"date", words[0]} <= parts <= _SIGNOFF_PARTS and len(parts) >= 2:
                return True
    body = _question(text, label=False)
    questions = [_question(t) for t in labels]
    if body and body in questions:
        return True
    if ["scope", "of", "supply"] in questions and _SCOPE_DEFINITION.fullmatch(" ".join(words)):
        return True
    if _INSTRUCTION.match(text) and len(words) > 1:
        vocabulary = {w for t in labels for w in _question(t)}
        return set(body) <= vocabulary
    if body and not any(ch.isdigit() for ch in text):
        return any(
            _INSTRUCTION.match(t) and " or " not in t.casefold() and _contained(body, _question(t))
            for t in labels
        )
    return False


# --- who the evidence is about -----------------------------------------------------------------

# A label that attributes what follows to the Manufacturer: ``Supplier e-mail:``, ``Name of
# bidder:`` or a table cell ``| Supplier |``. Only attribute nouns may sit between the party
# word and the separator, so ``Supplier shall send requests to ...`` is not a label.
_NOUN = (
    r"(?:contact|person|name|e-?mail|address|phone|telephone|tel|fax|mobile|number|no|details"
    r"|information|company|legal|trading|registered|business|representative|authori[sz]ed"
    r"|signature|signatory|registration|vat|tax|id|bank|account|office)"
)
_LABEL_START = r"(?:^|(?<=[|;\n]))\s*(?:(?:[-*\u2022]|\(?\d+[.)])\s*)?"


def _attribution_label(party: str) -> re.Pattern[str]:
    return re.compile(
        rf"{_LABEL_START}\b{party}\b(?:['\u2019]s)?(?:\s+{_NOUN})*\s*[:|=]"
        rf"|{_LABEL_START}\b{_NOUN}(?:\s+{_NOUN})*\s+(?:of|at)\s+(?:the\s+)?{party}\b\s*[:|=]",
        re.IGNORECASE,
    )


_ATTRIBUTION = _attribution_label(_MANUFACTURER)
_CONTRACTOR_ATTRIBUTION = _attribution_label(_CONTRACTOR)
# What a label or a field asks for. A specific attribute must match; "name" is the fallback for
# a field, and a label that names no attribute (``Supplier:``) fits any field.
_SPECIFIC: Final[dict[str, re.Pattern[str]]] = {
    "email": re.compile(r"e-?mail", re.IGNORECASE),
    "phone": re.compile(r"\b(?:phone|telephone|tel|mobile)\b", re.IGNORECASE),
    "fax": re.compile(r"\bfax\b", re.IGNORECASE),
    "address": re.compile(r"\baddress\b", re.IGNORECASE),
    "registration": re.compile(r"\bregistration\b", re.IGNORECASE),
    "tax": re.compile(r"\b(?:vat|tax)\b", re.IGNORECASE),
    "bank": re.compile(r"\b(?:bank|account|iban|swift)\b", re.IGNORECASE),
    "signature": re.compile(r"\b(?:signature|signatory)\b", re.IGNORECASE),
}
_PERSON_NAME = re.compile(r"\b(?:contact|person|representative)\b", re.IGNORECASE)
_EMAIL_ADDRESS = re.compile(r"\be-?mail\s+address\b", re.IGNORECASE)
# Between the label and the value only whitespace and a title may stand: the value is the
# labelled one, not later prose or a later table cell.
_ADJACENT = re.compile(r"\s*(?:(?:mr|mrs|ms|dr|prof|eng)\.?\s+)?", re.IGNORECASE)


def _attributes(text: str, *, fallback: bool) -> set[str]:
    text = _EMAIL_ADDRESS.sub("email", text)
    found = {name for name, rx in _SPECIFIC.items() if rx.search(text)}
    if not found:
        if _PERSON_NAME.search(text):
            found = {"person_name"}
        elif fallback or _NAME.search(text):
            found = {"company_name"}
    return found


def _flexible(text: str) -> re.Pattern[str] | None:
    """The text as a pattern that ignores whitespace and table pipes between its words."""
    words = normalise_text(text).split()
    return re.compile(r"[\s|]+".join(map(re.escape, words)), re.IGNORECASE) if words else None


def _attributed_to_party(
    record: str, quote: str, value: str | None, field_text: str, *, contractor: bool = False
) -> bool:
    """The value stands directly after a label that gives it as the requested party's own.

    The label (``Supplier e-mail:``, ``Name of bidder:``, a ``| Supplier |`` cell) must name
    the requested party and, when it names an attribute, the attribute the field asks for. The
    value must follow it immediately, in the same cell: directives (``Supplier e-mail: Send
    correspondence to ...``) and values of a later cell do not qualify.
    """
    text = unicodedata.normalize("NFC", record).replace("\\|", " ")
    pattern = _flexible(quote)
    if pattern is None:
        return False
    inner = _flexible(value) if value else None
    label_pattern = _CONTRACTOR_ATTRIBUTION if contractor else _ATTRIBUTION
    other = _MANUFACTURER_WORD if contractor else _CONTRACTOR_WORD
    for found in pattern.finditer(text):
        if not token_edges(text, *found.span()):
            continue
        hits = inner.finditer(text, *found.span()) if inner else (found,)
        for hit in hits:
            start, end = hit.span()
            if not token_edges(text, start, end) or re.search(r"[|;\n]", text[start:end]):
                continue
            labels = [m for m in label_pattern.finditer(text, 0, start)]
            if not labels or not _ADJACENT.fullmatch(text[labels[-1].end() : start]):
                continue
            if other.search(re.split(r"[|;\n]", text[start:], maxsplit=1)[0]):
                continue
            label = _attributes(labels[-1].group(0), fallback=False)
            if not label or label & _attributes(field_text, fallback=True):
                return True
    return False


_ADDRESSED = re.compile(
    r"\b(?:advised|confirmed|provided|stated|completed|supplied|filled(?:\s+in)?)\s+by\s+"
    rf"(?:the\s+)?{_MANUFACTURER}\b"
    rf"|\b{_MANUFACTURER}\s+(?:to|shall|will|must|should)\s+(?:advise|confirm|provide|state|complete)\b",
    re.IGNORECASE,
)


def marker_failure(
    field_def: FieldDef,
    quote: str,
    record: str | None = None,
    section_title: str | None = None,
) -> RejectionReason | None:
    """Why a ``VTA``/``VTC`` stated in a source is not the Manufacturer's marker for this field.

    A marker carries no personal data, so text naming no party is the form's own marker for the
    field. A field of unclear ownership, or a record that names only the Contractor
    (``Contractor contact e-mail: VTA``), is not; a record naming both must attribute it to the
    Manufacturer (``Supplier e-mail: VTA``) or say the Manufacturer is to advise or confirm.
    """
    found = classify(field_def, section_title)
    if found is None or found.contractor:
        return None
    if found.ambiguous:
        return RejectionReason.WRONG_PARTY
    if record is not None and not record.strip():
        return RejectionReason.WRONG_PARTY  # the quote spans records: its owner cannot be told
    text = quote if record is None else record
    manufacturer, contractor = (
        bool(_MANUFACTURER_WORD.search(text)),
        bool(_CONTRACTOR_WORD.search(text)),
    )
    if not contractor:
        return None
    if manufacturer and (
        _ADDRESSED.search(quote) or _attributed_to_party(text, quote, None, _text(field_def))
    ):
        return None
    return RejectionReason.WRONG_PARTY


def role_failure(
    field_def: FieldDef,
    value: str | None,
    quote: str,
    record: str | None = None,
    section_title: str | None = None,
) -> RejectionReason | None:
    """Why verified text still does not answer the field for the right party, else None.

    ``record`` is the sentence or table row holding the quote. An empty record (the quote spans
    records) fails a Manufacturer-side field; only ``None`` (none supplied) stands in the quote.
    """
    if repeats_prompt(field_def, value):
        return RejectionReason.PROMPT_AS_ANSWER
    found = classify(field_def, section_title)
    if found is None:
        return None
    if found.ambiguous or not _attributed_to_party(
        quote if record is None else record,
        quote,
        value,
        _text(field_def),
        contractor=found.contractor,
    ):
        return RejectionReason.WRONG_PARTY
    return None
