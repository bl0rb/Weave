"""app/services/xml_document.py: worst-case runtime and size limits of the
XML/HTML content-export conversion. The conversion runs on the
single OCR worker; before the fix a few KB of spanning table cells or an
unterminated tag kept it busy for minutes."""

import time
from xml.etree import ElementTree

import pytest
from bs4 import BeautifulSoup

from app.services import ooxml, xml_document
from app.services.xml_document import html_fragment_to_markdown, xml_to_markdown


def _seconds(function, *args) -> float:
    start = time.perf_counter()
    function(*args)
    return time.perf_counter() - start


def _spanning_table(cells: int, rows: int) -> str:
    return (
        '<table><tr>' + f'<td colspan="50" rowspan="{rows}">x</td>' * cells + '</tr>'
        + '<tr></tr>' * (rows - 1) + '</table>'
    )


def test_wide_spanning_table_is_linear_up_to_the_slot_limit():
    # 40 x 50 columns x 100 rows = exactly _MAX_TABLE_SLOTS; about 6 s before.
    html = _spanning_table(40, 100)
    table = BeautifulSoup(html, 'html.parser').table
    assert len(xml_document._table_grid(table)) == 100
    assert _seconds(html_fragment_to_markdown, html) < 1


@pytest.mark.parametrize('html', [
    _spanning_table(41, 100),
    '<table><tr>' + '<td colspan="50"></td>' * 4001 + '</tr></table>',  # one row, refused while built
])
def test_table_beyond_the_slot_limit_is_refused(html):
    table = BeautifulSoup(html, 'html.parser').table
    with pytest.raises(ValueError, match='Tabelle zu groß'):
        xml_document._table_grid(table)


def test_spanning_table_records_keep_their_column_headers():
    html = (
        '<table><thead><tr><th>Name</th><th colspan="2">Wert</th><th>Hinweis</th></tr></thead>'
        '<tr><td rowspan="2">A</td><td>1</td><td>2</td><td>h</td></tr>'
        '<tr><td>3</td><td>4</td><td>i</td></tr></table>'
    )
    assert html_fragment_to_markdown(html) == (
        '**A**\n- **Wert:** 1\n- **Wert:** 2\n- **Hinweis:** h\n\n'
        '**A**\n- **Wert:** 3\n- **Wert:** 4\n- **Hinweis:** i'
    )


def test_unterminated_markup_is_detected_in_one_pass():
    unterminated = '<p ' * 700_000
    element = type('Element', (), {'text': unterminated})
    assert _seconds(xml_document._has_html, element) < 1
    assert not xml_document._has_html(element)
    element.text = unterminated + '>'
    assert xml_document._has_html(element)


def test_oversized_xml_is_refused_before_parsing():
    with pytest.raises(ValueError, match='Datei zu groß'):
        xml_to_markdown('<a>' + 'x' * xml_document._MAX_XML_CHARS + '</a>')


def test_long_namespace_uri_is_rejected():
    names = ''.join(f'<x:e{i}/>' for i in range(50))
    with pytest.raises(ValueError, match='namespace URI is longer'):
        xml_to_markdown(f'<r xmlns:x="{"u" * 257}">{names}</r>')
    assert xml_to_markdown(f'<r xmlns:x="{"u" * 256}"><x:e>Text</x:e></r>')


def test_long_namespace_uri_is_rejected_without_parsing_the_rest():
    text = '<r xmlns:x="' + 'u' * 500_000 + '">' + '<x:a x:b=""/>' * 100_000 + '</r>'
    start = time.perf_counter()
    with pytest.raises(ValueError):
        xml_to_markdown(text)
    assert time.perf_counter() - start < 5


def test_different_names_and_depth_are_bounded(monkeypatch):
    monkeypatch.setattr(ooxml, 'MAX_NAMES', 100)
    with pytest.raises(ValueError, match='different element and attribute names'):
        xml_to_markdown('<r>' + ''.join(f'<e{i} a{i}=""/>' for i in range(60)) + '</r>')
    with pytest.raises(ValueError, match='nested deeper'):
        xml_to_markdown('<a>' * 300 + '</a>' * 300)


def test_doctype_and_multibyte_text_across_chunks_are_read():
    words = 'Größe € 😀 ' * 5_000
    body = xml_to_markdown(
        f'<?xml version="1.0" encoding="ISO-8859-1"?><!DOCTYPE r [<!ENTITY x "Wert">]><r><a>&x;</a><b>{words}</b></r>'
    )
    assert 'Wert' in body and words.strip() in body


@pytest.mark.parametrize('declaration, content', [
    ('<!ATTLIST a b CDATA "{long}">', '<a/>'),
    ('<!ENTITY e "{long}">', '<a>&e;</a>'),
])
def test_dtd_cannot_multiply_the_text(monkeypatch, declaration, content):
    monkeypatch.setattr(xml_document, '_MAX_XML_CHARS', 20_000)
    text = f'<!DOCTYPE r [{declaration.format(long="x" * 5_000)}]><r>{{}}</r>'
    assert 'xxx' in xml_to_markdown(text.format(content * 2))
    with pytest.raises(ValueError, match='Inhalt zu groß'):
        xml_to_markdown(text.format(content * 10))


@pytest.mark.parametrize('token', ['<!--{}-->', '<a b="{}"/>', '<?pi {}?>'])
def test_a_long_token_is_parsed_in_linear_time(token):
    text = '<r>' + token.format('x' * 15_000_000) + '<c>Text</c></r>'
    start = time.process_time()
    assert 'Text' in xml_to_markdown(text)
    assert time.process_time() - start < 1.5


def test_limits_apply_at_once_behind_a_long_token():
    comment = '<!--' + 'x' * 5_000_000 + '-->'
    start = time.process_time()
    with pytest.raises(ValueError, match='namespace URI is longer'):
        xml_to_markdown('<r>' + comment + '<n xmlns:x="' + 'u' * 500_000 + '">' + '<x:a x:b=""/>' * 300_000 + '</n></r>')
    with pytest.raises(ValueError, match='nested deeper'):
        xml_to_markdown('<r>' + comment + '<a>' * 1_500_000)
    assert time.process_time() - start < 5


@pytest.mark.parametrize('text', ['<r>', '<r><a></r>', '<r>&x;</r>', '<!DOCTYPE r SYSTEM "r.dtd"><r>&x;</r>', 'x'])
def test_malformed_xml_is_a_parse_error(text):
    with pytest.raises(ElementTree.ParseError):
        xml_to_markdown(text)


def test_a_reset_default_namespace_is_read():
    text = '<Export xmlns="urn:acme:export"><Artikel xmlns=""><Name>Schraube</Name></Artikel></Export>'
    assert 'Schraube' in xml_to_markdown(text)


def test_malformed_links_do_not_fail_the_document():
    markdown = html_fragment_to_markdown(
        '<p><a href="http://[server]/x">Server</a> <img src="http://[server]/a.png"> <a href="https://example.com/">Gut</a></p>'
    )
    assert markdown == 'Server [Gut](https://example.com/)'
