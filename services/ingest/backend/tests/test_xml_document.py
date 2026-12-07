"""app/services/xml_document.py: worst-case runtime and size limits of the
XML/HTML content-export conversion. The conversion runs on the
single OCR worker; before the fix a few KB of spanning table cells or an
unterminated tag kept it busy for minutes."""

import time

import pytest
from bs4 import BeautifulSoup

from app.services import xml_document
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
