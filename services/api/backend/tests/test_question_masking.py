"""What may be stored of a question (app/services/question_masking.py)."""

import re
import time

import pytest

from app.services.question_masking import MASK, MAX_QUESTION_LENGTH, mask_question

# Each is put into a question; nothing of it may be left.
_PRIVATE = [
    # Phone numbers as Germans write them
    '0176 12345678', '0176-12345678', '0176/1234567', '0176.123.45.67', '(0176) 1234567', '01761234567',
    '+49 176 12345678', '+49 (0)176/1234-5678', '+49-(0)176-12 34 56 78', '0049 176 12 34 56 78', '0221 / 12 34 56',
    '089 – 12 34 – 0', '0800 4711', '0176\u200b1234567', '0176\u00a01234567', '\uff10\uff11\uff17\uff16 \uff11\uff12\uff13\uff14', '0 1 7 6 1 2 3',
    # Customer, contract and other numbers
    'KD-123456', 'VS123456', 'vs/12/34-56', 'A123456789', '2026-00471-B', '4711', '276098102345678', '12 345 678 901',
    # Dictated
    'null eins sieben sechs eins zwei drei', 'Null Eins Sieben Sechs', 'null-eins-sieben', 'fuenf zwo zwoelf',
    'null eins sieben sechs doppel drei vier Strich fünf acht', 'null 1 7 6 drei vier', 'null 1761 23 drei',
    'siebenundvierzig elf', 'vierhunderteinundsiebzig dreiundzwanzig', 'siebenhundertelftausenddreihundertzwölf',
    'siebenundvierzigtausendelf', 'zwölftausenddreiundvierzig', 'viertausendsiebenundzwanzig', 'zweitausendvier',
    'zwölfhundertdreiundvierzig', 'nulleinssiebensechs', '471, 823', '471,823', '221 strich 471', '471 minus 823', '471 nochmal 471', '47 strich 11',
    'zero one seven six double three four', 'Fünf sechs sieben acht',
    # Bank accounts
    'DE89 3704 0044 0532 0130 00', 'DE89370400440532013000', 'de89 3704 0044 0532 0130 00', 'DE 89 37 04 00 44 05 32 01 30 00',
    'GB29 NWBK 6016 1331 9268 19', 'FR14 2004 1010 0505 0001 3M02 606', 'AT61-1904-3002-3457-3201',
    # E-mail addresses, also dictated
    'max.muster@web.de', 'Max@Web.De', 'max+post@sub.web.co.uk', 'max @ web.de', 'max(at)web.de', 'max [at] web.de',
    'max punkt muster at web de', 'muster at web com', 'max.muster ät web de', 'max punkt muster et web punkt de',
    'max punkt muster at-Zeichen web punkt de', 'max punkt muster ät-zeichen web punkt de', 'max at zeichen web punkt de',
    'muster klammer affe web punkt de',
    'max punkt mustermann at t online de', 'max punkt mustermann at t online punkt de', 'max.mustermann at t online de',
    'max.mustermann at t online.de', 'mustermann at g mail punkt com', 'max ät stadt werke köln punkt de',
    'm' * 70 + ' at web punkt de', 'max.muster punkt x at web de',
    'max at web punkt de', 'max punkt muster ät web punkt de', 'max unterstrich muster ät web minus mail punkt de',
    # Dates
    '12.03.1985', '1.3.85', '12/03/1985', '1985-03-12', '12. 3. 1985', '12. März 1985', '12 März 85', '12. März', '12.3.',
    'zwölfter März neunzehnhundertfünfundachtzig', 'zwölfter dritter fünfundachtzig', 'March 12, 1985', '12th of March 1985',
    'einundzwanzigsten Mai', 'neunzehnhundertfünfundachtzig',
    # Addresses with a number, licence plates
    'Hauptstraße 12', 'Karl-Marx-Str. 5 a', 'Lindenallee 7', '50667', 'K-AB 1234', 'HH-X 42',
    'Hauptstraße zwölf', 'Hauptstraße einhundertzwölf a', 'Lindenallee siebenundvierzig', 'Hauptstraße 12-14',
    'k-ab 123', 'K-AB123', 'hh-x 42', 'K AB 123', 'HH X 42E',
]


@pytest.mark.parametrize('private', _PRIVATE)
@pytest.mark.parametrize('question', ['{}', 'Tarif, {}', '{} Tarif', 'Tarif {}, Hund', 'Tarif ({}) Hund?', 'tarif:{}!'])
def test_nothing_of_it_is_left(private, question):
    masked = mask_question(question.format(private))
    if question == '{}':
        assert masked is None
        return
    assert MASK in masked
    assert re.sub(r'\[…]|[^\w]|tarif|hund', '', masked) == ''


@pytest.mark.parametrize(('question', 'masked'), [
    # Short numbers are private only because of the word before them.
    ('Meine Kundennummer ist 471, was gilt?', 'meine kundennummer ist […], was gilt'),
    ('Kundennummer, das ist die 47 11', 'kundennummer, das ist die […]'),
    ('Kundennummer siebenundvierzig bitte', 'kundennummer […] bitte'),
    ('Kundennummer ist vier sieben eins und ich will kündigen', 'kundennummer ist […] und ich will kündigen'),
    ('KdNr. 12 im Tarif', 'kdnr. […] im tarif'),
    ('customer number four seven one please', 'customer number […] please'),
    ('Kunde 471 fragt', 'kunde […] fragt'),
    ('Kunde vierhunderteinundsiebzig fragt', 'kunde […] fragt'),
    ('Gibt es zum Vertrag siebenundvierzigtausendelf eine Aussteuerung?', 'gibt es zum vertrag […] eine aussteuerung'),
    ('Kennzeichen vom Auto ist k-ab 123', 'kennzeichen vom auto ist […]'),
    ('Wo finde ich die Rechnung, schicken Sie sie an max punkt mustermann at gmx de',
     'wo finde ich die rechnung, schicken sie sie an […]'),
    ('Bitte die Rechnung an max punkt mustermann at t online de schicken', 'bitte die rechnung an […] schicken'),
    ('PIN 12 vergessen', 'pin […] vergessen'),
    ('geboren 1985, welcher Tarif', 'geboren […], welcher tarif'),
    ('Jahrgang 85', 'jahrgang […]'),
    ('Schadennummer 2024 471', 'schadennummer […]'),
    # Several things in one question
    ('Max, 0176 1234567 oder max@web.de, KD-4711: was ist versichert?', 'max, […] oder […]: was ist versichert'),
])
def test_the_rest_of_the_question_stays(question, masked):
    assert mask_question(question) == masked


@pytest.mark.parametrize('question', [
    '§ 163 VVG Aussteuerungsgründe', 'Tarif 2024 OP-Schutz 80 Prozent', 'BGB 314 Absatz 2 Satz 1',
    'Vertrag kündigen nach 3 Jahren', 'welche Tarife gibt es für 2 Hunde', 'für einen Hund und eine Katze',
    'Wartezeit in den ersten drei Monaten', 'hat der Hund acht Wochen Wartezeit', 'Versicherung 2025 neu',
    '0,5 bis 1,5 Prozent', 'Tarifstand März 2024', 'Komforttarif500', 'Selbstbehalt 250 Euro', 'der Hund ist 12 Jahre alt',
    'look at this dog', 'um 12:30 Uhr', 'Selbstbehalt 80 und 100 Prozent', 'Tarife 2024 und 2025', 'Beitrag 123,45 Euro',
    'ist das ab 12 Jahren', 'Kunde seit drei Jahren', 'hundert Prozent Erstattung', 'auf dem Weg ein Unfall',
])
def test_what_makes_a_question_useful_stays(question):
    assert mask_question(question) == question.lower()


@pytest.mark.parametrize('question', [
    # Known limits, named in docs/adr/0013-such-statistik.md and, for names, in the admin dialog.
    'Max Mustermann fragt nach dem Tarif', 'Frau Dr. Schmidt aus Köln', 'Akte 471', 'der von 1985',
    'Mein Auto k ab 123 hatte einen Unfall',
])
def test_known_limits(question):
    assert mask_question(question) == question.lower()


def test_masked_first_and_cut_second():
    # Cut first, '0176 12' would be left, too short to be recognized as a number.
    assert mask_question('x' * (MAX_QUESTION_LENGTH - 8) + ' 0176 1234567') == 'x' * (MAX_QUESTION_LENGTH - 8) + ' […]'
    # Also where the mask itself is cut.
    assert mask_question('x' * (MAX_QUESTION_LENGTH - 2) + ' 0176 1234567') == 'x' * (MAX_QUESTION_LENGTH - 2) + ' ['
    assert len(mask_question('Wort ' * 400)) <= MAX_QUESTION_LENGTH


def test_the_same_question_counts_as_the_same():
    assert len({mask_question(q) for q in ('Was ist  versichert?', 'was ist versichert', ' Was ist Versichert ?! ')}) == 1


@pytest.mark.parametrize('piece', [
    'a.', 'a-', '1a.', 'null ', 'nr ', 'und', 'ein', 'a punkt ', 'zwei,', '1 ', '1.', 'x', '@', 'a@', 'straße', 'tel a b c ',
    'neunundneunzigte', '(', 'a at ', 'a at b ', 'at a.', 'a-b ', '471, ', 'tausend', 'weg zwei ', '[…]', 'de89 abcd ', 'mai ',
    # Several characters each once normalized: "a.m.", "キログラム", a phrase of 18.
    '\u33c2', '\u3316', '\ufdfa',
])
def test_a_crafted_question_takes_no_time(piece):
    _assert_fast((piece * 2000)[:2000])


@pytest.mark.parametrize('end', ['_', '_final.pdf', 'ß', '.x', ' ?'])
def test_a_word_that_is_almost_a_bank_account_takes_no_time(end):
    # No bank account because of its end: the pattern must not try every way to split it.
    _assert_fast('Datei DE12123456' + '1' * 1900 + end)
    _assert_fast('Datei ab12345678abcdef90' + '1a' * 900 + end)


def _assert_fast(question):
    started = time.perf_counter()
    mask_question(question)
    # Every other request of the process waits meanwhile. A few ms on a laptop.
    assert time.perf_counter() - started < 0.5
