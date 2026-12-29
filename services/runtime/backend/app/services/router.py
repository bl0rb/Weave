"""Intent classification for an incoming chat message (see
app/schemas/chat.py's ChatTrace.intent/confidence/needs_retrieval/needs_tool
-- a later stage's chat pipeline builds that trace straight from this
module's RouterDecision).

Two interchangeable classification strategies, selected via route()'s
`mode` argument (a plain str, same looseness as settings.router_mode
itself -- see app/core/config.py) rather than read from `settings` inside
this module: callers/tests control it explicitly, the same reasoning
app/services/botconfig.py's functions apply to `settings.bots_dir` (an
explicit parameter would be even more direct, but `mode` mirrors
ROUTER_MODE's own name closely enough that threading it through as a plain
argument keeps call sites obvious without this module importing `settings`
at all).

- 'rules' (the default, and the fallback target for 'llm' -- see below): a
  deterministic, dependency-free keyword/regex classifier over the
  lowercased message. No network call, no model -- exactly the kind of
  fixture-free classifier Weave-Retrieval's FakeReranker and
  Weave-Knowledge's FakeEmbeddingProvider are for their own pipelines, and
  the only mode a bot running against the 'fake' LLM provider (the
  settings.llm_provider default) ever needs.
- 'llm' (ROUTER_MODE='llm'): delegates classification to an injected
  LLMCallable -- a slim Protocol defined below, deliberately NOT an import
  of app/services/llm.py. That module is being built in a parallel stage;
  this one must not couple to its concrete provider shape before it
  exists, and the Protocol is all route() actually needs from it (a
  `(messages, model) -> str` callable, nothing about how that string was
  produced). Any failure on this path -- the callable raising, or its
  response not parsing as the expected classifier JSON -- falls back to
  the 'rules' result rather than propagating: a classification error must
  never itself break the chat pipeline the way a retrieval or
  LLM-generation failure further downstream legitimately can.
  RouterDecision.router_fallback records when this happened, so a caller
  building ChatTrace can surface it for debugging without route() itself
  raising.

Every intent maps to (needs_retrieval, needs_tool) deterministically and
identically in BOTH modes (see _flags_for_intent) -- the 'llm' mode only
ever supplies (intent, confidence) itself, never those two flags, so a bot
with retrieval disabled can never end up with needs_retrieval=True no
matter which mode classified the message.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from app.schemas.bot import BotConfig

logger = logging.getLogger(__name__)

Intent = Literal['conversational', 'knowledge', 'document', 'action', 'complex', 'overview']

_INTENTS: frozenset[str] = frozenset({'conversational', 'knowledge', 'document', 'action', 'complex'})
# ADR-0009: only produced while the knowledge memory is on (route()'s
# `memory`); otherwise routing is exactly what it was without it.
_MEMORY_INTENTS: frozenset[str] = _INTENTS | {'overview'}

# RULES-mode confidence: 0.9 for an actual keyword/regex match, 0.6 for the
# 'sonst' default (knowledge-if-retrieval-else-conversational) branch that
# fires when nothing else matched -- see _decide_rules.
_CONFIDENT = 0.9
_DEFAULT = 0.6


@dataclass(frozen=True)
class RouterDecision:
    intent: Intent
    confidence: float
    needs_retrieval: bool
    needs_tool: bool
    # True only when 'llm' mode itself fell back to a RULES decision (a
    # provider exception, unparseable response, or llm_call=None with
    # mode='llm') -- always False for a decision RULES produced directly,
    # including when mode='rules' was requested outright (there is nothing
    # to fall back FROM in that case). See this module's docstring.
    router_fallback: bool = False
    # The `bot.guard.blocked_topics` name this message falls under, else
    # None -- see `_blocked_by_keywords` and `_decide_llm`.
    blocked_topic: str | None = None


class LLMCallable(Protocol):
    """The slim seam route()'s 'llm' mode depends on instead of importing
    app/services/llm.py (built in a parallel stage -- see this module's
    docstring for why that import must not happen here). `messages` is an
    OpenAI-style chat transcript (`[{'role': ..., 'content': ...}, ...]`);
    the callable returns the model's raw text response as a plain string --
    this module parses that response as classifier JSON itself, the
    callable does not.
    """

    def __call__(self, messages: list[dict[str, str]], model: str) -> str: ...


def _flags_for_intent(intent: Intent, bot: BotConfig) -> tuple[bool, bool]:
    """(needs_retrieval, needs_tool) for `intent` -- shared by both RULES
    and 'llm' mode so the two flags never depend on which mode classified
    the message, only on the resulting intent plus this bot's own
    retrieval.enabled.
    """
    needs_retrieval = intent in ('knowledge', 'overview') or (intent == 'complex' and bot.retrieval.enabled)
    needs_tool = intent in ('action', 'complex')
    return needs_retrieval, needs_tool


# --- RULES mode --------------------------------------------------------------


def _boundary_patterns(*phrases: str) -> tuple[re.Pattern[str], ...]:
    """One word-boundary-anchored, case-already-lowered regex per phrase.
    Boundaries matter even for multi-word phrases (a leading/trailing `\\b`
    still guards against e.g. matching inside a longer compound word), and
    matter a lot more for the short single-word ones ('hi' as a bare
    substring would match inside half the German language, e.g. 'wichtig',
    'nicht' -- \\b rules that out).
    """
    return tuple(re.compile(rf'\b{re.escape(phrase)}\b') for phrase in phrases)


@dataclass(frozen=True)
class _InOrder:
    """`first`, then `second` later on the same line -- exactly what the
    regex `first.*second` matched, but in linear time: `.*` between two
    anchors rescans to the line end for every occurrence of `first`, which
    is quadratic on a long message repeating it. The earliest
    `first` leaves the most room for `second`, so one search each suffices.
    Duck-types `re.Pattern.search` for the pattern tuples below.
    """

    first: re.Pattern[str]
    second: re.Pattern[str]

    def search(self, text: str) -> bool:
        for line in text.split('\n'):  # `.` never crossed a newline
            match = self.first.search(line)
            if match and self.second.search(line, match.end()):
                return True
        return False


# Small-talk questions: their own question mark is no sign of a factual
# question (see `_is_greeting`).
_SMALL_TALK_QUESTION_PATTERNS = _boundary_patterns('wie geht', 'how are you')

# Greeting/small-talk/thanks, mixed German and English per the task's own
# example list ('hallo', 'danke', 'wie geht', ...). `dank\w*` is a stem
# match (not a fixed phrase) so it covers 'danke', 'dankeschön', and the
# 'dank' in 'vielen dank'/'besten dank' with one pattern.
_GREETING_PATTERNS = _boundary_patterns(
    'hallo', 'servus', 'moin', 'guten morgen', 'guten tag', 'guten abend',
    'hi', 'hey', 'hello', 'thanks', 'thank you',
) + _SMALL_TALK_QUESTION_PATTERNS + (re.compile(r'\bdank\w*\b'),)

# Words that may accompany a greeting or thanks without carrying a request
# of their own ('Hallo mein Freund, wie geht es dir heute?', 'Vielen Dank
# für die Hilfe!'). Any other word left over is content.
_GREETING_FILLER = frozenset({
    'mein', 'meine', 'lieber', 'liebe', 'liebes', 'lieben', 'freund', 'freundin', 'es', 'du', 'dir', 'dich',
    'ihnen', 'euch', 'ihr', 'sie', 'wir', 'uns', 'ich', 'mir', 'heute', 'so', 'denn', 'schön', 'schoen', 'sehr',
    'viel', 'vielen', 'vielmals', 'beste', 'besten', 'herzlich', 'herzlichen', 'tausend', 'recht', 'und', 'auch',
    'noch', 'nochmal', 'mal', 'im', 'voraus', 'für', 'fuer', 'die', 'deine', 'ihre', 'eure', 'hilfe', 'antwort',
    'ok', 'okay', 'super', 'toll', 'prima', 'perfekt', 'gut', 'alle', 'allerseits', 'zusammen', 'leute', 'team',
    'bot', 'na', 'ja', 's', 'my', 'dear', 'friend', 'there', 'everyone', 'all', 'and', 'you', 'your', 'for',
    'the', 'help', 'very', 'much', 'a', 'lot', 'good', 'great', 'again', 'too', 'is', 'it', 'going', 'doing',
    'today', 'morning', 'afternoon', 'evening', 'guys', 'folks',
})


def _is_greeting(message: str) -> bool:
    """True when the lowercased `message` is essentially a greeting or
    thanks: once every greeting phrase is removed, only filler words remain
    -- or a single other word (a name: 'Hallo Anna!') with no question mark
    of its own. A greeting or thanks around a factual question ('Hallo, wie
    hoch ist X?', '... Danke im Voraus') must still reach retrieval and the
    source guard, so the message is then routed on its content.
    """
    if not any(pattern.search(message) for pattern in _GREETING_PATTERNS):
        return False
    rest = message
    for pattern in _GREETING_PATTERNS:
        rest = pattern.sub(' ', rest)
    words = [word for word in re.findall(r'\w+', rest) if word not in _GREETING_FILLER]
    if not words:
        return True
    asks = '?' in rest and not any(pattern.search(message) for pattern in _SMALL_TALK_QUESTION_PATTERNS)
    return len(words) == 1 and not asks


# Document direct-processing: the user is handing this message's own
# attachment/pasted content to the bot for summarize/translate, not asking
# a knowledge-base question. 'fass\w*...zusammen' is a stem match plus an
# ordered second word (not a fixed-phrase boundary match) so it covers
# 'fasse/fasst/fass ... zusammen' with one entry, mirroring 'dank\w*' above.
_DOCUMENT_PATTERNS = _boundary_patterns(
    'dieses pdf', 'diesem pdf', 'dieses dokument', 'diesem dokument',
    'anbei', 'angehängt', 'angehaengt', 'übersetze', 'uebersetze',
) + (_InOrder(re.compile(r'\bfass\w*\b'), re.compile(r'\bzusammen\b')),)

# Action imperatives: the user wants something DONE (a tool call), not
# answered. 'schick\w*' covers 'schick/schicke/schicken'; the other two
# regexes cover the multi-word patterns from the task spec directly.
_ACTION_PATTERNS = _boundary_patterns('buche', 'sende', 'storniere') + (
    re.compile(r'\bschick\w*\b'),
    re.compile(r'\berstelle\s+ein\s+ticket\b'),
    _InOrder(re.compile(r'\blege\b'), re.compile(r'\ban\b')),
)

_TOKEN_RE = re.compile(r'\w+|[.,;:!?()\n–—]|(?<=\s)-+(?=\s)')
_SENTENCE_END = frozenset('.!?\n')
_IMPERATIVES = frozenset({
    'buche', 'sende', 'storniere', 'schick', 'schicke', 'lege', 'erstelle', 'fass', 'fasse', 'übersetze', 'uebersetze',
})
_OTHER_VERB_FORM_RE = re.compile(r'(?:schick|fass)\w*')
_THIRD_PERSON_RE = re.compile(r'(?:schick|fass)t(?:e\w*)?')
_QUESTION_WORD_RE = re.compile(
    r'wie|wo|wann|warum|wieso|weshalb|wer|wen|wem|wessen|wohin|woher|womit|wof(?:ü|ue)r|wodurch|was|welche\w*|ob'
)
_IMPERSONAL_RE = re.compile(
    r'ich|wir|man|kann|k(?:ö|oe)nnen|k(?:ö|oe)nnten?|darf|d(?:ü|ue)rfen|muss|m(?:ü|ue)ssen|soll|sollen|sollten?'
)
_REQUEST_BEFORE_SIE = frozenset({
    'können', 'koennen', 'könnten', 'koennten', 'würden', 'wuerden', 'dass',
})
_REQUEST_TO_BOT = frozenset({'du', 'kannst', 'könntest', 'koenntest', 'würdest', 'wuerdest'})
_OWN_SUBJECTS = frozenset({'ich', 'wir', 'man'})
_WISHES = frozenset({
    'möchte', 'moechte', 'möchten', 'moechten', 'will', 'wollen', 'würde', 'wuerde', 'würden', 'wuerden',
})
_PLURAL_VERBS = frozenset({'schicken', 'fassen'})
_AFTER_INFINITIVE = frozenset({'sie', 'und', 'oder', 'bitte'})
_NOMINALISING = frozenset({'zu', 'zum', 'beim'})
_YES_NO_START = frozenset({'gibt', 'ist', 'sind', 'haben', 'hat', 'werden', 'wird', 'lassen', 'lässt', 'laesst'})
_SUBORDINATE = frozenset({'wenn', 'falls', 'weil', 'sobald', 'nachdem', 'während', 'waehrend', 'obwohl'})


def _without_questions_and_statements(message: str) -> str:
    tokens = list(_TOKEN_RE.finditer(message))
    words = [token.group() for token in tokens]
    last_question = message.rfind('?')
    kept: list[str] = []
    end = 0
    first_person = asked = requested = subordinate = False
    for index, (token, word) in enumerate(zip(tokens, words, strict=True)):
        before = words[index - 1] if index else ''
        after = words[index + 1] if index + 1 < len(words) else ''
        starts_clause = not before[:1].isalnum()
        if word in _IMPERATIVES:
            drop = after == 'ich' or (
                'bitte' not in (before, after) and (first_person or bool(_QUESTION_WORD_RE.fullmatch(before)))
            )
        elif _OTHER_VERB_FORM_RE.fullmatch(word):
            if starts_clause or before == 'bitte':
                drop = after in _OWN_SUBJECTS
            else:
                states = word in _PLURAL_VERBS and after[:1].isalnum() and after not in _AFTER_INFINITIVE
                drop = (
                    asked or before in _NOMINALISING or after in _OWN_SUBJECTS
                    or bool(_THIRD_PERSON_RE.fullmatch(word)) or (not requested and (subordinate or states))
                )
        else:
            drop = False
            if not word[0].isalnum():
                first_person = subordinate = False
                if word in _SENTENCE_END:
                    asked = requested = False
                elif word == ',' and after == 'die':
                    subordinate = True
            elif word in _REQUEST_TO_BOT or (word == 'sie' and before in _REQUEST_BEFORE_SIE):
                asked, requested = False, True
            elif word == 'bitte':
                asked = asked and not starts_clause
                requested = True
            elif word in ('ich', 'wir') and token.start() > last_question and (before in _WISHES or after in _WISHES):
                first_person = first_person or word == 'ich'
                requested = True
            elif (
                _QUESTION_WORD_RE.fullmatch(word) or _IMPERSONAL_RE.fullmatch(word)
                or (starts_clause and word in _YES_NO_START)
            ):
                asked = True
                first_person = first_person or word == 'ich'
            elif word in _SUBORDINATE:
                subordinate = True
        if drop:
            kept.append(message[end:token.start()])
            end = token.end()
    kept.append(message[end:])
    return ''.join(kept)


# "What do you know about?": the person asks which knowledge, topics,
# sources or documents the bot itself has available. Answered from the
# knowledge overview in the system prompt (app/services/chat.py's
# `_knowledge_overview_block`), so it must NOT go through retrieval -- a
# search for "which topics are available" finds nothing and the guard would
# answer instead. Each pattern needs an availability cue ('verfügbar',
# 'hast du', 'available', ...) or a bare "was weißt du?", AND no topic
# attached: a preposition (über/zu/im/about/on/...) between the noun and the
# cue or right after the cue means the person asks about something specific
# -- "Welche Informationen stehen im Arbeitsvertrag?", "Welche Dokumente
# gibt es zum Thema Urlaub?", "What information do you have about the
# contract?" -- which must still route to 'knowledge' so retrieval and the
# guard run. Only a topic-free "Welche Themen hast du?" is an overview ask.
_DE_TOPIC_PREPOSITION = r'(?:über|ueber|zu|zum|zur|im|in|von|vom|aus|für|fuer|bei|an|am)'
_EN_TOPIC_PREPOSITION = r'(?:about|on|regarding|concerning|for|in|of|from)'
# No topic after the cue, also behind filler words: "Welche Bereiche gibt
# es denn in der Police?" asks about the policy, not about the spaces.
_DE_NO_TOPIC_WORDS = (
    r'(?:denn|eigentlich|so|alles|alle|mir|uns|euch|da|hier|noch|sonst|schon|insgesamt|überhaupt|ueberhaupt|aktuell|'
    r'derzeit|momentan|gerade|jetzt|zurzeit|heute|bitte|danke|mal|etwas|und|zugriff|zugreifen|informationen|wissen|'
    r'daten|inhalte|dokumente|themen|quellen|fragen|antworten|eine|einen|überblick|ueberblick|übersicht|uebersicht|'
    r'liste|nennen|sagen|zeigen|anzeigen|auflisten|durchsuchen|suchen|finden|lesen|sehen|einsehen|abrufen|öffnen|'
    r'oeffnen|nutzen|verwenden|helfen|weiterhelfen|beantworten|erklären|erklaeren|anbieten|bereitstellen|liefern|'
    r'auskunft|zugang|geben|stellen|habe|haben|ich|wir|man|du|dich|dir|die|das|denen|auf|zu|über|ueber|in|'
    r'aus|mit|nach|an|von|kann|können|koennen|darf|dürfen|duerfen|kannst|hast|kennst|weißt|weisst|nutzt|verwendest|'
    r'durchsuchst|zugreifst|findest|verfügbar|verfuegbar|vorhanden|gespeichert|hinterlegt|gelesen|zusammenfassen|empfehlen|'
    r'sprechen|nenne|zeig|zeige|sie|als|bei|deiner|deinem|datenbank|wissensbasis|wie\s+viele|'
    r'zur\s+(?:verfügung|verfuegung|auswahl))\b'
)
_EN_NO_TOPIC_WORDS = (
    r'(?:access|search|use|using|to|me|us|right|now|currently|here|there|available|already|today|please|thanks|thank|'
    r'you|i|we|information|knowledge|documents|data|topics|sources|questions|about|on|in|from|with|that|which|and|all|'
    r'any|else|at\s+the\s+moment|so\s+far|can|could|may|do|have|know|ask|read|see|open|view|find|look|up|show|give|'
    r'tell|share|provide|offer|list|help|answer|cite|stored|loaded|indexed|'
    r'summari[sz]e|recommend|talk|them|your|base|database|how\s+many)\b'
)
_DE_NO_TOPIC_AFTER = r'(?=(?:\W+' + _DE_NO_TOPIC_WORDS + r')*\W*$)'
_EN_NO_TOPIC_AFTER = r'(?=(?:\W+' + _EN_NO_TOPIC_WORDS + r')*\W*$)'
_DE_NO_TOPIC_IN_SENTENCE = r'(?=(?:[^\w.?!\n]+' + _DE_NO_TOPIC_WORDS + r')*[^\w.?!\n]*(?:[.?!\n]|$))'
_EN_NO_TOPIC_IN_SENTENCE = r'(?=(?:[^\w.?!\n]+' + _EN_NO_TOPIC_WORDS + r')*[^\w.?!\n]*(?:[.?!\n]|$))'
_DE_NO_TOPIC_BEFORE_NOUN = (
    r'(?:(?!\b(?:die|das|deren|dessen|über|ueber|zu|zum|zur|im|in|aus|für|fuer|bei|mit|an|am)\b|[.?!]).){0,40}'
)
_DE_NO_TOPIC_BEFORE_CUE = (
    r'(?:(?!\b(?:' + _DE_TOPIC_PREPOSITION + r'|der|des|die|das|deren|dessen|welche\w?|wie|ob|wann|wenn|um|wo|worin)\b|'
    r'[.?!]).){0,40}'
)
_EN_NO_TOPIC_BEFORE_NOUN = (
    r'(?:(?!\b(?:about|on|regarding|concerning|for|in|that|which|whose|where)\b|[.?!]).){0,40}'
)
_EN_NO_TOPIC_BEFORE_CUE = (
    r'(?:(?!\b(?:' + _EN_TOPIC_PREPOSITION + r'|that|which|whose|where|how|whether|when|\w{1,30}ing)\b|[.?!]).){0,40}'
)
_KNOWLEDGE_OVERVIEW_PATTERNS = (
    re.compile(
        r'\b(?:welche[sn]?|was für)\b' + _DE_NO_TOPIC_BEFORE_NOUN +
        r'\b(?:wissen|wissensbereich\w*|wissensr[äa]e?um\w*|themen\w*|quellen|'
        r'dokumente|informationen|inhalte|daten)\b'
        + _DE_NO_TOPIC_BEFORE_CUE +
        r'\b(?:verfügbar|verfuegbar|vorhanden|zur verfügung|zur verfuegung|zugriff|hast du|kennst du|gibt es|kannst du)\b'
        r'(?!\s+(?:mir\s+|uns\s+)?' + _DE_TOPIC_PREPOSITION + r'\b)' + _DE_NO_TOPIC_IN_SENTENCE
    ),
    # One quantifier per whitespace run before `$`: `\s*\??\s*$` split a long
    # run of spaces in every possible way (cubic).
    re.compile(r'\b(?:was|worüber|worueber)\s+(?:weißt|weisst)\s+du(?:\s+(?:alles|denn|so|eigentlich))?[\s?]*$'),
    re.compile(r'\b(?:wobei|womit|wozu)\s+kannst\s+du\s+(?:mir\s+)?helfen\b'),
    re.compile(
        r'\b(?:what|which)\b' + _EN_NO_TOPIC_BEFORE_NOUN + r'\b(?:knowledge|topics?|sources?|documents?|information)\b'
        + _EN_NO_TOPIC_BEFORE_CUE +
        r'\b(?:available|do you have|can you access|have you got|is there|are there|do you know|can you)\b'
        r'(?!\s+(?:me\s+)?' + _EN_TOPIC_PREPOSITION + r'\b)' + _EN_NO_TOPIC_IN_SENTENCE
    ),
    re.compile(r'\bwhat\s+do\s+you\s+know[\s?]*$'),
    re.compile(r'\bwhat\s+can\s+you\s+help\b'),
    # The chat calls knowledge spaces "Bereiche": "Auf welche Bereiche hast
    # du Zugriff?", "Welche Collections kennst du?". The cue must follow
    # the noun directly -- "Welche Bereiche der Police gibt es?" or
    # "Welche Bereiche gibt es in der Beihilfe?" ask about content.
    re.compile(
        r'\bwelche[nsm]?\s+(?:wissens)?(?:bereich(?:e|en)?|collections?|wissensdatenbanken|wissensquellen)\s+'
        r'(?:hast du|kennst du|kannst du|gibt es|stehen\s+(?:dir|mir|uns)(?:\s+zur\s+verf(?:ü|ue)gung)?)\b'
        + _DE_NO_TOPIC_AFTER
    ),
    re.compile(
        r'\b(?:auf\s+was|worauf)\s+(?:hast\s+du\s+(?:alles\s+|eigentlich\s+)?zugriff|kannst\s+du\s+(?:alles\s+)?zugreifen)\b'
        + _DE_NO_TOPIC_AFTER
    ),
    re.compile(
        r'\bwhich\s+(?:knowledge\s+)?(?:spaces|areas|collections)\s+(?:do you have|can you access|are available)\b'
        + _EN_NO_TOPIC_AFTER
    ),
)

# ADR-0009: overview questions the knowledge memory answers -- what a space
# contains, which documents exist (also on a topic), what one document is
# about. Only consulted while the memory is on; together with the
# "what do you know?" patterns above they then route to 'overview'.
# Each one asks what a space or document holds, never what it says on a
# point: 'Was steht im Dokument zur Kündigungsfrist?', 'Welche Dokumente
# sind für den Antrag nötig?' or 'Worum geht es in Abschnitt 3?' stay
# 'knowledge', since a summary cannot answer them and the memory turn has
# no guard of its own once it finds any summary at all.
_DE_DETAIL_PREPOSITION = r'zu[rm]?|über|ueber|bezüglich|bezueglich|hinsichtlich|wegen|zum\s+thema'
_DE_SECTION_WORDS = r'abschnitt|kapitel|absatz|paragraph|punkt|anhang|anlage|seite|tabelle|§'
_MEMORY_OVERVIEW_PATTERNS = (
    re.compile(
        r'\bwas\s+(?:ist|steht|gibt es|findet man|finde ich)\s+(?:alles\s+)?(?:in|im)\s+'
        r'(?:dem\s+|der\s+|den\s+)?(?:wissensbereich\w*|wissensr[äa]e?um\w*|bereich\w*|dokument\w*|datei\w*)\b'
        r'(?!\s+(?:' + _DE_DETAIL_PREPOSITION + r')\b)'
    ),
    re.compile(
        r'\bwelche\s+(?:dokumente|unterlagen|dateien)\b.{0,60}'
        r'\b(?:gibt es|hast du|kennst du|existieren|liegen\s+vor|sind\s+(?:vorhanden|verfügbar|verfuegbar|da)|'
        r'stehen\s+zur\s+verf(?:ü|ue)gung)\b'
    ),
    re.compile(r'\bworum\s+geht\s+es\s+(?:in|im|bei)\b(?!\s+(?:dem\s+|der\s+)?(?:' + _DE_SECTION_WORDS + r')\b)'),
    re.compile(r"\bwhat(?:'s|\s+is)\s+in\s+(?:the\s+)?(?:knowledge\s+(?:space|base)|space|collection|document|file)\b"),
    re.compile(
        r'\b(?:which|what)\s+(?:documents|files)\b.{0,40}'
        r'\b(?:do you have|have you got|are there|are available|exist|do you know|can you see)\b'
    ),
    re.compile(r'\bwhat\s+is\s+(?:the\s+)?(?:document|file)\b.{1,80}\babout\b'),
)

# Whether documents exist, without "welche": "Gibt es (spezifische)
# Dokumente zur Tierversicherung?", "Hast du Unterlagen zum Umzug?",
# "Dokumente zur X, auf die du zugreifen kannst". Never with an article
# ("Hast du die Dokumente gelesen?" is about specific ones) and never
# followed by a clause that asks what they say ("Gibt es Unterlagen, die
# die Kündigungsfrist regeln?"). Too broad for routing on their own: only
# `asks_about_space_contents` uses them, and bot_graph.py's `_route` acts
# on that only when the question also names a readable space.
_NO_CONTENT_CLAUSE = r'(?!\s*,?\s*(?:die|der|das|in\s+denen|in\s+dem|welche\w*|wo|wie|was|that|which|where|i|we)\b)'
_SPACE_EXISTENCE_PATTERNS = (
    re.compile(
        r'\b(?:gibt\s+es|existieren|hast\s+du|kennst\s+du)\s+'
        r'(?:(?!(?:die|der|den|das|dem|diese\w*|meine\w*|unsere\w*)\b)\w+\s+){0,2}(?:dokumente|unterlagen|dateien)\b'
        + _NO_CONTENT_CLAUSE
    ),
    re.compile(r'\b(?:dokumente|unterlagen|dateien)\b.{0,80}\b(?:auf\s+die|worauf)\s+du\s+(?:\w+\s+)?zugreifen\b'),
    re.compile(
        r'\b(?:are\s+there|do\s+you\s+have)\s+(?:(?!the\b|these\b|my\b|our\b)\w+\s+){0,2}(?:documents|files)\b'
        + _NO_CONTENT_CLAUSE
    ),
)


def asks_about_space_contents(message: str) -> bool:
    """True for a question about what a space or document holds -- the
    memory overview patterns plus whether documents exist at all. Only
    meaningful together with a readable space the question names
    (bot_graph.py's `_route`): that space's document list answers it."""
    lowered = message.lower()
    return any(pattern.search(lowered) for pattern in (*_MEMORY_OVERVIEW_PATTERNS, *_SPACE_EXISTENCE_PATTERNS))


def answered_from_bot_overview(message: str) -> bool:
    """True for the questions the bot answered from its own configuration
    before the memory existed ('Was weißt du?'): with the memory on they
    route to 'overview', and when that turn finds nothing they must still
    get that answer, never a chunk search ending in the guard."""
    lowered = message.lower()
    return any(pattern.search(lowered) for pattern in _KNOWLEDGE_OVERVIEW_PATTERNS)

# Multi-step/comparison: 'vergleich\w*' covers 'vergleiche/vergleichen/...'.
_COMPLEX_PATTERNS = (
    _InOrder(re.compile(r'\bvergleich\w*\b'), re.compile(r'\b(?:und|oder)\b')),
    _InOrder(re.compile(r'\berst\b'), re.compile(r'\bdann\b')),
)


def _has_multiple_linked_questions(message: str) -> bool:
    """'mehrere Fragezeichen + und/oder-Verknuepfung' from the task spec:
    at least two questions joined by 'und'/'oder' (e.g. 'Wie ist X? Und was
    ist Y?'). A plain question-mark count plus an und/oder substring check
    -- deliberately no smarter than that, same spirit as every other RULES
    pattern in this module.
    """
    return message.count('?') >= 2 and (' und ' in message or ' oder ' in message)


def agent_mode_active(bot: BotConfig) -> bool:
    return bot.agent is not None and bot.agent.enabled and (
        bot.model.provider == 'fake' or bool(bot.model.supports_tools)
    )


def _matched_rules_intent(message: str, bot: BotConfig, memory: bool = False) -> Intent | None:
    """The lowercased message's intent per the RULES heuristics, checked in
    the task spec's own listed order (greeting, document, action, complex),
    or None if nothing matched -- in which case _decide_rules applies the
    retrieval-dependent 'sonst' default itself.
    """
    if _is_greeting(message):
        return 'conversational'
    if memory and any(
        pattern.search(message) for pattern in (*_KNOWLEDGE_OVERVIEW_PATTERNS, *_MEMORY_OVERVIEW_PATTERNS)
    ):
        return 'overview'
    if any(pattern.search(message) for pattern in _KNOWLEDGE_OVERVIEW_PATTERNS):
        return 'conversational'
    if bot.model.provider == 'n8n' or agent_mode_active(bot):
        requests = message
    else:
        requests = _without_questions_and_statements(message)
    if any(pattern.search(requests) for pattern in _DOCUMENT_PATTERNS):
        return 'document'
    if any(pattern.search(requests) for pattern in _ACTION_PATTERNS):
        return 'action'
    if any(pattern.search(message) for pattern in _COMPLEX_PATTERNS) or _has_multiple_linked_questions(message):
        return 'complex'
    return None


def _blocked_by_keywords(message: str, bot: BotConfig) -> str | None:
    """The first `bot.guard.blocked_topics` entry one of whose `keywords`
    occurs at a word start in `message` (case-insensitive), else None. The
    deterministic floor of the topic block: applied in both modes, also
    when the LLM classifier says nothing or fails."""
    lowered = message.lower()
    for topic in bot.guard.blocked_topics:
        if any(re.search(rf'\b{re.escape(keyword.lower())}', lowered) for keyword in topic.keywords):
            return topic.name
    return None


def _decide_rules(message: str, bot: BotConfig, memory: bool = False) -> RouterDecision:
    matched = _matched_rules_intent(message.lower(), bot, memory)
    intent = matched if matched is not None else ('knowledge' if bot.retrieval.enabled else 'conversational')
    needs_retrieval, needs_tool = _flags_for_intent(intent, bot)
    confidence = _CONFIDENT if matched is not None else _DEFAULT
    return RouterDecision(
        intent=intent, confidence=confidence, needs_retrieval=needs_retrieval, needs_tool=needs_tool,
        blocked_topic=_blocked_by_keywords(message, bot),
    )


# --- LLM mode ----------------------------------------------------------------

_LLM_SYSTEM_PROMPT = (
    'You are an intent classifier for a chat routing system. Classify the '
    "user's next message into exactly one of these intents:\n"
    '- conversational: greetings, small talk, thanks, and questions about which '
    "knowledge, topics or sources the bot itself has available (answered from the bot's "
    'own configuration, not from the knowledge base)\n'
    "- knowledge: a question answerable from the bot's knowledge base, also when it comes with "
    'a greeting or thanks\n'
    '- document: the user is handing over a document/text of their own to '
    'process directly (summarize, translate, ...)\n'
    '- action: the user wants an action performed (book, send, create a '
    'ticket, cancel, ...)\n'
    '- complex: a multi-step request or a comparison spanning more than one '
    'of the above\n\n'
    'Respond with JSON only, no other text and no explanation: '
    '{"intent": "<one of the five intents above>", "confidence": <number between 0.0 and 1.0>}'
)

_LLM_MEMORY_SYSTEM_PROMPT = _LLM_SYSTEM_PROMPT.replace(
    '- conversational: greetings, small talk, thanks, and questions about which '
    "knowledge, topics or sources the bot itself has available (answered from the bot's "
    'own configuration, not from the knowledge base)\n',
    '- conversational: greetings, small talk and thanks\n'
    '- overview: questions about which knowledge, topics or documents are available, what a '
    'knowledge space contains, which documents exist on a topic, or what one document is about\n',
).replace('one of the five intents above', 'one of the six intents above')

_CODE_FENCE_RE = re.compile(r'```(?:json)?\s*(.*?)\s*```', re.DOTALL)


def _strip_code_fence(text: str) -> str:
    """Unwrap a ```/```json fenced block if present, else return `text`
    unchanged. LLMs asked for "JSON only" still commonly wrap it in a
    fenced code block anyway -- tolerating that is cheaper than fighting it
    with a stricter prompt.
    """
    match = _CODE_FENCE_RE.search(text)
    return match.group(1) if match else text


def _parse_llm_classification(raw: str, memory: bool = False) -> tuple[Intent, float, str | None]:
    """Parse `raw` (an LLMCallable's return value) as
    `{"intent": ..., "confidence": ...}`. Raises ValueError for anything
    that doesn't yield a valid (Intent, float) pair -- malformed JSON, a
    JSON value that isn't an object, an intent outside the five known
    values, or a non-numeric confidence -- which _decide_llm catches to
    trigger the RULES fallback (see this module's docstring).
    """
    stripped = _strip_code_fence(raw).strip()
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValueError(f'router LLM response is not valid JSON: {exc}') from exc

    if not isinstance(data, dict):
        raise ValueError(f'router LLM response is not a JSON object: {data!r}')

    intent = data.get('intent')
    if intent not in (_MEMORY_INTENTS if memory else _INTENTS):
        raise ValueError(f'router LLM response has an unknown intent: {intent!r}')

    confidence = data.get('confidence')
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
        raise ValueError(f'router LLM response has a non-numeric confidence: {confidence!r}')

    # Optional: only asked for when the bot blocks topics; anything but a
    # string is "none" (an unknown name is dropped by `_decide_llm`).
    blocked = data.get('blocked_topic')
    return intent, float(confidence), blocked if isinstance(blocked, str) else None


def _blocked_topics_instruction(bot: BotConfig) -> str:
    """Appended to the classifier prompt when the bot blocks topics -- the
    topic check rides on the same single router call, no second one."""
    topics = '\n'.join(
        f'- {topic.name}' + (f': {topic.description}' if topic.description else '')
        for topic in bot.guard.blocked_topics
    )
    return (
        '\n\nThese topics are blocked for this bot:\n'
        f'{topics}\n'
        'If the message asks about, or for an opinion on, one of them, add "blocked_topic": "<the exact topic name '
        'above>" to the JSON; otherwise add "blocked_topic": null.'
    )


def _classification_messages(message: str, memory: bool = False, bot: BotConfig | None = None) -> list[dict[str, str]]:
    system = _LLM_MEMORY_SYSTEM_PROMPT if memory else _LLM_SYSTEM_PROMPT
    if bot is not None and bot.guard.blocked_topics:
        system += _blocked_topics_instruction(bot)
    return [
        {'role': 'system', 'content': system},
        {'role': 'user', 'content': message},
    ]


def _decide_llm(message: str, bot: BotConfig, llm_call: LLMCallable, memory: bool = False) -> RouterDecision:
    try:
        raw = llm_call(_classification_messages(message, memory, bot), bot.model.model)
        intent, confidence, blocked = _parse_llm_classification(raw, memory)
    except Exception as exc:  # noqa: BLE001 -- any provider/parse failure falls back, see module docstring
        logger.warning('router LLM classification failed, falling back to RULES: %s', exc)
        return replace(_decide_rules(message, bot, memory), router_fallback=True)

    names = {topic.name for topic in bot.guard.blocked_topics}
    needs_retrieval, needs_tool = _flags_for_intent(intent, bot)
    return RouterDecision(
        intent=intent, confidence=confidence, needs_retrieval=needs_retrieval, needs_tool=needs_tool,
        blocked_topic=(blocked if blocked in names else None) or _blocked_by_keywords(message, bot),
    )


# --- Entry point ---------------------------------------------------------


def route(
    message: str,
    bot: BotConfig,
    mode: str = 'rules',
    llm_call: LLMCallable | None = None,
    memory: bool = False,
) -> RouterDecision:
    """Classify `message`'s intent for `bot` and return the RouterDecision
    a later stage's chat pipeline builds ChatTrace from (see
    app/schemas/chat.py).

    `mode` mirrors settings.router_mode's values ('rules'/'llm') but is
    taken as an explicit argument rather than read from `settings` here --
    see this module's docstring. Anything other than the literal string
    'llm' is treated as RULES, matching settings.router_mode's own "plain
    str, not a Literal/enum" looseness (app/core/config.py) -- an
    unrecognised mode falls back to the deterministic default rather than
    raising.

    `llm_call` is only consulted when `mode == 'llm'`; passing that mode
    without an `llm_call` (nothing to call) is treated the same as any
    other 'llm'-mode failure -- a RULES decision with `router_fallback=True`.

    `memory` (ADR-0009, settings.knowledge_memory_mode != 'off') adds the
    'overview' intent for questions the knowledge memory answers; without it
    routing is unchanged.
    """
    if mode == 'llm' and llm_call is not None:
        return _decide_llm(message, bot, llm_call, memory)
    if mode == 'llm':
        return replace(_decide_rules(message, bot, memory), router_fallback=True)
    return _decide_rules(message, bot, memory)
