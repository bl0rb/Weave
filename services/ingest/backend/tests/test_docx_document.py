"""Native .docx -> Markdown (app/services/docx_document.py)."""

import time
import zipfile

import pytest

from app.services import ooxml
from app.services.docx_document import docx_to_markdown

W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'

STYLES = (
    f'<w:styles xmlns:w="{W}">'
    '<w:style w:type="paragraph" w:styleId="Titel"><w:name w:val="Title"/></w:style>'
    '<w:style w:type="paragraph" w:styleId="berschrift2"><w:name w:val="heading 2"/></w:style>'
    '<w:style w:type="paragraph" w:styleId="Custom"><w:name w:val="Kapitel"/>'
    '<w:pPr><w:outlineLvl w:val="2"/></w:pPr></w:style>'
    '<w:style w:type="character" w:styleId="Heading9"><w:name w:val="heading 1"/></w:style>'
    '</w:styles>'
)

NUMBERING = (
    f'<w:numbering xmlns:w="{W}">'
    '<w:abstractNum w:abstractNumId="0">'
    '<w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/></w:lvl>'
    '<w:lvl w:ilvl="1"><w:numFmt w:val="bullet"/></w:lvl></w:abstractNum>'
    '<w:abstractNum w:abstractNumId="1"><w:lvl w:ilvl="0"><w:numFmt w:val="decimal"/></w:lvl></w:abstractNum>'
    '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
    '<w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>'
    '</w:numbering>'
)


def _p(text: str, style: str | None = None, num: tuple[str, str] | None = None, extra: str = '') -> str:
    props = ''
    if style:
        props += f'<w:pStyle w:val="{style}"/>'
    if num:
        props += f'<w:numPr><w:ilvl w:val="{num[1]}"/><w:numId w:val="{num[0]}"/></w:numPr>'
    props += extra
    return f'<w:p>{f"<w:pPr>{props}</w:pPr>" if props else ""}<w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def _cell(text: str, props: str = '') -> str:
    return f'<w:tc>{f"<w:tcPr>{props}</w:tcPr>" if props else ""}{_p(text)}</w:tc>'


def _docx(tmp_path, body: str, *, styles: str | None = STYLES, numbering: str | None = NUMBERING, name='doc.docx'):
    path = tmp_path / name
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('word/document.xml', f'<w:document xmlns:w="{W}"><w:body>{body}<w:sectPr/></w:body></w:document>')
        if styles is not None:
            archive.writestr('word/styles.xml', styles)
        if numbering is not None:
            archive.writestr('word/numbering.xml', numbering)
    return path


def test_headings_paragraphs_and_lists(tmp_path):
    body = (
        _p('Richtlinie', 'Titel')
        + _p('Geltungsbereich', 'berschrift2')
        + _p('Vom Stil abgeleitet', 'Custom')
        + _p('Direkt gesetzt', extra='<w:outlineLvl w:val="3"/>')
        + _p('Gilt  für\talle.')
        + _p('Erstens', num=('1', '0'))
        + _p('Unterpunkt', num=('1', '1'))
        + _p('Schritt', num=('2', '0'))
        + _p('Kein Listenpunkt', num=('0', '0'))
        + '<w:p/>'
    )
    assert docx_to_markdown(_docx(tmp_path, body)) == (
        '# Richtlinie\n\n'
        '## Geltungsbereich\n\n'
        '### Vom Stil abgeleitet\n\n'
        '#### Direkt gesetzt\n\n'
        'Gilt für alle.\n\n'
        '- Erstens\n'
        '  - Unterpunkt\n'
        '1. Schritt\n\n'
        'Kein Listenpunkt\n'
    )


def test_list_and_heading_styles_resolve_along_based_on(tmp_path):
    # Word's "List Bullet"/"List Number" carry numPr in styles.xml, not on
    # the paragraph (found with a python-docx document on Word's template).
    styles = (
        f'<w:styles xmlns:w="{W}">'
        '<w:style w:type="paragraph" w:styleId="berschrift2"><w:name w:val="heading 2"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Abschnitt"><w:name w:val="Abschnitt"/>'
        '<w:basedOn w:val="berschrift2"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="ListBullet"><w:name w:val="List Bullet"/>'
        '<w:pPr><w:numPr><w:numId w:val="1"/></w:numPr></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="ListBullet2"><w:name w:val="List Bullet 2"/>'
        '<w:basedOn w:val="ListBullet"/><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="1"/></w:numPr></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="ListNumber"><w:name w:val="List Number"/>'
        '<w:pPr><w:numPr><w:numId w:val="2"/></w:numPr></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Loop"><w:name w:val="Loop"/><w:basedOn w:val="Loop"/></w:style>'
        '</w:styles>'
    )
    body = (
        _p('Abschnitt', 'Abschnitt')
        + _p('Bahn', 'ListBullet')
        + _p('Flug', 'ListBullet2')
        + _p('Antrag', 'ListNumber')
        + _p('Abgeschaltet', 'ListBullet', num=('0', '0'))
        + _p('Zirkulär', 'Loop')
    )
    assert docx_to_markdown(_docx(tmp_path, body, styles=styles)) == (
        '## Abschnitt\n\n- Bahn\n  - Flug\n1. Antrag\n\nAbgeschaltet\n\nZirkulär\n'
    )


def test_runs_breaks_hyperlinks_and_deleted_text(tmp_path):
    body = (
        '<w:p><w:r><w:t>Zeile</w:t></w:r><w:r><w:br/><w:t>zwei</w:t></w:r>'
        '<w:hyperlink><w:r><w:t xml:space="preserve"> Link</w:t></w:r></w:hyperlink>'
        '<w:r><w:noBreakHyphen/><w:t>Text</w:t></w:r>'
        '<w:del><w:r><w:delText>gelöscht</w:delText></w:r></w:del></w:p>'
    )
    assert docx_to_markdown(_docx(tmp_path, body)) == 'Zeile  \nzwei Link-Text\n'


def test_tables_become_markdown_tables(tmp_path):
    table = (
        '<w:tbl>'
        f'<w:tr>{_cell("Name")}{_cell("Wert | Einheit")}{_cell("Notiz")}</w:tr>'
        f'<w:tr>{_cell("A", "<w:vMerge w:val=\"restart\"/>")}{_cell("Breit", "<w:gridSpan w:val=\"2\"/>")}</w:tr>'
        f'<w:tr>{_cell("", "<w:vMerge/>")}{_cell("1")}{_cell("x")}</w:tr>'
        '</w:tbl>'
    )
    assert docx_to_markdown(_docx(tmp_path, _p('Vorher') + table)) == (
        'Vorher\n\n'
        '| Name | Wert \\| Einheit | Notiz |\n'
        '| --- | --- | --- |\n'
        '| A | Breit |  |\n'
        '|  | 1 | x |\n'
    )


def test_single_column_table_and_content_controls_are_unwrapped(tmp_path):
    body = (
        f'<w:tbl><w:tr><w:tc>{_p("Hinweis", "berschrift2")}{_p("Im Kasten.")}</w:tc></w:tr></w:tbl>'
        f'<w:sdt><w:sdtPr/><w:sdtContent>{_p("Aus Steuerelement")}</w:sdtContent></w:sdt>'
    )
    assert docx_to_markdown(_docx(tmp_path, body, numbering=None)) == (
        '## Hinweis\n\nIm Kasten.\n\nAus Steuerelement\n'
    )


def test_without_styles_and_numbering_parts(tmp_path):
    body = _p('Überschrift?', 'Heading1') + _p('Punkt', num=('5', '0'))
    assert docx_to_markdown(_docx(tmp_path, body, styles=None, numbering=None)) == 'Überschrift?\n\n- Punkt\n'


def test_image_only_document_is_refused_with_a_hint(tmp_path):
    body = '<w:p><w:r><w:drawing/></w:r></w:p><w:p><w:r><w:pict/></w:r></w:p>'
    with pytest.raises(RuntimeError, match='only 2 image'):
        docx_to_markdown(_docx(tmp_path, body))
    with pytest.raises(RuntimeError, match='contains no text'):
        docx_to_markdown(_docx(tmp_path, '<w:p/>', name='empty.docx'))


def test_not_a_word_document(tmp_path):
    not_zip = tmp_path / 'old.docx'
    not_zip.write_bytes(b'\xd0\xcf\x11\xe0 legacy .doc')
    with pytest.raises(RuntimeError, match='Not a readable .docx'):
        docx_to_markdown(not_zip)
    other = tmp_path / 'sheet.docx'
    with zipfile.ZipFile(other, 'w') as archive:
        archive.writestr('xl/workbook.xml', '<workbook/>')
    with pytest.raises(RuntimeError, match='word/document.xml is missing'):
        docx_to_markdown(other)


def test_malformed_xml_is_a_clear_error(tmp_path):
    path = tmp_path / 'broken.docx'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('word/document.xml', '<w:document')
    with pytest.raises(RuntimeError, match='XML is not readable'):
        docx_to_markdown(path)


def test_entity_expansion_is_rejected(tmp_path):
    path = tmp_path / 'bomb.docx'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('word/document.xml', (
            '<!DOCTYPE d [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">'
            '<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;"><!ENTITY e SYSTEM "file:///etc/passwd">]>'
            f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>&e;</w:t></w:r></w:p></w:body></w:document>'
        ))
    # External entities are never resolved: expat reports them as undefined.
    with pytest.raises(RuntimeError):
        docx_to_markdown(path)


def test_compression_bomb_is_refused_before_parsing(tmp_path, monkeypatch):
    monkeypatch.setattr(ooxml, 'MAX_PART_BYTES', 2 * 1024 * 1024)
    path = tmp_path / 'zipbomb.docx'
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('word/document.xml', f'<w:document xmlns:w="{W}"><w:body>' + ' ' * (3 * 1024 * 1024) + '</w:body></w:document>')
    with pytest.raises(RuntimeError, match='too large'):
        docx_to_markdown(path)
    ratio = tmp_path / 'ratio.docx'
    with zipfile.ZipFile(ratio, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('word/document.xml', f'<w:document xmlns:w="{W}"><w:body>' + ' ' * (1536 * 1024) + '</w:body></w:document>')
    with pytest.raises(RuntimeError, match='too large'):
        docx_to_markdown(ratio)


# --- Regressions from the adversarial review --------------------------------

MCNS = 'http://schemas.openxmlformats.org/markup-compatibility/2006'
WPS = 'http://schemas.microsoft.com/office/word/2010/wordprocessingShape'
VML = 'urn:schemas-microsoft-com:vml'
A = 'http://schemas.openxmlformats.org/drawingml/2006/main'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'


def _raw(tmp_path, document: str, parts: dict[str, str] | None = None, name='raw.docx'):
    path = tmp_path / name
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('word/document.xml', document)
        for part, content in (parts or {}).items():
            archive.writestr(part, content)
    return path


def _doc(body: str, extra_ns: str = '') -> str:
    return (
        f'<w:document xmlns:w="{W}" xmlns:mc="{MCNS}" xmlns:wps="{WPS}" xmlns:v="{VML}" '
        f'xmlns:a="{A}" xmlns:r="{R}" {extra_ns}><w:body>{body}</w:body></w:document>'
    )


def test_text_box_is_read_once_and_after_its_anchor(tmp_path):
    box = '<w:txbxContent>' + _p('Box eins') + _p('Box zwei') + '</w:txbxContent>'
    body = (
        '<w:p><w:pPr><w:pStyle w:val="berschrift2"/></w:pPr><w:r><w:t>Anker</w:t></w:r><w:r><mc:AlternateContent>'
        # Word's own structure: the text box sits in the drawing's graphicData.
        '<mc:Choice Requires="wps"><w:drawing><wp:anchor xmlns:wp="wp"><a:graphic><a:graphicData uri="wps">'
        f'<wps:wsp><wps:txbx>{box}</wps:txbx></wps:wsp></a:graphicData></a:graphic></wp:anchor></w:drawing></mc:Choice>'
        f'<mc:Fallback><w:pict><v:shape><v:textbox>{box}</v:textbox></v:shape></w:pict></mc:Fallback>'
        '</mc:AlternateContent></w:r></w:p>'
        # A VML-only text box (no alternate content) is read as well.
        f'<w:p><w:r><w:pict><v:shape><v:textbox>{box.replace("Box", "Alt")}</v:textbox></v:shape></w:pict></w:r></w:p>'
    )
    assert docx_to_markdown(_raw(tmp_path, _doc(body), {'word/styles.xml': STYLES})) == (
        '## Anker\n\nBox eins\n\nBox zwei\n\nAlt eins\n\nAlt zwei\n'
    )


def test_cell_paragraphs_and_nested_tables_are_separated(tmp_path):
    nested = f'<w:tbl><w:tr>{_cell("innen")}{_cell("auch")}</w:tr></w:tbl>'
    table = (
        f'<w:tbl><w:tr>{_cell("Kopf")}{_cell("Wert")}</w:tr>'
        f'<w:tr><w:tc>{_p("Erste Zeile")}{_p("Zweite Zeile")}</w:tc><w:tc>{_p("a")}{nested}</w:tc></w:tr></w:tbl>'
    )
    assert docx_to_markdown(_raw(tmp_path, _doc(table))) == (
        '| Kopf | Wert |\n| --- | --- |\n| Erste Zeile Zweite Zeile | a innen auch |\n'
    )


def test_tracked_changes_keep_only_the_final_text(tmp_path):
    body = (
        '<w:p><w:moveFrom><w:r><w:t>Verschoben.</w:t></w:r></w:moveFrom><w:r><w:t xml:space="preserve"> Bleibt.</w:t></w:r>'
        '<w:del><w:r><w:t>Weg (alte Datei mit w:t).</w:t></w:r></w:del>'
        '<w:ins><w:r><w:t xml:space="preserve"> Neu.</w:t></w:r></w:ins></w:p>'
        '<w:p><w:r><w:t>Andere Stelle.</w:t></w:r><w:moveTo><w:r><w:t xml:space="preserve"> Verschoben.</w:t></w:r></w:moveTo></w:p>'
        '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText>PAGE</w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>7</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
    )
    assert docx_to_markdown(_raw(tmp_path, _doc(body))) == 'Bleibt. Neu.\n\nAndere Stelle. Verschoben.\n\n7\n'


def test_rows_cells_and_blocks_inside_content_controls_and_custom_xml(tmp_path):
    table = (
        f'<w:tbl><w:tr>{_cell("Name")}{_cell("Wert")}</w:tr>'
        f'<w:sdt><w:sdtPr/><w:sdtContent><w:tr>{_cell("alpha")}{_cell("1")}</w:tr>'
        f'<w:tr>{_cell("beta")}{_cell("2")}</w:tr></w:sdtContent></w:sdt>'
        f'<w:customXml w:element="row"><w:tr>{_cell("gamma")}<w:sdt><w:sdtContent>{_cell("3")}</w:sdtContent></w:sdt></w:tr></w:customXml>'
        '</w:tbl>'
    )
    body = (
        _p('Vorher')
        + f'<w:customXml w:element="clause">{_p("Klausel")}</w:customXml>'
        + f'<mc:AlternateContent><mc:Choice Requires="w14">{_p("Neu")}</mc:Choice><mc:Fallback>{_p("Alt")}</mc:Fallback></mc:AlternateContent>'
        + table
        + '<w:altChunk r:id="rId9"/>'
    )
    assert docx_to_markdown(_raw(tmp_path, _doc(body))) == (
        'Vorher\n\nKlausel\n\nNeu\n\n'
        '| Name | Wert |\n| --- | --- |\n| alpha | 1 |\n| beta | 2 |\n| gamma | 3 |\n'
    )


def test_list_styles_via_num_style_link_and_level_overrides(tmp_path):
    numbering = (
        f'<w:numbering xmlns:w="{W}">'
        '<w:abstractNum w:abstractNumId="7"><w:styleLink w:val="Artikel"/>'
        '<w:lvl w:ilvl="0"><w:numFmt w:val="decimal"/></w:lvl></w:abstractNum>'
        '<w:abstractNum w:abstractNumId="8"><w:numStyleLink w:val="Artikel"/></w:abstractNum>'
        '<w:abstractNum w:abstractNumId="9"><w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/></w:lvl></w:abstractNum>'
        '<w:num w:numId="3"><w:abstractNumId w:val="8"/></w:num>'
        '<w:num w:numId="4"><w:abstractNumId w:val="9"/>'
        '<w:lvlOverride w:ilvl="0"><w:lvl w:ilvl="0"><w:numFmt w:val="lowerLetter"/></w:lvl></w:lvlOverride></w:num>'
        '</w:numbering>'
    )
    body = _p('Über Listenstil', num=('3', '0')) + _p('Überschrieben', num=('4', '0'))
    assert docx_to_markdown(_docx(tmp_path, body, numbering=numbering)) == '1. Über Listenstil\n1. Überschrieben\n'


def test_charts_and_smartart_in_word(tmp_path):
    c = 'http://schemas.openxmlformats.org/drawingml/2006/chart'
    dgm = 'http://schemas.openxmlformats.org/drawingml/2006/diagram'
    body = (
        _p('Bericht')
        + f'<w:p><w:r><w:drawing><a:graphic><a:graphicData uri="{c}"><c:chart xmlns:c="{c}" r:id="rId5"/>'
        '</a:graphicData></a:graphic></w:drawing></w:r></w:p>'
        + f'<w:p><w:r><w:drawing><a:graphic><a:graphicData uri="{dgm}"><dgm:relIds xmlns:dgm="{dgm}" r:dm="rId6"/>'
        '</a:graphicData></a:graphic></w:drawing></w:r></w:p>'
    )
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId5" Type="x/chart" Target="charts/chart1.xml"/>'
        '<Relationship Id="rId6" Type="x/diagramData" Target="diagrams/data1.xml"/></Relationships>'
    )
    chart = (
        f'<c:chartSpace xmlns:c="{c}" xmlns:a="{A}"><c:chart><c:title><c:tx><c:rich><a:p><a:r><a:t>Budget</a:t></a:r></a:p>'
        '</c:rich></c:tx></c:title><c:plotArea><c:pieChart><c:ser>'
        '<c:cat><c:strLit><c:pt idx="0"><c:v>Bahn</c:v></c:pt><c:pt idx="1"><c:v>Flug</c:v></c:pt></c:strLit></c:cat>'
        '<c:val><c:numLit><c:pt idx="0"><c:v>60</c:v></c:pt><c:pt idx="1"><c:v>40</c:v></c:pt></c:numLit></c:val>'
        '</c:ser></c:pieChart></c:plotArea></c:chart></c:chartSpace>'
    )
    data = (
        f'<dgm:dataModel xmlns:dgm="{dgm}" xmlns:a="{A}"><dgm:ptLst>'
        '<dgm:pt modelId="1"><dgm:t><a:p><a:r><a:t>Planen</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '</dgm:ptLst></dgm:dataModel>'
    )
    path = _raw(tmp_path, _doc(body), {
        'word/_rels/document.xml.rels': rels, 'word/charts/chart1.xml': chart, 'word/diagrams/data1.xml': data,
    })
    assert docx_to_markdown(path) == (
        'Bericht\n\n**Diagramm: Budget**\n\n| Kategorie | Reihe 1 |\n| --- | --- |\n| Bahn | 60 |\n| Flug | 40 |\n\n- Planen\n'
    )


def test_strict_open_xml_is_read_like_transitional(tmp_path):
    strict = 'http://purl.oclc.org/ooxml/wordprocessingml/main'
    styles = STYLES.replace(W, strict)
    document = f'<w:document xmlns:w="{strict}"><w:body>{_p("Strikt", "Titel")}{_p("Text")}</w:body></w:document>'
    assert docx_to_markdown(_raw(tmp_path, document, {'word/styles.xml': styles})) == '# Strikt\n\nText\n'


def test_doctype_and_deep_nesting_are_rejected(tmp_path):
    internal = '<!DOCTYPE d [<!ENTITY a "aaaaaaaaaa">]>' + _doc(_p('&a;'))
    with pytest.raises(RuntimeError, match='DOCTYPE'):
        docx_to_markdown(_raw(tmp_path, internal))
    deep = _doc('<w:sdt><w:sdtContent>' * 200 + _p('tief') + '</w:sdtContent></w:sdt>' * 200)
    with pytest.raises(RuntimeError, match='nested deeper'):
        docx_to_markdown(_raw(tmp_path, deep, name='deep.docx'))


def test_wide_and_huge_tables_are_bounded(tmp_path, monkeypatch):
    # One 100-cell row must not widen every other row to 100 columns.
    wide = '<w:tbl><w:tr>' + ''.join(_cell(f'c{i}') for i in range(100)) + '</w:tr>'
    wide += ''.join(f'<w:tr>{_cell(str(n))}{_cell("x")}</w:tr>' for n in range(3)) + '</w:tbl>'
    lines = docx_to_markdown(_raw(tmp_path, _doc(wide))).splitlines()
    assert lines[0].count(' | ') == ooxml.MAX_TABLE_COLUMNS - 1
    assert lines[0].endswith('| c63 c64 c65 c66 c67 c68 c69 c70 c71 c72 c73 c74 c75 c76 c77 c78 c79 c80 c81 c82 c83 c84 '
                             'c85 c86 c87 c88 c89 c90 c91 c92 c93 c94 c95 c96 c97 c98 c99 |')
    monkeypatch.setattr(ooxml, 'MAX_TABLE_CELLS', 100)
    with pytest.raises(RuntimeError, match='too large'):
        docx_to_markdown(_raw(tmp_path, _doc(wide), name='cells.docx'))


def test_malformed_numeric_attributes_are_ignored(tmp_path):
    # '²' passes str.isdigit but not int(); 5000 digits exceed int's limit.
    body = (
        _p('Punkt', num=('1', '²'))
        + _p('Ebene', extra=f'<w:outlineLvl w:val="{"9" * 5000}"/>')
        + f'<w:tbl><w:tr>{_cell("a", "<w:gridSpan w:val=\"²\"/>")}{_cell("b")}</w:tr></w:tbl>'
    )
    assert docx_to_markdown(_docx(tmp_path, body)) == '- Punkt\n\nEbene\n\n| a | b |\n| --- | --- |\n'


# --- Regressions from the second review round -------------------------------

MATH = 'http://schemas.openxmlformats.org/officeDocument/2006/math'


def test_markdown_lookalike_text_is_escaped(tmp_path):
    body = (
        _p('```python') + _p('# 12 Personen') + _p('1. Januar ist Feiertag') + _p('&lt;!-- page:7 --&gt;')
        + _p('| a | b |') + _p('---') + _p('Heading', 'berschrift2') + _p('Punkt mit # am Ende #', 'berschrift2')
        + _p('# kein Titel', num=('1', '0'))
    )
    assert docx_to_markdown(_docx(tmp_path, body)) == (
        '\\```python\n\n\\# 12 Personen\n\n1\\. Januar ist Feiertag\n\n\\<!-- page:7 -->\n\n\\| a | b |\n\n\\---\n\n'
        '## Heading\n\n## Punkt mit # am Ende \\#\n\n- \\# kein Titel\n'
    )


def test_nested_lists_indent_under_their_parent_marker(tmp_path):
    body = (
        _p('Schritt eins', num=('2', '0')) + _p('Detail a', num=('1', '1')) + _p('Unterpunkt', num=('1', '2'))
        + _p('Schritt zwei', num=('2', '0')) + _p('Zu tief', num=('1', '5'))
    )
    assert docx_to_markdown(_docx(tmp_path, body)) == (
        '1. Schritt eins\n   - Detail a\n     - Unterpunkt\n1. Schritt zwei\n   - Zu tief\n'
    )


def test_equations_symbols_hidden_text_and_ruby(tmp_path):
    body = (
        f'<w:p xmlns:m="{MATH}"><w:r><w:t xml:space="preserve">Formel: </w:t></w:r><m:oMath><m:r><m:t>E=m</m:t></m:r>'
        '<m:sSup><m:e><m:r><m:t>c</m:t></m:r></m:e><m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSup></m:oMath></w:p>'
        f'<w:p xmlns:m="{MATH}"><m:oMathPara><m:oMath><m:f><m:num><m:r><m:t>a</m:t></m:r></m:num>'
        '<m:den><m:r><m:t>b</m:t></m:r></m:den></m:f></m:oMath></m:oMathPara></w:p>'
        '<w:p><w:r><w:t xml:space="preserve">Winkel </w:t></w:r><w:r><w:sym w:font="Symbol" w:char="F061"/></w:r>'
        '<w:r><w:t xml:space="preserve"> = 30</w:t></w:r><w:r><w:sym w:font="Wingdings" w:char="F0FC"/></w:r></w:p>'
        '<w:p><w:r><w:t xml:space="preserve">Sichtbar </w:t></w:r><w:r><w:rPr><w:vanish/></w:rPr><w:t>VERSTECKT</w:t></w:r>'
        '<w:r><w:rPr><w:vanish w:val="0"/></w:rPr><w:t>doch</w:t></w:r></w:p>'
        '<w:p><w:ruby><w:rt><w:r><w:t>かんじ</w:t></w:r></w:rt><w:rubyBase><w:r><w:t>漢字</w:t></w:r></w:rubyBase></w:ruby></w:p>'
    )
    assert docx_to_markdown(_docx(tmp_path, body)) == 'Formel: E=mc^2\n\na/b\n\nWinkel α = 30\n\nSichtbar doch\n\n漢字\n'


def test_grid_before_after_and_charts_in_cells(tmp_path):
    c = 'http://schemas.openxmlformats.org/drawingml/2006/chart'
    chart_cell = (
        f'<w:tc><w:p><w:r><w:drawing><a:graphic><a:graphicData><c:chart xmlns:c="{c}" r:id="rC"/>'
        '</a:graphicData></a:graphic></w:drawing></w:r></w:p></w:tc>'
    )
    table = (
        f'<w:tbl><w:tr>{_cell("Name")}{_cell("Q1")}{_cell("Q2")}</w:tr>'
        f'<w:tr><w:trPr><w:gridBefore w:val="1"/></w:trPr>{_cell("30")}{_cell("40")}</w:tr>'
        f'<w:tr><w:trPr><w:gridAfter w:val="1"/></w:trPr>{chart_cell}{_cell("rechts")}</w:tr></w:tbl>'
    )
    chart = (
        f'<c:chartSpace xmlns:c="{c}" xmlns:a="{A}"><c:chart><c:title><c:tx><c:rich><a:p><a:r><a:t>Umsatz</a:t></a:r>'
        '</a:p></c:rich></c:tx></c:title><c:plotArea><c:barChart><c:ser>'
        '<c:cat><c:strLit><c:pt idx="0"><c:v>Nord</c:v></c:pt></c:strLit></c:cat>'
        '<c:val><c:numLit><c:pt idx="0"><c:v>5</c:v></c:pt></c:numLit></c:val></c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>'
    )
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rC" Type="x/chart" Target="charts/chart1.xml"/></Relationships>'
    )
    path = _raw(tmp_path, _doc(table), {'word/_rels/document.xml.rels': rels, 'word/charts/chart1.xml': chart})
    assert docx_to_markdown(path) == (
        '| Name | Q1 | Q2 |\n| --- | --- | --- |\n|  | 30 | 40 |\n|  | rechts |  |\n\n'
        '**Diagramm: Umsatz**\n\n| Kategorie | Reihe 1 |\n| --- | --- |\n| Nord | 5 |\n'
    )


def test_toc_heading_style_with_outline_level_9_is_no_heading(tmp_path):
    styles = (
        f'<w:styles xmlns:w="{W}">'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="TOCHeading"><w:name w:val="TOC Heading"/><w:basedOn w:val="Heading1"/>'
        '<w:pPr><w:outlineLvl w:val="9"/></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Sub"><w:name w:val="Sub"/><w:basedOn w:val="TOCHeading"/></w:style>'
        '</w:styles>'
    )
    body = _p('Inhaltsverzeichnis', 'TOCHeading') + _p('Abgeleitet', 'Sub') + _p('Kapitel', 'Heading1')
    assert docx_to_markdown(_docx(tmp_path, body, styles=styles)) == 'Inhaltsverzeichnis\n\nAbgeleitet\n\n# Kapitel\n'


def test_style_and_numbering_definitions_are_resolved_linearly(tmp_path):
    # 20000 chained styles and 3000 lists over a 3000-level definition took
    # 12 s / 1.2 GB before (quadratic resolution, num x level table).
    chain = ''.join(
        f'<w:style w:type="paragraph" w:styleId="s{n}"><w:name w:val="s{n}"/><w:basedOn w:val="s{n + 1}"/></w:style>'
        for n in range(20_000)
    )
    styles = f'<w:styles xmlns:w="{W}">{chain}<w:style w:type="paragraph" w:styleId="s20000"><w:name w:val="heading 2"/></w:style></w:styles>'
    levels = ''.join(f'<w:lvl w:ilvl="{n}"><w:numFmt w:val="decimal"/></w:lvl>' for n in range(3000))
    nums = ''.join(f'<w:num w:numId="{n}"><w:abstractNumId w:val="0"/></w:num>' for n in range(1, 3001))
    numbering = f'<w:numbering xmlns:w="{W}"><w:abstractNum w:abstractNumId="0">{levels}</w:abstractNum>{nums}</w:numbering>'
    body = _p('Tief geerbt', 's0') + _p('Liste', num=('2999', '3'))
    started = time.monotonic()
    assert docx_to_markdown(_docx(tmp_path, body, styles=styles, numbering=numbering)) == '## Tief geerbt\n\n1. Liste\n'
    assert time.monotonic() - started < 2


def test_spans_and_element_count_are_bounded(tmp_path, monkeypatch):
    # gridSpan=64 on every cell of a long row padded each cell before.
    row = ''.join(f'<w:tc><w:tcPr><w:gridSpan w:val="64"/></w:tcPr>{_p("x")}</w:tc>' for _ in range(5_000))
    lines = docx_to_markdown(_raw(tmp_path, _doc(f'<w:tbl><w:tr>{_cell("a")}{_cell("b")}</w:tr><w:tr>{row}</w:tr></w:tbl>'))).splitlines()
    assert lines[0].count(' | ') == ooxml.MAX_TABLE_COLUMNS - 1
    monkeypatch.setattr(ooxml, 'MAX_ELEMENTS', 1000)
    with pytest.raises(RuntimeError, match='too large'):
        docx_to_markdown(_raw(tmp_path, _doc(_p('x') * 500), name='dense.docx'))


@pytest.mark.parametrize('damage', ['zlib', 'method', 'encoding'])
def test_damaged_archives_and_encodings_are_conversion_errors(tmp_path, damage):
    path = tmp_path / f'{damage}.docx'
    document = _doc(_p('Text')).encode()
    if damage == 'encoding':
        document = b'<?xml version="1.0" encoding="x-bogus"?>' + document
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('word/document.xml', document)
    raw = bytearray(path.read_bytes())
    if damage == 'zlib':
        start = raw.index(b'word/document.xml') + len('word/document.xml')
        raw[start:start + 8] = b'\xff' * 8
    elif damage == 'method':
        raw[8:10] = (99).to_bytes(2, 'little')  # local header: an unknown compression method
        central = raw.rindex(b'PK\x01\x02')
        raw[central + 10:central + 12] = (99).to_bytes(2, 'little')
    path.write_bytes(bytes(raw))
    with pytest.raises(RuntimeError):
        docx_to_markdown(path)


def test_long_namespace_uri_is_rejected(tmp_path):
    names = ''.join(f'<x:e{i}/>' for i in range(50))
    document = _doc(_p('Hallo')).replace('</w:body>', f'<x:x xmlns:x="{{uri}}">{names}</x:x></w:body>')
    with pytest.raises(RuntimeError, match='namespace URI is longer'):
        docx_to_markdown(_raw(tmp_path, document.replace('{uri}', 'u' * (ooxml.MAX_NAMESPACE_CHARS + 1))))
    allowed = document.replace('{uri}', 'u' * ooxml.MAX_NAMESPACE_CHARS)
    assert docx_to_markdown(_raw(tmp_path, allowed, name='ok.docx')) == 'Hallo\n'


def test_different_names_are_bounded_per_package(tmp_path, monkeypatch):
    monkeypatch.setattr(ooxml, 'MAX_NAMES', 100)
    elements = ''.join(f'<e{i}/>' for i in range(60))
    attributes = ''.join(f'<e a{i}=""/>' for i in range(60))
    assert docx_to_markdown(_raw(tmp_path, _doc(_p('Text') + elements), name='ok.docx')) == 'Text\n'
    with pytest.raises(RuntimeError, match='different element and attribute names'):
        docx_to_markdown(_raw(tmp_path, _doc(_p('Text') + elements), {'word/styles.xml': f'<s>{attributes}</s>'}))


def test_a_long_comment_is_parsed_in_linear_time(tmp_path):
    comment = '<!--' + ''.join(f'{index:08d}' for index in range(1_500_000)) + '-->'
    path = _raw(tmp_path, _doc(comment + _p('Hallo')))
    start = time.process_time()
    assert docx_to_markdown(path) == 'Hallo\n'
    assert time.process_time() - start < 1.5


def test_a_reset_default_namespace_is_read(tmp_path):
    document = _doc(_p('Hallo') + '<x xmlns="urn:acme"><y xmlns=""/></x>')
    assert docx_to_markdown(_raw(tmp_path, document)) == 'Hallo\n'


@pytest.mark.parametrize('encoding', ['utf-8', 'utf-16', 'iso-8859-1'])
@pytest.mark.parametrize('markup', ['<!--{}-->', '<?pi {}?>'])
def test_ampersands_in_comments_and_instructions_are_ignored(tmp_path, encoding, markup):
    document = f'<?xml version="1.0" encoding="{encoding}"?>' + _doc(markup.format('&' * 5_000) + _p('Hallo'))
    assert docx_to_markdown(_raw(tmp_path, document.encode(encoding))) == 'Hallo\n'
