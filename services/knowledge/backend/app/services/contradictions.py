"""Contradiction *candidates* between documents of one knowledge space.

Run by app/workers/tasks.py's index pipeline right after a document's index
commit (see `_report_contradiction_candidates` there); the result is reported
best-effort to Weave-Ingest's `POST /api/v1/quality/contradictions`
(app/services/ingest_client.py's `report_contradictions`), which turns each
unordered document pair into a `contradiction` review task for the space's
knowledge owners.

THIS IS A HEURISTIC, NOT A FACT CHECKER. It only flags *possible*
contradictions for a human to look at -- it never edits, blocks or ranks
anything itself, and false positives (and misses) are expected. It is kept
deliberately conservative so the review inbox is not flooded:

1. Scope: only chunks of OTHER documents with status `indexed` in the SAME
   `collection_slug` (documents without a collection are never checked),
   embedded with the SAME embedding model (cosine across models is
   meaningless), and never the document's own lineage (earlier or later
   versions linked through `previous_job_id`) -- a new version is supposed
   to differ from the old one.
2. Semantic closeness: cosine similarity of the two chunk embeddings must be
   >= settings.contradiction_min_similarity (default 0.86). Postgres asks
   pgvector (`<=>`, HNSW) for the top `_TOP_K_PER_CHUNK` neighbours per
   chunk; SQLite (local dev, the pytest suite) computes cosine in Python
   over at most `_SQLITE_MAX_CANDIDATE_CHUNKS` candidate chunks.
3. Noise masking: before any fact is extracted, spans that only *look*
   like data are blanked out with spaces (character offsets stay intact,
   so excerpts are still cut from the original text): fenced code (fence
   at line start) and inline code, markdown link/image targets `](...)`, URLs (`http(s)://`,
   `www.`), e-mail addresses, UUIDs, long hex/alphanumeric ids
   (`7c4bed78`, `ff6a-43c5`, `a1b2c3d4e5`), file paths (`/jobs/x/y`,
   `a/b/c`, `C:\\...`), file names (`bericht-2024.pdf`) and phone/fax
   numbers (`Tel. 089 123456-10`, `+49 30 ...`, `030 987654-22`). The digits of
   `/jobs/7c4bed78-ff6a-43c5-...` therefore never become facts.
4. Fact tokens: both chunks must contain "fact tokens" (see
   `extract_facts`): dates (`1.4.2026`, `01.04.26`, `2026-04-01`), money
   (`50 €`, `EUR 1.200,50`), percentages (`19 %`, `19 Prozent`), durations
   (`30 Tage`, `6 Wochen`, `2 days`), a few measures (`km`, `kg`, `GB`, ...)
   and bare numbers with at least two digits. Single digits, list markers,
   dotted section numbers (`3.2.1`) and numbers glued to letters (`43c5`,
   `12a`) are ignored, and so is a bare year (`1998 gegründet`) unless a
   noun follows it (`2024 Paletten`).
5. Anchor: each fact gets up to `_ANCHOR_WORDS` content words directly
   preceding it (nearest first), scanning at most `_ANCHOR_MAX_TOKENS` words
   back and never across a sentence end (a period after a known
   abbreviation such as `ca.`/`z.B.` is none), comma, semicolon, parenthesis,
   line break or another number; only when there is none, the content words
   directly following it are used instead. Content words have >= 3 letters
   and are not stop words; the stop words include filler and reference words
   (`siehe`, `vgl`, `FAQ`, `Seite`, `Abschnitt`, `Nr`, `see`, `section`, ...)
   so they are never an anchor. A reference word directly before the value
   ends the scan with no anchor and no fallback to the words after it:
   "siehe FAQ 10", "Kapitel 12", "section 15" name a place in a document,
   not a value of a subject. Two facts share an
   anchor when the nearest anchor word of either one is among the other's
   anchor words.
6. Conflict: a fact in one chunk and a fact in the other are a conflicting
   pair when they are of the same kind and unit, have different normalized
   values, neither value occurs (same kind/unit) anywhere in the other chunk,
   AND
   - bare numbers (kind `number`): they share an anchor, AND a content word
     directly following either number (the counted noun, "12 Räume") is
     the other's counted noun or one of its anchors ("12 Räume" vs.
     "40 Parkplätze" in the same building is no conflict);
   - everything else (dates, money, percentages, durations, measures): they
     share an anchor, OR the nearest anchor of either one is among the
     other's context words, OR the words around them (`_CONTEXT_CHARS` on
     each side, stop words and unit words removed) share at least two words.
   Words are compared with umlauts folded and light suffix stemming.
   "Kündigungsfrist 30 Tage" vs. "Kündigungsfrist 14 Tage" qualifies,
   "Lieferzeit 3 Tage" vs. "Kündigungsfrist 14 Tage" and "Version 12" vs.
   "Raum 15" do not.

Each report carries `conflicts`: up to `_MAX_FACTS_PER_REPORT` entries
`{"label", "value", "other_value"}` -- `label` is the shared anchor in the
source chunk's surface form ("Kündigungsfrist für Mitarbeitende") or None
when only context words matched, `value` the fact in the source chunk,
`other_value` the one in the other chunk; each string at most
`_MAX_CONFLICT_CHARS`. Both excerpts are centred on the first conflict.
`facts`/`other_facts` (unique surface forms per side) are kept.

At most settings.contradiction_max_reports_per_document reports (default 10)
are produced per run, highest similarity first, at most one per chunk pair
and at most _MAX_REPORTS_PER_OTHER_DOCUMENT per other document.

Read-only: never writes or commits. DB-free helpers (`extract_facts`,
`conflicting_facts`) are exposed so the heuristic itself is testable without
any ORM.
"""

from __future__ import annotations

import bisect
import logging
import math
import re
import unicodedata
from dataclasses import dataclass, field

from sqlalchemy import Float, bindparam, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import Chunk, Document, DocumentStatus

logger = logging.getLogger(__name__)

# Nearest neighbours asked from pgvector per chunk of the new document.
_TOP_K_PER_CHUNK = 3
# SQLite fallback only: upper bound on candidate chunks loaded for the
# in-Python cosine pass (newest first). Keeps a local/dev run bounded.
_SQLITE_MAX_CANDIDATE_CHUNKS = 2000
# Hard safety cap on lineage walks (previous_job_id chain) in either direction.
_MAX_LINEAGE_STEPS = 100
# Characters on each side of a fact token searched for context words.
_CONTEXT_CHARS = 60
# Characters on each side of the first conflicting fact kept in an excerpt.
_EXCERPT_CHARS = 160
# Facts per side listed in one report.
_MAX_FACTS_PER_REPORT = 10
# Reports per other document (Ingest keeps up to 5 excerpt pairs per job pair).
_MAX_REPORTS_PER_OTHER_DOCUMENT = 5
# Anchor words kept per fact, and how many words (stop words included) are
# scanned on one side of the fact to find them.
_ANCHOR_WORDS = 2
_ANCHOR_MAX_TOKENS = 5
# Shared context words needed when two non-number facts share no anchor.
_MIN_SHARED_CONTEXT_WORDS = 2
# Max length of a conflict label/value string (Ingest contract).
_MAX_CONFLICT_CHARS = 100

# --- noise masking -------------------------------------------------------------

_FILE_EXTENSIONS = (
    'pdf', 'docx', 'doc', 'xlsx', 'xls', 'pptx', 'ppt', 'odt', 'ods', 'md', 'txt', 'csv', 'json', 'yaml',
    'yml', 'xml', 'html', 'htm', 'png', 'jpg', 'jpeg', 'gif', 'svg', 'zip', 'tar', 'gz', 'log', 'py', 'js', 'ts',
)
# Applied in order; every match is blanked out (see `_mask_noise`).
_NOISE_PATTERNS = (
    # fenced code (fence at line start, up to the closing fence line); a
    # fence the chunker cut off runs to the end of the chunk
    re.compile(r'(?m)^[ \t]{0,3}(```|~~~)[\s\S]*?(?:^[ \t]{0,3}\1[^\n]*|\Z)'),
    re.compile(r'`[^`\n]+`'),
    # markdown link/image target: "[text](target "title")"
    re.compile(r'\]\([^)\n]*\)'),
    # URLs; balanced parentheses stay part of the URL ("page_(2024)")
    re.compile(r'(?:\bhttps?://|\bwww\.)(?:[^\s<>()\[\]"\'`]|\([^\s<>()\[\]"\'`]*\))+', re.IGNORECASE),
    re.compile(r'(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+'),
    re.compile(r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b', re.IGNORECASE),
    # paths: "/a/b", "~/a/b", "./a/b", "a/b/c", "C:\dir\file"
    re.compile(r'(?<![\w/.])(?:~|\.{1,2})?/(?:[\w.~%+-]+/)+[\w.~%+-]*'),
    re.compile(r'(?<![\w/.~%+-])[\w.~%+-]*[^\W\d_][\w.~%+-]*(?:/[\w.~%+-]+){2,}'),
    re.compile(r'(?<!\w)[A-Za-z]:\\[^\s,;()]*'),
    re.compile(r'(?<![\w.-])[\w-]+\.(?:' + '|'.join(_FILE_EXTENSIONS) + r')\b', re.IGNORECASE),
    # phone and fax numbers: after a label, international, or leading-zero groups
    re.compile(r'\b(?:tel|telefon|fax|telefax|mobil|handy|phone|hotline)\b\.?:?\s*\+?\d[\d \t/().-]{4,}\d', re.IGNORECASE),
    re.compile(r'(?<![\w+])\+\d{1,3}[ \t/().-]?\d[\d \t/().-]{5,}\d'),
    re.compile(r'(?<![\w.,])0\d{2,5}[ \t/-]\d{3,}(?:[ \t-]\d+)*'),
    # hex ids with at least one digit and one letter: "7c4bed78", "deadbeef01"
    re.compile(r'(?<![\w-])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{8,}(?![\w-])', re.IGNORECASE),
    # long alphanumeric ids: a letter followed later by a digit ("a1b2c3d4e5")
    re.compile(r'(?<!\w)(?=\w{8,}(?!\w))[^\W\d_]*\d*[^\W\d_]+\d\w*'),
)
# hyphenated ids such as "ff6a-43c5" (filtered in `_mask_hyphenated_id`)
_HYPHENATED_RE = re.compile(r'(?<![\w-])[^\W_]+(?:-[^\W_]+)+(?![\w-])')
_MIXED_SEGMENT_RE = re.compile(r'[^\W\d_]\d|\d[^\W\d_]')


def _blank(match: re.Match) -> str:
    return re.sub(r'[^\n]', ' ', match.group(0))


def _mask_hyphenated_id(match: re.Match) -> str:
    token = match.group(0)
    if len(token) >= 8 and any(_MIXED_SEGMENT_RE.search(part) for part in token.split('-')):
        return _blank(match)
    return token


def _mask_noise(text: str) -> str:
    """`text` with code, link targets, URLs, e-mails, ids and paths replaced
    by spaces (same length, newlines kept), so offsets into the result are
    offsets into `text`."""
    for pattern in _NOISE_PATTERNS:
        text = pattern.sub(_blank, text)
    return _HYPHENATED_RE.sub(_mask_hyphenated_id, text)

# --- fact token extraction ---------------------------------------------------

# Unit words -> (kind, canonical unit). English spellings map onto the same
# canonical unit so a German and an English document can still be compared.
_UNITS: dict[str, tuple[str, str]] = {}


def _register(kind: str, canonical: str, *spellings: str) -> None:
    for spelling in spellings:
        _UNITS[spelling] = (kind, canonical)


_register('duration', 'arbeitstag', 'arbeitstage', 'arbeitstagen', 'arbeitstag')
_register('duration', 'werktag', 'werktage', 'werktagen', 'werktag')
_register('duration', 'kalendertag', 'kalendertage', 'kalendertagen', 'kalendertag')
_register('duration', 'tag', 'tage', 'tagen', 'tag', 'days', 'day')
_register('duration', 'woche', 'wochen', 'woche', 'weeks', 'week')
_register('duration', 'monat', 'monaten', 'monate', 'monat', 'months', 'month')
_register('duration', 'jahr', 'jahren', 'jahre', 'jahr', 'years', 'year')
_register('duration', 'stunde', 'stunden', 'stunde', 'std', 'hours', 'hour', 'h')
_register('duration', 'minute', 'minuten', 'minute', 'min', 'minutes')
_register('money', 'eur', '€', 'eur', 'euro')
_register('money', 'usd', '$', 'usd', 'dollar')
_register('money', 'chf', 'chf')
_register('money', 'cent', 'cent', 'ct')
_register('percent', '%', '%', 'prozent', 'percent')
_register('measure', 'km', 'km', 'kilometer')
_register('measure', 'kg', 'kg', 'kilogramm')
_register('measure', 'kb', 'kb')
_register('measure', 'mb', 'mb')
_register('measure', 'gb', 'gb')
_register('measure', 'tb', 'tb')
_register('measure', 'kwh', 'kwh')

_NUMBER = r'\d+(?:[.,]\d+)*'
# Longest spelling first so 'arbeitstagen' wins over 'tag', 'kwh' over 'h'.
_UNIT_ALT = '|'.join(re.escape(u) for u in sorted(_UNITS, key=len, reverse=True))
_FACT_RE = re.compile(
    r'(?P<iso>(?<![\d.])\d{4}-\d{2}-\d{2}(?![\d-]))'
    # A single trailing period (end of sentence) is allowed after a date or
    # number; only a period followed by a digit continues the token.
    r'|(?P<dmy>(?<![\d.])\d{1,2}\.\d{1,2}\.(?:\d{4}|\d{2})(?!\d|\.\d))'
    # dotted section numbers ("3.2.1"), but not German thousands ("1.234.567")
    r'|(?P<dotted>(?<![\d.,])(?!\d{1,3}(?:\.\d{3})+(?!\d|\.\d))\d+(?:\.\d+){2,}(?!\d))'
    rf'|(?P<prefix>(?:€|\$|\bEUR\b|\bCHF\b|\bUSD\b))\s?(?P<pnum>{_NUMBER})'
    # A number without a unit must not run into a letter ("43" in "43c5").
    rf'|(?<![\w.,])(?P<num>{_NUMBER})(?:\s?(?P<unit>{_UNIT_ALT})(?![\w])|(?![\w]))',
    re.IGNORECASE,
)
_THOUSANDS_DOT_RE = re.compile(r'^\d{1,3}(?:\.\d{3})+(?:,\d+)?$')


@dataclass(frozen=True)
class Fact:
    """One fact token: `kind`/`unit`/`value` are the normalized comparison
    key, `text` the surface form shown to reviewers, `start`/`end` its span
    in the chunk text, `context` the stemmed words around it, `anchors`
    the anchor words (module docstring, step 5) as `(stem, start, end)`,
    nearest first, `counted` (bare numbers only) the stem of the content
    word directly following the number ("12 Räume" -> "raeum") or None."""

    kind: str
    unit: str
    value: str
    text: str
    start: int
    end: int
    context: frozenset[str] = field(default_factory=frozenset)
    anchors: tuple[tuple[str, int, int], ...] = ()
    counted: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.kind, self.unit)


def _normalize_number(raw: str) -> str | None:
    """Canonical string for a German/English number. German conventions win
    on ambiguity (comma = decimal separator, `1.000` = one thousand) --
    an ambiguous English `1,500` therefore reads as 1.5; worst case a
    spurious candidate a human dismisses."""
    if _THOUSANDS_DOT_RE.match(raw):
        raw = raw.replace('.', '')
    raw = raw.replace(',', '.')
    if raw.count('.') > 1:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return str(int(value)) if value.is_integer() else repr(value)


def _date_value(day: int, month: int, year: int) -> str | None:
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return f'{year:04d}-{month:02d}-{day:02d}'


def _fold(text: str) -> str:
    text = text.lower()
    for src, dst in (('ä', 'ae'), ('ö', 'oe'), ('ü', 'ue'), ('ß', 'ss')):
        text = text.replace(src, dst)
    return unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode('ascii')


_STOPWORDS = frozenset(_fold(word) for word in (
    # German
    'aber', 'alle', 'allen', 'als', 'also', 'am', 'an', 'auch', 'auf', 'aus', 'bei', 'beim', 'bis', 'bzw',
    'da', 'dann', 'das', 'dass', 'dem', 'den', 'der', 'des', 'die', 'dies', 'diese', 'diesem', 'diesen',
    'dieser', 'dieses', 'doch', 'durch', 'ein', 'eine', 'einem', 'einen', 'einer', 'eines', 'für', 'gegen',
    'hat', 'haben', 'ist', 'im', 'in', 'innerhalb', 'ja', 'je', 'jede', 'jeden', 'jeder', 'kann', 'kein',
    'keine', 'max', 'maximal', 'mehr', 'mindestens', 'mit', 'muss', 'nach', 'nicht', 'noch', 'nur', 'oder',
    'ohne', 'pro', 'seit', 'sich', 'sind', 'so', 'soll', 'sowie', 'über', 'um', 'und', 'unter', 'vom',
    'von', 'vor', 'wann', 'was', 'wenn', 'werden', 'wird', 'wie', 'zu', 'zum', 'zur', 'zwischen', 'ab',
    'etwa', 'ca', 'beträgt', 'betragen', 'gilt', 'gelten', 'liegt', 'sein', 'wurde', 'wurden', 'sowohl',
    'laut',
    # pronouns, generic verbs and adverbs: never the subject a value is about
    'wir', 'sie', 'ihr', 'uns', 'unser', 'unsere', 'man', 'es', 'gibt', 'verfügt', 'bietet', 'erhält',
    'erhalten', 'kostet', 'kosten', 'zahlt', 'monatlich', 'jährlich', 'wöchentlich', 'täglich', 'aktuell',
    'derzeit', 'insgesamt', 'rund', 'knapp', 'findet', 'statt', 'endet', 'beginnt', 'steht', 'stehen', 'regelt',
    'regeln', 'erfolgt', 'erfolgen', 'läuft', 'takes', 'place', 'ends', 'starts', 'begins',
    'we', 'you', 'our', 'their', 'currently', 'total', 'monthly', 'yearly', 'annually', 'costs',
    # English
    'the', 'and', 'for', 'are', 'was', 'were', 'with', 'from', 'this', 'that', 'these', 'those', 'has',
    'have', 'had', 'not', 'but', 'within', 'per', 'up', 'to', 'of', 'at', 'by', 'or', 'on', 'is', 'be',
    'than', 'least', 'most', 'about', 'after', 'before', 'until', 'all', 'any', 'each', 'its', 'will',
    # filler and reference words: never the subject a value is about
    'siehe', 'vgl', 's', 'z', 'b', 'bzw', 'usw', 'etc', 'beispiel', 'beispiele', 'beispielsweise', 'seite',
    'seiten', 'abschnitt', 'abschnitte', 'abschnitts', 'kapitel', 'punkt', 'punkte', 'nummer', 'nummern',
    'nr', 'faq', 'faqs', 'link', 'links', 'hier', 'dort', 'oben', 'unten', 'folgend', 'folgende',
    'folgenden', 'folgender', 'folgendes', 'anhang', 'anlage', 'hinweis', 'weitere', 'weiteren', 'details',
    'see', 'cf', 'e', 'g', 'eg', 'ie', 'example', 'examples', 'page', 'pages', 'section', 'sections',
    'chapter', 'chapters', 'item', 'items', 'number', 'numbers', 'no', 'here', 'there', 'above', 'below',
    'following', 'appendix', 'note', 'more',
)) | frozenset(_UNITS)

_WORD_RE = re.compile(r'[^\W\d_]{3,}', re.UNICODE)
_SUFFIXES = ('ungen', 'en', 'er', 'es', 'e', 'n', 's')


def _stem(word: str) -> str:
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def _context_words(text: str, start: int, end: int) -> frozenset[str]:
    # Widen the window to whole words so a word cut at the edge never turns
    # into a bogus fragment ("Versio") that matches by accident.
    left = max(0, start - _CONTEXT_CHARS)
    while left > 0 and not text[left - 1].isspace() and start - left < 2 * _CONTEXT_CHARS:
        left -= 1
    right = min(len(text), end + _CONTEXT_CHARS)
    while right < len(text) and not text[right].isspace() and right - end < 2 * _CONTEXT_CHARS:
        right += 1
    window = text[left:start] + ' ' + text[end:right]
    words = set()
    for match in _WORD_RE.finditer(window):
        folded = _fold(match.group(0))
        if folded in _STOPWORDS:
            continue
        words.add(_stem(folded))
    return frozenset(words)


# Words, numbers and the punctuation that ends an anchor scan.
_ANCHOR_TOKEN_RE = re.compile(r'(?P<word>[^\W\d_]+)|(?P<num>\d+)|(?P<stop>[.!?;,()\n])')
# A period after one of these ("ca.", "Nr.", "z.B.") does not end a sentence.
_ABBREVIATIONS = frozenset((
    'ca', 'nr', 'bzw', 'vgl', 'tel', 'abs', 'ggf', 'inkl', 'max', 'min', 'z', 'b', 's', 'u', 'usw', 'etc',
    'evtl', 'zzgl', 'gem', 'lt', 'i', 'e', 'd', 'h',
))


def _anchor_tokens(masked: str) -> list[tuple[str, int, int]]:
    """`(type, start, end)` tokens for the anchor scan: 'word', 'num' or
    'stop'. A period is a stop only before whitespace (or the end) and not
    right after a known abbreviation (`_ABBREVIATIONS`)."""
    tokens: list[tuple[str, int, int]] = []
    for match in _ANCHOR_TOKEN_RE.finditer(masked):
        kind = match.lastgroup
        if kind == 'stop' and match.group(0) == '.':
            end = match.end()
            if end < len(masked) and not masked[end].isspace():
                continue
            if tokens and tokens[-1][0] == 'word' and tokens[-1][2] == match.start() \
                    and masked[tokens[-1][1]:tokens[-1][2]].lower() in _ABBREVIATIONS:
                continue
        tokens.append((kind, match.start(), match.end()))
    return tokens


# A reference word ends the anchor scan: "siehe Kapitel 12", "section 15",
# "FAQ 10" name a place in a document, not a value of a subject.
_REFERENCE_WORDS = frozenset(_fold(word) for word in (
    'siehe', 'vgl', 'seite', 'seiten', 'abschnitt', 'abschnitte', 'abschnitts', 'kapitel', 'punkt', 'punkte',
    'nummer', 'nr', 'faq', 'faqs', 'anhang', 'anlage', 'ziffer', 'absatz', 'abs', 'paragraph', 'paragraf',
    'see', 'cf', 'page', 'pages', 'section', 'sections', 'chapter', 'chapters', 'item', 'items', 'appendix',
    'no', 'number', 'step', 'schritt', 'tabelle', 'table', 'figure', 'abbildung', 'abb',
))


def _anchor_scan(masked: str, tokens) -> tuple[tuple[tuple[str, int, int], ...], bool]:
    """Anchors found by scanning `tokens`, and whether the scan stopped at a
    reference word before finding any."""
    anchors: list[tuple[str, int, int]] = []
    words_seen = 0
    for kind, start, end in tokens:
        if kind != 'word':
            break
        words_seen += 1
        if words_seen > _ANCHOR_MAX_TOKENS:
            break
        folded = _fold(masked[start:end])
        if folded in _REFERENCE_WORDS:
            return tuple(anchors), not anchors
        if len(folded) < 3 or folded in _STOPWORDS:
            continue
        anchors.append((_stem(folded), start, end))
        if len(anchors) >= _ANCHOR_WORDS:
            break
    return tuple(anchors), False


def _anchors(masked: str, tokens, start: int, end: int) -> tuple[tuple[str, int, int], ...]:
    """Anchor words of the fact at `start:end` (module docstring, step 5):
    the content words directly before it, else those directly after it --
    none when a reference word comes first ("siehe Kapitel 12")."""
    first_after = bisect.bisect_left(tokens, end, key=lambda token: token[1])
    last_before = bisect.bisect_left(tokens, start, key=lambda token: token[1])
    before, referenced = _anchor_scan(masked, reversed(tokens[:last_before]))
    if before or referenced:
        return before
    after, _ = _anchor_scan(masked, tokens[first_after:])
    return after


def _counted_noun(masked: str, tokens, end: int) -> str | None:
    """Stem of the content word directly (only whitespace between) after a
    bare number ending at `end`: the thing being counted."""
    index = bisect.bisect_left(tokens, end, key=lambda token: token[1])
    if index >= len(tokens):
        return None
    kind, start, stop = tokens[index]
    if kind != 'word' or masked[end:start].strip():
        return None
    folded = _fold(masked[start:stop])
    if len(folded) < 3 or folded in _STOPWORDS:
        return None
    return _stem(folded)


def extract_facts(text: str) -> list[Fact]:
    """All fact tokens in `text`, in order of appearance (see the module
    docstring, steps 3 and 4, for what counts). Offsets refer to `text`;
    noise spans are masked before matching."""
    facts: list[Fact] = []
    masked = _mask_noise(text or '')
    tokens = _anchor_tokens(masked)
    for match in _FACT_RE.finditer(masked):
        kind = unit = value = None
        if match.group('iso'):
            year, month, day = (int(part) for part in match.group('iso').split('-'))
            kind, unit, value = 'date', '', _date_value(day, month, year)
        elif match.group('dmy'):
            day_s, month_s, year_s = match.group('dmy').split('.')
            year = int(year_s) + (2000 if len(year_s) == 2 else 0)
            kind, unit, value = 'date', '', _date_value(int(day_s), int(month_s), year)
        elif match.group('dotted'):
            continue  # section numbers / version strings, never a fact
        elif match.group('prefix'):
            kind, unit = _UNITS[match.group('prefix').lower()]
            value = _normalize_number(match.group('pnum'))
        else:
            raw_number = match.group('num')
            unit_word = match.group('unit')
            if unit_word:
                kind, unit = _UNITS[unit_word.lower()]
            else:
                if len(re.sub(r'\D', '', raw_number)) < 2:
                    continue  # single digits: list markers, counts, noise
                kind, unit = 'number', ''
            value = _normalize_number(raw_number)
        if value is None:
            continue
        counted = _counted_noun(masked, tokens, match.end()) if kind == 'number' else None
        if kind == 'number' and re.fullmatch(r'(?:19|20)\d\d', raw_number) \
                and not (counted and masked[match.end():].lstrip()[:1].isupper()):
            # a bare year ("1998 gegründet") is a point in time, not a value of a
            # subject -- unless a noun follows it ("2024 Paletten")
            continue
        facts.append(Fact(
            kind=kind, unit=unit, value=value, text=match.group(0).strip(),
            start=match.start(), end=match.end(),
            context=_context_words(masked, match.start(), match.end()),
            anchors=_anchors(masked, tokens, match.start(), match.end()),
            counted=counted,
        ))
    return facts


def _share_anchor(fact: Fact, other: Fact) -> bool:
    if not fact.anchors or not other.anchors:
        return False
    stems = {stem for stem, _, _ in fact.anchors}
    other_stems = {stem for stem, _, _ in other.anchors}
    return fact.anchors[0][0] in other_stems or other.anchors[0][0] in stems


def _counted_nouns_match(fact: Fact, other: Fact) -> bool:
    """A counted noun ("12 Räume") must be the other fact's counted noun or
    one of its anchors -- "12 Räume" vs. "40 Parkplätze" count different
    things even when both are "im Gebäude"."""
    for one, two in ((fact, other), (other, fact)):
        if one.counted and one.counted != two.counted \
                and one.counted not in {stem for stem, _, _ in two.anchors}:
            return False
    return True


def _related(fact: Fact, other: Fact) -> bool:
    if fact.kind == 'number':
        return _share_anchor(fact, other) and _counted_nouns_match(fact, other)
    if _share_anchor(fact, other):
        return True
    # the subject of one fact mentioned near the other ("Jobticket")
    if (fact.anchors and fact.anchors[0][0] in other.context) \
            or (other.anchors and other.anchors[0][0] in fact.context):
        return True
    return len(fact.context & other.context) >= _MIN_SHARED_CONTEXT_WORDS


def conflicting_facts(facts: list[Fact], other_facts: list[Fact]) -> list[tuple[Fact, Fact]]:
    """Fact pairs that *may* contradict each other (module docstring, step
    6). Empty when the two fact sets agree or are about different things."""
    values = {(f.kind, f.unit, f.value) for f in facts}
    other_values = {(f.kind, f.unit, f.value) for f in other_facts}
    if values == other_values:
        return []
    pairs = []
    for fact in facts:
        if (fact.kind, fact.unit, fact.value) in other_values:
            continue
        for other in other_facts:
            if other.key != fact.key or other.value == fact.value:
                continue
            if (other.kind, other.unit, other.value) in values:
                continue
            if _related(fact, other):
                pairs.append((fact, other))
    return pairs


def conflict_label(text: str, fact: Fact, other: Fact) -> str | None:
    """Surface form (in `text`, the chunk `fact` comes from) of the anchor
    words `fact` shares with `other`, e.g. "Kündigungsfrist für
    Mitarbeitende"; None when the pair only matched on context words."""
    if not _share_anchor(fact, other):
        return None
    other_stems = {stem for stem, _, _ in other.anchors}
    spans = [(start, end) for stem, start, end in fact.anchors if stem in other_stems]
    if not spans:
        return None
    label = ' '.join(text[min(s for s, _ in spans):max(e for _, e in spans)].split())
    return label[:_MAX_CONFLICT_CHARS] or None


def _conflicts(text: str, pairs: list[tuple[Fact, Fact]]) -> list[dict]:
    conflicts: list[dict] = []
    seen: set[tuple] = set()
    for fact, other in pairs:
        entry = {
            'label': conflict_label(text, fact, other),
            'value': fact.text[:_MAX_CONFLICT_CHARS],
            'other_value': other.text[:_MAX_CONFLICT_CHARS],
        }
        key = (entry['label'], entry['value'], entry['other_value'])
        if key in seen:
            continue
        seen.add(key)
        conflicts.append(entry)
        if len(conflicts) >= _MAX_FACTS_PER_REPORT:
            break
    return conflicts


# --- candidate search ----------------------------------------------------------


def _is_postgres(db: Session) -> bool:
    return db.get_bind().dialect.name == 'postgresql'


def _cosine_similarity(a, b) -> float:
    a = [float(x) for x in a]
    b = [float(x) for x in b]
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _lineage_job_ids(db: Session, document: Document) -> set[str]:
    """`source_job_id`s of every version linked to `document` through the
    `previous_job_id` chain, in both directions (bounded walk)."""
    lineage = {document.source_job_id}
    previous = document.previous_job_id
    for _ in range(_MAX_LINEAGE_STEPS):
        if not previous or previous in lineage:
            break
        lineage.add(previous)
        previous = db.execute(
            select(Document.previous_job_id).where(Document.source_job_id == previous)
        ).scalar_one_or_none()
    frontier = set(lineage)
    for _ in range(_MAX_LINEAGE_STEPS):
        newer = set(db.execute(
            select(Document.source_job_id).where(Document.previous_job_id.in_(frontier))
        ).scalars()) - lineage
        if not newer:
            break
        lineage |= newer
        frontier = newer
    return lineage


def _candidate_filter(stmt, document: Document, lineage: set[str]):
    return (
        stmt.join(Document, Chunk.document_id == Document.id)
        .where(Document.collection_slug == document.collection_slug)
        .where(Document.status == DocumentStatus.INDEXED)
        .where(Document.id != document.id)
        .where(Document.source_job_id.not_in(lineage))
        .where(Chunk.embedding.is_not(None))
        .where(Chunk.embedding_model == document.embedding_model)
    )


def _neighbours_postgres(db, document, lineage, chunk: Chunk) -> list[tuple[Chunk, str, float]]:
    # Same binding discipline as Weave-Retrieval's vector_search: the query
    # vector is typed as the column's own VectorType, and return_type=Float
    # keeps pgvector's result processor away from the distance value.
    query_vec = bindparam('query_vec', chunk.embedding, type_=Chunk.embedding.type)
    distance = Chunk.embedding.op('<=>', return_type=Float)(query_vec)
    stmt = _candidate_filter(select(Chunk, Document.source_job_id, distance.label('distance')), document, lineage)
    stmt = stmt.order_by(distance.asc(), Chunk.id.asc()).limit(_TOP_K_PER_CHUNK)
    return [(other, job_id, 1.0 - float(dist)) for other, job_id, dist in db.execute(stmt).all()]


def _excerpt(text: str, fact: Fact) -> str:
    start = max(0, fact.start - _EXCERPT_CHARS)
    end = min(len(text), fact.end + _EXCERPT_CHARS)
    snippet = ' '.join(text[start:end].split())
    if start > 0:
        snippet = '…' + snippet
    if end < len(text):
        snippet = snippet + '…'
    return snippet


def _unique_texts(facts) -> list[str]:
    seen: list[str] = []
    for fact in facts:
        if fact.text not in seen:
            seen.append(fact.text)
    return seen[:_MAX_FACTS_PER_REPORT]


def find_candidates(db: Session, document: Document) -> list[dict]:
    """Possible contradictions between `document` (just indexed) and other
    documents of its knowledge space, as report dicts in the shape of
    Weave-Ingest's `POST /api/v1/quality/contradictions` `reports[]` items.
    Highest similarity first, capped at
    settings.contradiction_max_reports_per_document. Read-only."""
    if not document.collection_slug or document.status != DocumentStatus.INDEXED:
        return []
    if not document.embedding_model:
        return []
    limit = max(0, settings.contradiction_max_reports_per_document)
    if limit == 0:
        return []
    threshold = settings.contradiction_min_similarity

    own_chunks = db.execute(
        select(Chunk).where(Chunk.document_id == document.id).where(Chunk.embedding.is_not(None))
        .order_by(Chunk.chunk_index)
    ).scalars().all()
    # Cheap pre-filter: a chunk without any fact token can never qualify,
    # so it never costs a vector query.
    own = [(chunk, facts) for chunk in own_chunks if (facts := extract_facts(chunk.text))]
    if not own:
        return []

    lineage = _lineage_job_ids(db, document)
    postgres = _is_postgres(db)
    sqlite_candidates: list[tuple[Chunk, str]] = []
    if not postgres:
        stmt = _candidate_filter(select(Chunk, Document.source_job_id), document, lineage)
        stmt = stmt.order_by(Chunk.id.desc()).limit(_SQLITE_MAX_CANDIDATE_CHUNKS)
        sqlite_candidates = [(other, job_id) for other, job_id in db.execute(stmt).all()]
        if not sqlite_candidates:
            return []

    found: list[tuple[float, dict]] = []
    seen_pairs: set[tuple[int, int]] = set()
    other_facts_cache: dict[int, list[Fact]] = {}
    for chunk, facts in own:
        if postgres:
            neighbours = _neighbours_postgres(db, document, lineage, chunk)
        else:
            scored = [
                (other, job_id, _cosine_similarity(chunk.embedding, other.embedding))
                for other, job_id in sqlite_candidates
            ]
            scored.sort(key=lambda item: (-item[2], item[0].id))
            neighbours = scored[:_TOP_K_PER_CHUNK]
        for other, other_job_id, similarity in neighbours:
            if similarity < threshold or (chunk.id, other.id) in seen_pairs:
                continue
            if other.id not in other_facts_cache:
                other_facts_cache[other.id] = extract_facts(other.text)
            pairs = conflicting_facts(facts, other_facts_cache[other.id])
            if not pairs:
                continue
            seen_pairs.add((chunk.id, other.id))
            found.append((similarity, {
                'collection_slug': document.collection_slug,
                'source_job_id': document.source_job_id,
                'other_source_job_id': other_job_id,
                'similarity': round(float(similarity), 4),
                'heading_path': list(chunk.heading_path or []),
                'other_heading_path': list(other.heading_path or []),
                'excerpt': _excerpt(chunk.text, pairs[0][0]),
                'other_excerpt': _excerpt(other.text, pairs[0][1]),
                'facts': _unique_texts(fact for fact, _ in pairs),
                'other_facts': _unique_texts(other_fact for _, other_fact in pairs),
                'conflicts': _conflicts(chunk.text, pairs),
            }))
    # Ingest folds all reports of one document pair into a single review task
    # that keeps _MAX_REPORTS_PER_OTHER_DOCUMENT excerpt pairs, so a near-copy
    # must not use up the whole cap and hide conflicts with other documents.
    found.sort(key=lambda item: -item[0])
    per_other: dict[str, int] = {}
    reports: list[dict] = []
    for _, report in found:
        if len(reports) >= limit:
            break
        other_job_id = report['other_source_job_id']
        if per_other.get(other_job_id, 0) >= _MAX_REPORTS_PER_OTHER_DOCUMENT:
            continue
        per_other[other_job_id] = per_other.get(other_job_id, 0) + 1
        reports.append(report)
    return reports
