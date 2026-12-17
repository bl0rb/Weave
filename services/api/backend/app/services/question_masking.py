"""Takes personal data out of a question before it is stored for the search
statistics (app/services/search_statistics.py, ADR 0013): e-mail addresses,
bank accounts, phone, customer and other numbers, dates, addresses with a house
number, licence plates. Questions often come from speech recognition, so numbers
written as words count as well.

When in doubt it masks: a question without its figures still shows what was
asked for. What stays: names of people, which cannot be told from other words,
a number of up to three digits or, in digits, one that looks like a year, unless
a word before it says what it is, an address without a word like "Straße" in it,
and a licence plate in lower case without its hyphen. That is why storing
questions is off by default, and the admin dialog says so about names.
"""

import re
import unicodedata

MASK = '[…]'
MAX_QUESTION_LENGTH = 120
# As many as a request may send. NFKC turns one character into up to 18, and the
# patterns hold up every other request of the process while they run.
_MAX_MASKED_LENGTH = 2000

_FLAGS = re.IGNORECASE

# --- numbers in words, German and English -------------------------------------

_CARDINAL = (
    r'(?!(?:und|ein|zig|sech|sieb)\b)'
    r'(?:null|eins|ein|zwei|zwo|drei(?:ß|ss)ig|drei|vier|fünf|fuenf|sechs|sech|sieben|sieb|acht|neun|zehn|elf|zwölf'
    r'|zwoelf|zwanzig|zig|und|hundert|tausend)+'
    r'|zero|oh|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen'
    r'|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand'
)
# As in spoken dates.
_ORDINAL = (
    rf'(?:{_CARDINAL})s?te[nrsm]?|(?:erst|dritt|siebt|acht)e[nrsm]?|\w*und(?:erst|dritt|siebt|acht)e[nrsm]?'
    r'|first|second|third|(?:four|fif|six|seven|eigh|nin|ten|eleven|twelf|thirteen|fourteen|fifteen|sixteen'
    r'|seventeen|eighteen|nineteen|twentie|thirtie)th'
)
# What people say between two digits.
_FILLER = (
    r'(?:und|dann|doppel\w*|zweimal|dreimal|mal|nochmal|die|der|strich|bindestrich|schrägstrich|minus|punkt|leerzeichen'
    r'|äh|ähm|and|then|double|triple|dash|hyphen|slash|dot)'
)
_BETWEEN = rf'[\s,.;:/_-]{{1,3}}(?:{_FILLER}[\s,.;:/_-]{{1,3}}){{0,2}}'
_NUMBER_WORD = rf'\b(?:{_CARDINAL}|{_ORDINAL})\b'
# In digits, in words, or masked already.
_NUMBER = rf'(?:{_NUMBER_WORD}|\b\d+\b|{re.escape(MASK)})'
# One word for a number of four digits or more, or for digits read out without a
# pause ("nulleinssieben").
_LONG_NUMBER_WORD = re.compile(r'tausend|(?:lf|zehn|zig)hundert|\bnull\w', _FLAGS)
# Two numbers with only this between them are two numbers.
_JOINED = re.compile(r'\d+\W+(?:und|and)\W+\d+|\d{1,3},\d{1,2}', _FLAGS)
_IS_ORDINAL = re.compile(_ORDINAL, _FLAGS)
_IS_CARDINAL = re.compile(_CARDINAL, _FLAGS)
_SPOKEN = re.compile(rf'{_NUMBER}(?:{_BETWEEN}{_NUMBER})*', _FLAGS)


def _mask_spoken(match: re.Match) -> str:
    if MASK in match[0]:
        return MASK
    words = re.findall(r'\w+', match[0])
    cardinals = [word for word in words if _IS_CARDINAL.fullmatch(word)]
    ordinals = [word for word in words if _IS_ORDINAL.fullmatch(word)]
    numbers = len(cardinals) + len(ordinals) + sum(word.isdigit() for word in words)
    if numbers == 1:
        # Like four digits, also a year: one in words is rather one somebody was born in.
        private = _LONG_NUMBER_WORD.search(words[0]) is not None
    elif numbers == 2 and (cardinals or ordinals):
        # "die ersten drei Monate" stays.
        private = not (cardinals and ordinals)
    elif numbers == 2:
        # Both in digits, with something between them that _mask_digits does not
        # read as one number: "471, 823", "47 strich 11".
        private = _count_digits(match[0]) >= (4 if len(words) > 2 else 5) and not _JOINED.fullmatch(match[0])
    else:
        private = True
    return MASK if private else match[0]


# --- numbers in digits ----------------------------------------------------------

_DASHES = '\\-\u2010-\u2015\u2212'
_DIGITS = re.compile(rf'(?<!\w)\+?\(?\d(?:[\s./(){_DASHES}_|]{{0,4}}\d)*')
_TOKEN = re.compile(rf'(?<!\w)[\w./+{_DASHES}]+')
_YEAR = re.compile(r'(?:19|20)\d\d')


def _count_digits(text: str) -> int:
    return sum(character.isdigit() for character in text)


def _mask_digits(match: re.Match) -> str:
    """From four digits on, however they are grouped, except a single year."""
    return match[0] if _count_digits(match[0]) < 4 or _YEAR.fullmatch(match[0]) else MASK


def _mask_code(match: re.Match) -> str:
    """Letters and digits in one word, like KD-123456."""
    mixed = _count_digits(match[0]) >= 4 and any(character.isalpha() for character in match[0])
    return MASK if mixed else match[0]


# --- what is recognized by its form or by the word before it ----------------------

_EMAIL_WORD = r"[\w.+%'-]+"
# The patterns start only where a word does. From every place in it, a long text
# without spaces would take quadratic time.
_EMAIL_START = r"(?<![\w.+%'-])"
_SPOKEN_DOT = r'\s+(?:punkt|dot|unterstrich|underscore|bindestrich|minus|strich)\s+'
# "@" in words, also as "at-Zeichen".
_SPOKEN_AT = r'\s+(?:at|ät|et|klammer\s?affe)(?:[\s-]?zeichen)?\s+'
_EMAILS = (
    # Also as it is dictated: "max punkt muster ät web punkt de".
    re.compile(
        rf'{_EMAIL_START}(?:{_EMAIL_WORD}{_SPOKEN_DOT}){{0,5}}{_EMAIL_WORD}'
        rf'(?:\s*@\s*|\s*[\[({{]\s*(?:at|ät)\s*[\])}}]\s*|{_SPOKEN_AT})'
        rf'[\w-]+(?:(?:\.|{_SPOKEN_DOT})[\w-]+)+', _FLAGS
    ),
    # The dot is easily lost, and the domain may be several words: "max punkt
    # muster at web de", "max at t online punkt de".
    re.compile(
        rf'{_EMAIL_START}(?:{_EMAIL_WORD}{_SPOKEN_DOT}){{0,5}}{_EMAIL_WORD}{_SPOKEN_AT}(?:[\w-]+[\s.]+){{1,3}}(?:(?:punkt|dot)\s+)?'
        r'(?:de|com|net|org|info|eu|at|ch|io)\b', _FLAGS
    ),
    re.compile(r'(?<!\S)\S+\s+(?:ät(?:[\s-]?zeichen)?|at[\s-]?zeichen|klammer\s?affe)\s+\S+', _FLAGS),
    re.compile(r'(?<![^\s@])[^\s@]*\s?@\s?[^\s@]*'),
)
# The bank may be in letters, what follows has digits in every group.
# The separator of the last groups is required: an optional one lets a long word
# that does not fit be split in exponentially many ways.
_IBAN = re.compile(
    r'\b[a-z]{2}\s?\d{2}(?:[\s-]?[a-z0-9]{4}){0,2}(?:[\s-]?\d){6}[a-z0-9]*(?:[\s-](?=[a-z]*\d)[a-z0-9]+)*\b', _FLAGS
)

_VALUE = rf'(?:[\w./+-]*\d[\w./+-]*(?:[\s()-]+[\w./+-]*\d[\w./+-]*)*|{_NUMBER_WORD}(?:{_BETWEEN}{_NUMBER})*)'
# After these a number of any length is private, also a few words later.
_LABELLED = re.compile(
    r'(\b(?:\w*(?:nummern?|nr|number)|(?:\w+-)?(?:id|pin|tan|iban|bic)|kundenid|tel|telefon\w*|handy\w*|mobil\w*|fax\w*'
    r'|durchwahl|festnetz\w*|phone|mobile|kennwort|passwor[dt]|aktenzeichen|kennzeichen|plz|postleitzahl'
    r'|geboren\w*|geburts\w*|jahrgang|born|birthday|birth)\b(?:\W+(?:[^\W\d]+\W+){0,4}?|\s*))'
    rf'{_VALUE}', _FLAGS
)
# After these only three digits or more, directly behind ("Vertrag 12 Monate").
_NAMED = re.compile(
    r'(\b(?:kund|vertrag|versicher|police|schaden|mitglied|konto|personal|rechnung|vorgang|customer|contract|policy|claim'
    r'|account|invoice|member)\w*\s*(?:ist|lautet|is|[:=#])?\s*)(?!(?:19|20)\d\d\b)'
    rf'(?:\d{{3,}}\b|(?=\w*(?:hundert|tausend)){_NUMBER_WORD})', _FLAGS
)

_MONTH = (
    r'(?:jan(?:uar|uary)?|feb(?:ruar|ruary)?|märz?|maerz|mar(?:ch)?|apr(?:il)?|mai|may|jun[ie]?|jul[iy]?|aug(?:ust)?'
    r'|sep(?:t(?:ember)?)?|o[kc]t(?:ober)?|nov(?:ember)?|de[zc](?:ember)?)\b\.?'
)
_DAY = rf'(?:\b\d{{1,2}}(?:\.|st\b|nd\b|rd\b|th\b)?|\b(?:{_ORDINAL})\b)'
_BIRTH_YEAR = rf"(?:,?\s*'?\d{{2,4}}\b|,?\s+{_NUMBER_WORD}(?:{_BETWEEN}{_NUMBER_WORD})*)?"
_DATES = (
    re.compile(rf'{_DAY}\s*(?:of\s+)?{_MONTH}{_BIRTH_YEAR}', _FLAGS),
    re.compile(rf'\b{_MONTH}\s+(?:the\s+)?(?:\d{{1,2}}(?:st|nd|rd|th)?\b|(?:{_ORDINAL})\b){_BIRTH_YEAR}', _FLAGS),
    # A day without its year; with one it has enough digits to be masked anyway.
    re.compile(r'(?<![\w.])\d{1,2}\.\s?\d{1,2}\.(?!\d)'),
)
_STREET = re.compile(
    r'(?<![\w-])[\w-]*(?:straße|strasse|str\b\.?|gasse|allee|platz|weg|ufer|damm|ring|street|road|avenue)'
    rf'(?:\s*\d{{1,4}}|\s+{_NUMBER_WORD})(?:\s?[a-z])?\b', _FLAGS
)
_PLATES = (
    re.compile(r'\b[a-zäöü]{1,3}-[a-z]{1,2}[\s-]?\d{1,4}[eh]?\b', _FLAGS),
    # Without the hyphen only in capitals: "ist ab 12" is none.
    re.compile(r'\b[A-ZÄÖÜ]{1,3}\s[A-Z]{1,2}\s\d{1,4}[EH]?\b'),
)


def mask_question(question: str) -> str | None:
    """The question as it may be stored: masked first and cut second, because
    half a number would no longer look like one. In lower case and without its
    end mark, so that the same question counts as the same. None when nothing
    but masks is left."""
    text = unicodedata.normalize('NFKC', question)
    # Invisible characters could sit between two digits.
    text = ''.join(character for character in text if unicodedata.category(character) != 'Cf')
    if len(text) > _MAX_MASKED_LENGTH:
        # At a space: half a number would not look like one.
        text = text[:_MAX_MASKED_LENGTH].rpartition(' ')[0]
    for pattern in _EMAILS:
        text = pattern.sub(MASK, text)
    text = _IBAN.sub(MASK, text)
    for pattern in (*_DATES, _STREET, *_PLATES):
        text = pattern.sub(MASK, text)
    for pattern in (_LABELLED, _NAMED):
        text = pattern.sub(lambda match: match[1] + MASK, text)
    text = _TOKEN.sub(_mask_code, text)
    text = _DIGITS.sub(_mask_digits, text)
    text = _SPOKEN.sub(_mask_spoken, text)
    text = ' '.join(text.lower().split()).strip(' ?!.,;:')
    if not any(character.isalpha() for character in text):
        return None
    return text[:MAX_QUESTION_LENGTH].rstrip()
