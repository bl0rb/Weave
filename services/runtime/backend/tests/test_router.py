"""Unit tests for app/services/router.py's RULES and 'llm' classification
modes -- built directly against BotConfig instances (see test_bot_schema.py
for the same style), independent of the filesystem/botconfig.py layer.

The RULES-mode tests are exactly the task concept's own worked examples
(see docs/adr and the module-level task description this stage was built
from); the 'llm'-mode tests cover its three documented outcomes: a valid
JSON response, a JSON response wrapped in a markdown code fence, and a
broken (unparseable) response that must fall back to RULES with
`router_fallback=True`.
"""

import pytest

from app.schemas.bot import BotConfig
from app.services.router import route

_BASE_BOT = {
    'id': 'test-bot',
    'name': 'Test Bot',
    'model': {'model': 'fake-chat'},
    'system_prompt': 'You are a bot.',
}


def _bot(*, retrieval_enabled: bool) -> BotConfig:
    return BotConfig.model_validate({**_BASE_BOT, 'retrieval': {'enabled': retrieval_enabled}})


def _acting_bot(kind: str, retrieval_enabled: bool) -> BotConfig:
    subagent = {'id': 'hr', 'name': 'HR', 'mission': 'HR-Fragen', 'collections': ['hr']}
    return BotConfig.model_validate({
        **_BASE_BOT, 'retrieval': {'enabled': retrieval_enabled},
        **({'model': {'provider': 'n8n', 'model': 'flow'}, 'n8n': {'webhook_url': 'https://n8n.example/hook'}}
           if kind == 'n8n' else {'agent': {'enabled': True, 'subagents': [subagent]}}),
    })


# --- RULES mode: the task concept's own worked examples ---------------------


def test_greeting_is_conversational():
    decision = route('Hallo', _bot(retrieval_enabled=False))
    assert decision.intent == 'conversational'
    assert decision.needs_retrieval is False
    assert decision.needs_tool is False
    assert decision.confidence == 0.9


def test_knowledge_question_routes_to_knowledge_when_bot_has_retrieval():
    decision = route(
        'Welche Kündigungsfrist gilt laut unserem Arbeitsvertrag?',
        _bot(retrieval_enabled=True),
    )
    assert decision.intent == 'knowledge'
    assert decision.needs_retrieval is True
    assert decision.needs_tool is False


def test_available_knowledge_question_is_conversational_even_with_retrieval():
    # Answered from the system prompt's knowledge overview (app/services/
    # chat.py's `_knowledge_overview_block`), never via retrieval + guard.
    for message in (
        'Welches Wissen steht mir zur Verfügung?',
        'Welche Themen hast du?',
        'Was weißt du?',
        'Wobei kannst du mir helfen?',
        'Which topics are available?',
        'What do you know?',
    ):
        decision = route(message, _bot(retrieval_enabled=True))
        assert decision.intent == 'conversational', message
        assert decision.needs_retrieval is False, message


def test_real_knowledge_questions_about_documents_still_route_to_knowledge():
    # A topic attached (preposition between noun and cue, or after the cue)
    # means a real question: retrieval and the guard must run.
    for message in (
        'Welche Dokumente regeln die Urlaubsplanung?',
        'Was weißt du über die Kündigungsfrist?',
        'Welche Informationen stehen im Arbeitsvertrag zur Kündigungsfrist?',
        'Welche Daten stehen in der Tabelle?',
        'Welche Dokumente gibt es zum Thema Urlaub?',
        'Welche Dokumente zum Thema Urlaub gibt es?',
        'Welche Themen kannst du mir zur Reisekostenrichtlinie nennen?',
        'Welche Informationen hast du zum Arbeitsvertrag?',
        'What information do you have about the contract?',
        'Which documents are there for the onboarding?',
    ):
        decision = route(message, _bot(retrieval_enabled=True))
        assert decision.intent == 'knowledge', message


def test_action_imperative_routes_to_action():
    decision = route('Buche mir einen Flug nach München.', _bot(retrieval_enabled=False))
    assert decision.intent == 'action'
    assert decision.needs_tool is True
    assert decision.needs_retrieval is False
    assert decision.confidence == 0.9


@pytest.mark.parametrize('message', [
    'Wie buche ich eine Dienstreise?',
    'Wie lege ich einen neuen Benutzer an?',
    'Wie schicke ich eine Krankmeldung?',
    'Wie fasse ich ein Protokoll zusammen?',
    'Wie übersetze ich eine Rechnung für den Zoll?',
    'Wo storniere ich eine Buchung?',
    'Wie buche oder storniere ich ein Hotel?',
    'An wen sende ich die Spesenabrechnung?',
    'Bis wann muss ich die Krankmeldung schicken?',
    'Darf man Patientenakten per Mail schicken?',
    'Dürfen Mitarbeiter Verträge, Belege und Rechnungen per Mail schicken?',
    'Ist es erlaubt, Akten per Mail zu schicken?',
    'Wohin schicken wir die Rechnungen?',
    'Wie schickt man ein Paket ins Ausland?',
    'Wer schickt die Lohnabrechnung?',
    'Mein Chef schickt mich auf Dienstreise, was wird erstattet?',
    'Ich buche oft Reisen, was wird erstattet?',
    'Was kostet es, wenn ich eine Reise storniere?',
    'Kannst du mir sagen, wie ich eine Reise buche?',
    'Können Sie mir erklären, wie ich Unterlagen an HR schicken kann?',
    'Erkläre mir, wo ich einen Lieferanten anlege oder eine Rechnung sende.',
    'Hallo, wie buche ich einen Raum?',
    'How do I book a business trip?',
    'How do I create a new user?',
    'Where do I send a sick note?',
    'Am I allowed to send files by mail?',
    'Kunden schicken uns Reklamationen, wer ist zuständig?',
    'Die Lieferanten schicken Rechnungen als PDF. Wer prüft sie?',
    'Manche Kollegen schicken Akten per Mail, ist das erlaubt?',
    'Abteilungen fassen ihre Berichte zusammen. Bis wann?',
    'Wenn Kunden uns Reklamationen schicken, wer ist zuständig?',
    'Kunden, die uns Akten schicken, erhalten eine Bestätigung. Von wem?',
    'Gibt es Regeln für Kunden, die uns Akten per Mail schicken?',
    'Gibt es Vorgaben zum Schicken von Akten?',
    'Ich möchte Akten per Mail schicken, ist das erlaubt?',
    'Ich möchte wissen, wie ich eine Mail an alle schicken kann',
    'An wen würde ich die Rechnung schicken?',
    'Wohin muss ich das Formular schicken - und bis wann?',
])
def test_questions_and_statements_with_action_verbs_route_to_knowledge(message):
    decision = route(message, _bot(retrieval_enabled=True))
    assert decision.intent == 'knowledge'
    assert decision.needs_retrieval is True


@pytest.mark.parametrize(('message', 'intent'), [
    ('Buche mir einen Flug nach München.', 'action'),
    ('Danke! Buche mir bitte einen Flug.', 'action'),
    ('Ich bin morgen in Köln, buche mir ein Hotel.', 'action'),
    ('Ich bin morgen in Köln und brauche ein Hotel. Buche es bitte.', 'action'),
    ('Ich bin krank bitte storniere meine Termine', 'action'),
    ('Wie besprochen storniere die Reise', 'action'),
    ('Wie ist das Wetter in Rom? Buche mir einen Flug dorthin.', 'action'),
    ('Den Vertrag sende bitte an Anna.', 'action'),
    ('Für Montag lege einen Termin an', 'action'),
    ('Erstelle ein Ticket', 'action'),
    ('Schick mir, was ich brauche', 'action'),
    ('Schicken Sie mir bitte das Formular.', 'action'),
    ('Bitte das Protokoll an Anna schicken', 'action'),
    ('Schickst du mir das Formular?', 'action'),
    ('Kannst du mir das Formular schicken?', 'action'),
    ('Ich bin krank, kannst du mir das Formular schicken?', 'action'),
    ('Könnten Sie mir das Formular schicken?', 'action'),
    ('Ich möchte, dass du mir das Formular schickst', 'action'),
    ('Ich kann mich nicht anmelden - erstelle ein Ticket', 'action'),
    ('Ich kann mich nicht anmelden — erstelle ein Ticket', 'action'),
    ('Ich kann mich nicht anmelden – erstelle ein Ticket', 'action'),
    ('Ich brauche einen Flug nach Rom - buche ihn für Montag', 'action'),
    ('Ich habe wenig Zeit - fasse den Text zusammen', 'document'),
    ('Ich möchte eine Mail an Anna schicken', 'action'),
    ('Gerne würde ich Anna eine Mail schicken.', 'action'),
    ('Wir wollen das Formular an Anna schicken', 'action'),
    ('Dann schicken Sie mir das Formular', 'action'),
    ('Bitte das Formular schicken an Anna', 'action'),
    ('Kannst du Anna das Formular schicken bevor sie geht?', 'action'),
    ('Das Protokoll an Anna schicken und danach löschen', 'action'),
    ('Wenn du Zeit hast, kannst du mir das Formular schicken?', 'action'),
    ('Fass zusammen, was ich tun muss', 'document'),
    ('Fassen Sie den Text bitte zusammen', 'document'),
    ('Übersetze den Text, den ich dir gebe', 'document'),
    ('Wie gefällt dir der Text? Fasse ihn zusammen.', 'document'),
])
@pytest.mark.parametrize('retrieval_enabled', [False, True])
def test_requests_keep_their_intent(message, intent, retrieval_enabled):
    assert route(message, _bot(retrieval_enabled=retrieval_enabled)).intent == intent


@pytest.mark.parametrize('kind', ['n8n', 'agent'])
@pytest.mark.parametrize(('message', 'intent'), [
    ('Ich möchte eine Mail an Anna schicken', 'action'),
    ('Ich brauche einen Flug nach Rom - buche ihn für Montag', 'action'),
    ('Wie storniere ich meine Reise?', 'action'),
    ('Ich muss Anna eine Mail schicken', 'action'),
    ('Kunden schicken uns Akten', 'action'),
    ('Wie fasse ich ein Protokoll zusammen?', 'document'),
])
@pytest.mark.parametrize('retrieval_enabled', [False, True])
def test_bots_that_can_act_get_every_message_with_an_action_verb(kind, message, intent, retrieval_enabled):
    assert route(message, _acting_bot(kind, retrieval_enabled)).intent == intent


def test_an_agent_without_tool_support_does_not_count_as_acting():
    bot = _acting_bot('agent', True)
    bot = bot.model_copy(update={'model': bot.model.model_copy(update={'provider': 'openai', 'supports_tools': False})})
    assert route('Wie storniere ich meine Reise?', bot).intent == 'knowledge'


@pytest.mark.parametrize('message', [
    'Welche Informationen gibt es, wie ich Urlaub beantrage?',
    'Welche Informationen gibt es, ob Homeoffice erlaubt ist?',
    'Welche Informationen gibt es, wann die Kantine öffnet?',
    'Welche Informationen kannst du mir geben, die den Urlaub betreffen?',
    'Welche Dokumente gibt es, um Urlaub zu beantragen?',
    'Welche Dokumente gibt es, wenn ich krank bin?',
    'Welche Dokumente gibt es, deren Inhalt die Frist regelt?',
    'Welche Dokumente, die den Urlaub regeln, gibt es?',
    'Welche Themen gibt es, die du zum Urlaub kennst?',
    'Welche Regeln für den Umgang mit Daten gibt es?',
    'Welche Dokumente brauche ich? Kannst du mir helfen?',
    'What documents are there regulating refunds?',
    'What documents are there to request leave?',
    'What information can you give me about parental leave?',
    'What information is available whether home office is allowed?',
    'Which documents that describe refunds are available?',
    'Which documents regulating refunds are available?',
    'Which rules for documents are there?',
    'Welche Dokumente gibt es, in denen die Kündigungsfrist geregelt ist?',
    'Welche Dokumente gibt es in denen die Kündigungsfrist geregelt ist?',
    'Welche Dokumente gibt es denn, die den Urlaub regeln?',
    'Welche Informationen gibt es, die den Urlaubsanspruch bei Teilzeit betreffen?',
    'Welche Themen gibt es, die der Betriebsrat mitbestimmen muss?',
    'Welche Informationen hast du, aus denen die Höhe der Pauschale hervorgeht?',
    'What documents are there that describe the refund policy?',
    'Which documents are available in which the notice period is defined?',
    'What documents do you have available that describe the refund policy?',
    'What information do you have covering parental leave?',
])
def test_availability_questions_with_a_topic_clause_route_to_knowledge(message):
    decision = route(message, _bot(retrieval_enabled=True))
    assert decision.intent == 'knowledge'
    assert decision.needs_retrieval is True


@pytest.mark.parametrize('message', [
    'Welche Themen gibt es?',
    'Welche Themen gibt es hier denn alles?',
    'Welche Informationen kannst du mir geben?',
    'Welche Dokumente gibt es, auf die du zugreifen kannst?',
    'Welche Themen gibt es, die du kennst?',
    'What documents are there?',
    'What information do you have available right now?',
    'Which documents are there that you can access?',
    'Welche Themen gibt es? Ich bin neu hier.',
    'Welche Dokumente gibt es und wie viele?',
    'Welche Themen kannst du beantworten?',
    'Welche Arten von Informationen hast du?',
    'Welche Dokumente gibt es, auf die ich zugreifen kann?',
    'Welche Dokumente gibt es, auf die ich Zugriff habe?',
    'Welche Dokumente gibt es, die wir nutzen können?',
    'Welche Dokumente gibt es, die ich lesen darf?',
    'Welche Themen gibt es, zu denen ich dich fragen kann?',
    'Welche Bereiche gibt es, auf die ich zugreifen kann?',
    'What documents are there that I can access?',
    'What topics are there that I can ask about?',
    'Which documents are there that we can use?',
    'What information can you give me?',
    'What sources do you have? I am new here.',
])
def test_availability_questions_without_a_topic_stay_conversational(message):
    decision = route(message, _bot(retrieval_enabled=True))
    assert decision.intent == 'conversational'
    assert decision.needs_retrieval is False


def test_document_direct_processing_routes_to_document():
    decision = route('Fass dieses PDF zusammen.', _bot(retrieval_enabled=False))
    assert decision.intent == 'document'
    assert decision.needs_retrieval is False
    assert decision.needs_tool is False


def test_multi_step_comparison_routes_to_complex():
    decision = route(
        'Vergleiche die Regelungen aus Vertrag A und Vertrag B.',
        _bot(retrieval_enabled=False),
    )
    assert decision.intent == 'complex'
    assert decision.needs_tool is True


def test_complex_needs_retrieval_only_when_bot_has_retrieval_enabled():
    decision = route(
        'Vergleiche die Regelungen aus Vertrag A und Vertrag B.',
        _bot(retrieval_enabled=True),
    )
    assert decision.intent == 'complex'
    assert decision.needs_retrieval is True
    assert decision.needs_tool is True


def test_knowledge_like_question_without_retrieval_falls_back_to_conversational():
    decision = route('Wie funktioniert RAG?', _bot(retrieval_enabled=False))
    assert decision.intent == 'conversational'
    assert decision.needs_retrieval is False
    assert decision.confidence == 0.6


def test_greeting_or_thanks_around_a_factual_question_still_routes_to_knowledge():
    # A polite question must not skip retrieval and the source guard.
    for message in (
        'Hallo, wie hoch ist die Reisekostenpauschale?',
        'Hallo, wie lange ist die Kündigungsfrist laut Arbeitsvertrag?',
        'Wie hoch ist die Reisekostenpauschale? Danke im Voraus',
        'Guten Morgen! Wie viele Urlaubstage habe ich?',
        'Dank der neuen Regelung: wie viel Urlaub bleibt mir?',
        'Hi, how many vacation days do I get?',
        'Hallo, Urlaubsanspruch?',
    ):
        decision = route(message, _bot(retrieval_enabled=True))
        assert decision.intent == 'knowledge', message
        assert decision.needs_retrieval is True, message


def test_pure_greetings_and_thanks_stay_conversational():
    for message in (
        'Hallo!',
        'Hallo mein Freund, wie geht es dir heute?',
        "Hi, wie geht's?",
        'Vielen Dank für die Hilfe!',
        'Danke, super!',
        'Guten Morgen zusammen',
        'Hallo Anna!',
        'Hi there, how are you doing today?',
        'Thanks a lot!',
    ):
        decision = route(message, _bot(retrieval_enabled=True))
        assert decision.intent == 'conversational', message
        assert decision.needs_retrieval is False, message


def test_greeting_with_another_intent_keeps_that_intent():
    assert route('Hallo, fass dieses PDF zusammen.', _bot(retrieval_enabled=False)).intent == 'document'
    assert route('Danke! Buche mir bitte einen Flug.', _bot(retrieval_enabled=False)).intent == 'action'


def test_ordered_two_word_patterns_keep_their_regex_semantics():
    bot = _bot(retrieval_enabled=False)
    assert route('Fasse bitte den Text zusammen', bot).intent == 'document'
    assert route('Lege mir einen Termin an', bot).intent == 'action'
    assert route('Erst prüfen, dann buchen', bot).intent == 'complex'
    # Order and same-line still matter, exactly like `first.*second` did.
    assert route('Zusammen fassen wir das', bot).intent == 'conversational'
    assert route('Vergleiche\nund', bot).intent == 'conversational'


def test_rules_router_is_linear_on_adversarial_maximum_length_messages():
    # `a.*b` with many `a` and no `b`, and stacked `\s*` before
    # `$`, took 0.2-0.35 s (quadratic) and hours (cubic) at 32,000 chars;
    # now a few ms. Generous bound against slow CI machines.
    import time

    from app.schemas.chat import MAX_MESSAGE_CHARS

    def filled(unit: str) -> str:
        return (unit * (MAX_MESSAGE_CHARS // len(unit) + 1))[:MAX_MESSAGE_CHARS]

    messages = [filled(unit) for unit in (
        'lege ', 'fasse ', 'vergleich ', 'erst ', 'welche themen ', 'hallo ', 'ich schicken ', 'welche themen gibt es hier ',
        'kunden schicken uns ', 'ich möchte schicken? ', ' - ', 'welche themen gibt es, auf die ich ',
        'what documents do you have that ',
    )]
    messages += [
        ('was weißt du' + ' ' * MAX_MESSAGE_CHARS)[: MAX_MESSAGE_CHARS - 1] + 'x',
        ('what do you know' + ' ' * MAX_MESSAGE_CHARS)[: MAX_MESSAGE_CHARS - 1] + 'x',
        ('welche themen gibt es' + ' ' * MAX_MESSAGE_CHARS)[: MAX_MESSAGE_CHARS - 1] + 'x',
        ('welche themen gibt es' + ' hier' * MAX_MESSAGE_CHARS)[: MAX_MESSAGE_CHARS - 1] + 'x',
        ('what documents ' + 'a' * MAX_MESSAGE_CHARS)[:MAX_MESSAGE_CHARS],
    ]
    bot = _bot(retrieval_enabled=True)
    for message in messages:
        started = time.perf_counter()
        route(message, bot)
        route(message, bot, memory=True)
        elapsed = time.perf_counter() - started
        assert elapsed < 1.0, (message[:20], elapsed)


# --- RULES mode: a couple of supporting cases past the worked examples ------


def test_default_branch_confidence_is_lower_than_a_matched_pattern():
    matched = route('Hallo', _bot(retrieval_enabled=False))
    default = route('Wie funktioniert RAG?', _bot(retrieval_enabled=False))
    assert matched.confidence > default.confidence


def test_rules_decision_never_sets_router_fallback():
    decision = route('Hallo', _bot(retrieval_enabled=False))
    assert decision.router_fallback is False


# --- LLM mode ----------------------------------------------------------------


def test_llm_mode_valid_json_response():
    calls = []

    def fake_llm(messages, model):
        calls.append((messages, model))
        return '{"intent": "action", "confidence": 0.95}'

    decision = route('Buche einen Tisch für heute Abend.', _bot(retrieval_enabled=False), mode='llm', llm_call=fake_llm)

    assert decision.intent == 'action'
    assert decision.confidence == 0.95
    assert decision.needs_tool is True
    assert decision.router_fallback is False
    # The callable actually got invoked with (messages, model), not bypassed.
    assert len(calls) == 1
    messages, model = calls[0]
    assert model == 'fake-chat'
    assert any(msg['role'] == 'user' and 'Tisch' in msg['content'] for msg in messages)


def test_llm_mode_json_wrapped_in_code_fence():
    def fake_llm(messages, model):
        return '```json\n{"intent": "knowledge", "confidence": 0.8}\n```'

    decision = route('Irgendeine Wissensfrage.', _bot(retrieval_enabled=True), mode='llm', llm_call=fake_llm)

    assert decision.intent == 'knowledge'
    assert decision.confidence == 0.8
    assert decision.needs_retrieval is True
    assert decision.router_fallback is False


def test_llm_mode_broken_json_falls_back_to_rules_with_flag():
    def fake_llm(messages, model):
        return 'this is not json at all'

    decision = route('Hallo', _bot(retrieval_enabled=False), mode='llm', llm_call=fake_llm)

    assert decision.intent == 'conversational'
    assert decision.router_fallback is True


def test_llm_mode_unknown_intent_in_response_falls_back_to_rules():
    def fake_llm(messages, model):
        return '{"intent": "not-a-real-intent", "confidence": 0.9}'

    decision = route('Buche mir einen Flug nach München.', _bot(retrieval_enabled=False), mode='llm', llm_call=fake_llm)

    assert decision.intent == 'action'  # RULES fallback still classifies this correctly
    assert decision.router_fallback is True


def test_llm_mode_provider_exception_falls_back_to_rules():
    def raising_llm(messages, model):
        raise RuntimeError('provider unreachable')

    decision = route('Hallo', _bot(retrieval_enabled=False), mode='llm', llm_call=raising_llm)

    assert decision.intent == 'conversational'
    assert decision.router_fallback is True


def test_llm_mode_without_llm_call_falls_back_to_rules():
    decision = route('Hallo', _bot(retrieval_enabled=False), mode='llm', llm_call=None)

    assert decision.intent == 'conversational'
    assert decision.router_fallback is True


# --- blocked topics (guard.blocked_topics) ------------------------------------

_POLITICS = {
    'name': 'Politische Themen',
    'description': 'Parteien, Wahlen, politische Debatten',
    'keywords': ['partei', 'bundestag'],
}


def _blocking_bot() -> BotConfig:
    return BotConfig.model_validate({
        **_BASE_BOT, 'retrieval': {'enabled': True}, 'guard': {'blocked_topics': [_POLITICS]},
    })


def test_rules_mode_blocks_by_keyword_at_a_word_start_only():
    bot = _blocking_bot()
    assert route('Was hältst du von den Parteien?', bot).blocked_topic == 'Politische Themen'
    # Also for small talk -- the block is independent of the intent.
    assert route('Hallo, wen soll ich im Bundestag wählen?', bot).blocked_topic == 'Politische Themen'
    assert route('Wie beantrage ich Urlaub?', bot).blocked_topic is None
    assert route('Wer ist die Gegenpartei im Vertrag?', bot).blocked_topic is None


def test_llm_mode_reports_a_blocked_topic_from_the_same_router_call():
    bot = _blocking_bot()
    seen = []

    def _llm(messages, model):
        seen.append(messages)
        return '{"intent": "knowledge", "confidence": 0.8, "blocked_topic": "Politische Themen"}'

    decision = route('Wie stehst du zur Migrationsdebatte?', bot, mode='llm', llm_call=_llm)
    assert decision.blocked_topic == 'Politische Themen'
    assert decision.intent == 'knowledge'
    assert len(seen) == 1
    assert '- Politische Themen: Parteien, Wahlen, politische Debatten' in seen[0][0]['content']


def test_llm_mode_ignores_unknown_topic_names_but_keeps_the_keyword_floor():
    bot = _blocking_bot()
    decision = route('Urlaub?', bot, mode='llm', llm_call=lambda m, model: '{"intent": "knowledge", "confidence": 0.8, "blocked_topic": "Sport"}')
    assert decision.blocked_topic is None
    decision = route('Was sagt die Partei?', bot, mode='llm', llm_call=lambda m, model: '{"intent": "knowledge", "confidence": 0.8, "blocked_topic": null}')
    assert decision.blocked_topic == 'Politische Themen'
    # A failed classifier falls back to RULES, keywords included.
    decision = route('Was sagt die Partei?', bot, mode='llm', llm_call=lambda m, model: 'kaputt')
    assert decision.router_fallback is True and decision.blocked_topic == 'Politische Themen'


def test_classifier_prompt_is_unchanged_without_blocked_topics():
    seen = []
    route('Urlaub?', _bot(retrieval_enabled=True), mode='llm', llm_call=lambda m, model: seen.append(m) or '{"intent": "knowledge", "confidence": 0.8}')
    assert 'blocked' not in seen[0][0]['content']


def test_space_and_access_questions_are_overview_questions():
    # "Bereiche" is what the chat calls knowledge spaces ("Alle Bereiche").
    for message in (
        'Auf welche Bereiche hast du Zugriff?',
        'Welche Bereiche kennst du?',
        'Welche Collections hast du?',
        'Zu welchen Bereichen hast du Informationen?',
        'Worauf hast du Zugriff?',
        'Auf was kannst du zugreifen?',
        'Which spaces do you have?',
    ):
        assert route(message, _bot(retrieval_enabled=True)).intent == 'conversational', message
        assert route(message, _bot(retrieval_enabled=True), memory=True).intent == 'overview', message
    for message in (
        'Welche Bereiche der Police gibt es?',
        'Welche Bereiche gibt es in der Beihilfe?',
        'Worauf hast du Zugriff bei der Beihilfe?',
    ):
        assert route(message, _bot(retrieval_enabled=True), memory=True).intent == 'knowledge', message


def test_whether_documents_exist_is_a_space_contents_question_but_not_routed_on_its_own():
    from app.services.router import asks_about_space_contents

    for message in (
        'Gibt es spezifische Dokumente zur Tierversicherung, auf die du zugreifen kannst?',
        'Gibt es Dokumente zur Tierversicherung?',
        'Hast du Unterlagen zum Umzug?',
        'Are there any documents on pets?',
    ):
        assert asks_about_space_contents(message), message
        # Only together with a named readable space (bot_graph._route).
        for memory in (False, True):
            assert route(message, _bot(retrieval_enabled=True), memory=memory).intent == 'knowledge', message
    for message in (
        'Hast du die Dokumente gelesen?',
        'Kennst du meine Dokumente?',
        'Gibt es in der Police eine Klausel?',
        'Welche Dokumente sind für den Antrag nötig?',
        'Was steht in den Unterlagen zur Kündigung?',
        'Gibt es Unterlagen, die die Kündigungsfrist regeln?',
        'Gibt es Dokumente, in denen steht, dass Katzen versichert sind?',
        'Are there any documents I need to submit for a claim?',
    ):
        assert not asks_about_space_contents(message), message
        assert route(message, _bot(retrieval_enabled=True), memory=True).intent == 'knowledge', message


def test_space_questions_with_a_topic_behind_filler_words_stay_knowledge():
    for message in (
        'Welche Bereichsleiter gibt es?',
        'Welche Bereiche gibt es denn in der Police?',
        'Welche Bereiche gibt es eigentlich bei der Hausratversicherung?',
        'Worauf hast du Zugriff bezüglich Kfz?',
    ):
        for memory in (False, True):
            assert route(message, _bot(retrieval_enabled=True), memory=memory).intent == 'knowledge', message
    assert route('Welche Bereiche stehen mir zur Verfügung?', _bot(retrieval_enabled=True)).intent == 'conversational'


def test_space_questions_about_content_are_searched():
    for message in (
        'Welche Bereiche gibt es, in denen Gefahrstoffe gelagert werden?',
        'Welche Bereiche gibt es mit erhöhter Brandgefahr?',
        'Welche Bereiche gibt es ohne Rauchmelder?',
        'Welche Bereiche gibt es, die eine Schutzbrille verlangen?',
        'Welche Bereiche gibt es laut Hygieneplan?',
        'Welche Bereiche gibt es nach dem Brandschutzplan?',
        'Welche Bereiche gibt es? In welchen werden Gefahrstoffe gelagert?',
        'Welche Bereiche kannst du mir nennen, die abgeschlossen sein müssen?',
        'Worauf hast du Zugriff, wenn ich krank bin?',
        'Which areas are available with parking?',
        'Which areas are available without a badge?',
        'Which areas are available that allow dogs?',
    ):
        for memory in (False, True):
            decision = route(message, _bot(retrieval_enabled=True), memory=memory)
            assert decision.intent == 'knowledge' and decision.needs_retrieval, message


def test_space_questions_with_only_filler_words_stay_overview_questions():
    for message in (
        'Welche Bereiche gibt es?',
        'Welche Bereiche gibt es denn hier so? Danke!',
        'Hallo, welche Bereiche kannst du mir nennen?',
        'Welche Bereiche kannst du durchsuchen?',
        'Auf welche Bereiche kannst du zugreifen?',
        'Zu welchen Bereichen kannst du mir Auskunft geben?',
        'Welche Bereiche stehen mir aktuell zur Verfügung?',
        'Worauf hast du Zugriff',
        'Which spaces do you have access to?',
        'Which areas can you access right now?',
        'Which collections are available to me?',
    ):
        assert route(message, _bot(retrieval_enabled=True)).intent == 'conversational', message
        assert route(message, _bot(retrieval_enabled=True), memory=True).intent == 'overview', message


def test_new_patterns_stay_linear_on_long_input():
    import time

    from app.services.router import asks_about_space_contents

    for message in (
        'gibt es ' + 'x ' * 20_000, 'dokumente ' * 5_000, 'welche bereiche ' + 'denn ' * 20_000 + '?',
        'welche bereiche gibt es ' + 'denn ' * 20_000 + 'x', 'welche bereiche gibt es' + ' ' * 50_000 + 'x',
        'welche bereiche gibt es ' * 4_000, 'which spaces do you have' + ' , ' * 20_000 + 'x',
    ):
        start = time.perf_counter()
        route(message, _bot(retrieval_enabled=True), memory=True)
        asks_about_space_contents(message)
        assert time.perf_counter() - start < 1.0
