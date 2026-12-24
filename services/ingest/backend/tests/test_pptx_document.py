"""Native .pptx -> Markdown (app/services/pptx_document.py)."""

import time
import zipfile

import pytest

from app.services import ooxml, paddle_service
from app.services.pptx_document import pptx_to_markdown

P = 'http://schemas.openxmlformats.org/presentationml/2006/main'
A = 'http://schemas.openxmlformats.org/drawingml/2006/main'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PKG = 'http://schemas.openxmlformats.org/package/2006/relationships'
MC = 'http://schemas.openxmlformats.org/markup-compatibility/2006'
DGM = 'http://schemas.openxmlformats.org/drawingml/2006/diagram'
C = 'http://schemas.openxmlformats.org/drawingml/2006/chart'
NS = f'xmlns:p="{P}" xmlns:a="{A}" xmlns:r="{R}" xmlns:mc="{MC}" xmlns:dgm="{DGM}" xmlns:c="{C}"'
REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'


def _para(text: str, lvl: int | None = None, bullet: str = '') -> str:
    ppr = ''
    if lvl is not None or bullet:
        level = '' if lvl is None else f' lvl="{lvl}"'
        ppr = f'<a:pPr{level}>{bullet}</a:pPr>'
    runs = ''.join(
        '<a:br/>' if part == '\n' else f'<a:r><a:t xml:space="preserve">{part}</a:t></a:r>'
        for part in text.replace('\n', '\x00\n\x00').split('\x00') if part
    )
    return f'<a:p>{ppr}{runs}</a:p>'


def _sp(paragraphs: str, ph: str | None = None) -> str:
    ph_type = f' type="{ph}"' if ph and ph != 'obj' else ''
    nv = f'<p:nvPr><p:ph{ph_type}/></p:nvPr>' if ph else '<p:nvPr/>'
    return f'<p:sp><p:nvSpPr><p:cNvPr id="1" name="s"/><p:cNvSpPr/>{nv}</p:nvSpPr><p:txBody><a:bodyPr/>{paragraphs}</p:txBody></p:sp>'


def _slide(shapes: str, show: str | None = None) -> str:
    shown = f' show="{show}"' if show else ''
    return f'<p:sld {NS}{shown}><p:cSld><p:spTree><p:nvGrpSpPr/><p:grpSpPr/>{shapes}</p:spTree></p:cSld></p:sld>'


def _rels(*rels: tuple[str, str, str]) -> str:
    items = ''.join(f'<Relationship Id="{i}" Type="{REL}/{t}" Target="{target}"/>' for i, t, target in rels)
    return f'<Relationships xmlns="{PKG}">{items}</Relationships>'


def _pptx(tmp_path, slides: list[str], extra: dict[str, str] | None = None, slide_rels: dict[int, str] | None = None,
          name='deck.pptx'):
    """slides in order; stored in reverse file order so the order must come
    from presentation.xml, not from the file names."""
    path = tmp_path / name
    count = len(slides)
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        ids = ''.join(f'<p:sldId id="{256 + n}" r:id="rId{n}"/>' for n in range(1, count + 1))
        archive.writestr('ppt/presentation.xml', f'<p:presentation {NS}><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>')
        archive.writestr('ppt/_rels/presentation.xml.rels', _rels(
            ('rIdM', 'slideMaster', 'slideMasters/slideMaster1.xml'),
            *((f'rId{n}', 'slide', f'slides/slide{count + 1 - n}.xml') for n in range(1, count + 1)),
        ))
        for n, slide in enumerate(slides, start=1):
            file_number = count + 1 - n
            archive.writestr(f'ppt/slides/slide{file_number}.xml', slide)
            if slide_rels and n in slide_rels:
                archive.writestr(f'ppt/slides/_rels/slide{file_number}.xml.rels', slide_rels[n])
        for part, content in (extra or {}).items():
            archive.writestr(part, content)
    return path


def test_slides_titles_bullets_and_page_markers(tmp_path):
    first = _slide(
        _sp(_para('Reisekosten 2026'), 'ctrTitle')
        + _sp(_para('Richtlinie für alle'), 'subTitle')
        + _sp(_para('3'), 'sldNum')
        + _sp(_para('Vertraulich'), 'ftr')
    )
    second = _slide(
        _sp(_para('Regeln'), 'title')
        + _sp(
            _para('Bahn vor Flug') + _para('ab 4 h Fahrzeit', lvl=1) + _para('Kein Punkt', bullet='<a:buNone/>')
            + _para('Antrag', bullet='<a:buAutoNum type="arabicPeriod"/>') + _para(''),
            'obj',
        )
        + _sp(_para('Freier Text\nzweite Zeile') + _para('Mit Punkt', bullet='<a:buChar char="•"/>'))
    )
    body, slides = pptx_to_markdown(_pptx(tmp_path, [first, second]))
    assert slides == 2
    assert body == (
        '<!-- page:1/2 -->\n\n## Reisekosten 2026\n\nRichtlinie für alle\n\n'
        '<!-- page:2/2 -->\n\n## Regeln\n\n'
        '- Bahn vor Flug\n  - ab 4 h Fahrzeit\n\nKein Punkt\n\n1. Antrag\n\n'
        'Freier Text  \nzweite Zeile\n\n- Mit Punkt\n'
    )


def test_untitled_hidden_and_empty_slides(tmp_path):
    slides = [
        _slide(_sp(_para('Nur Text'))),
        _slide('<p:pic/>'),  # no text: skipped, numbering kept
        _slide(_sp(_para('Backup'), 'title'), show='0'),
    ]
    body, count = pptx_to_markdown(_pptx(tmp_path, slides))
    assert count == 3
    assert body == (
        '<!-- page:1/3 -->\n\n## Folie 1\n\nNur Text\n\n'
        '<!-- page:3/3 -->\n\n## Backup (ausgeblendet)\n'
    )


def test_groups_alternate_content_and_tables(tmp_path):
    table = (
        '<p:graphicFrame><a:graphic><a:graphicData uri="tbl"><a:tbl>'
        '<a:tr><a:tc><a:txBody>' + _para('Klasse') + '</a:txBody></a:tc>'
        '<a:tc gridSpan="2"><a:txBody>' + _para('Satz | Hinweis') + '</a:txBody></a:tc><a:tc hMerge="1"><a:txBody>'
        + _para('x') + '</a:txBody></a:tc></a:tr>'
        '<a:tr><a:tc rowSpan="2"><a:txBody>' + _para('A') + '</a:txBody></a:tc>'
        '<a:tc><a:txBody>' + _para('24 €') + '</a:txBody></a:tc><a:tc><a:txBody>' + _para('Inland') + '</a:txBody></a:tc></a:tr>'
        '<a:tr><a:tc vMerge="1"><a:txBody>' + _para('A') + '</a:txBody></a:tc>'
        '<a:tc><a:txBody>' + _para('32 €') + '</a:txBody></a:tc><a:tc><a:txBody/></a:tc></a:tr>'
        '</a:tbl></a:graphicData></a:graphic></p:graphicFrame>'
    )
    box = (
        '<p:graphicFrame><a:graphic><a:graphicData uri="tbl"><a:tbl>'
        '<a:tr><a:tc><a:txBody>' + _para('Hinweis im Kasten') + '</a:txBody></a:tc></a:tr>'
        '</a:tbl></a:graphicData></a:graphic></p:graphicFrame>'
    )
    group = f'<p:grpSp><p:nvGrpSpPr/><p:grpSpPr/>{_sp(_para("In Gruppe"))}</p:grpSp>'
    alternate = (
        f'<mc:AlternateContent><mc:Choice Requires="p14">{_sp(_para("Neu"))}</mc:Choice>'
        f'<mc:Fallback>{_sp(_para("Alt"))}</mc:Fallback></mc:AlternateContent>'
    )
    body, _ = pptx_to_markdown(_pptx(tmp_path, [_slide(group + alternate + table + box)]))
    assert body == (
        '<!-- page:1/1 -->\n\n## Folie 1\n\nIn Gruppe\n\nNeu\n\n'
        '| Klasse | Satz \\| Hinweis |  |\n| --- | --- | --- |\n| A | 24 € | Inland |\n|  | 32 € |  |\n\n'
        'Hinweis im Kasten\n'
    )


def test_smartart_chart_and_notes(tmp_path):
    smartart = (
        '<p:graphicFrame><a:graphic><a:graphicData uri="dgm">'
        '<dgm:relIds r:dm="rId2" r:lo="rId3" r:qs="rId4" r:cs="rId5"/></a:graphicData></a:graphic></p:graphicFrame>'
    )
    chart = (
        '<p:graphicFrame><a:graphic><a:graphicData uri="chart">'
        '<c:chart r:id="rId6"/></a:graphicData></a:graphic></p:graphicFrame>'
    )
    data = (
        f'<dgm:dataModel {NS}><dgm:ptLst>'
        '<dgm:pt modelId="0" type="doc"><dgm:t><a:p><a:r><a:t>Dokument</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '<dgm:pt modelId="1"><dgm:t><a:p><a:r><a:t>Planen</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '<dgm:pt modelId="2" type="parTrans"><dgm:t><a:p><a:r><a:t>x</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '<dgm:pt modelId="3" type="node"><dgm:t><a:p><a:r><a:t>Buchen</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '</dgm:ptLst></dgm:dataModel>'
    )

    def _series(name, values):
        cats = ''.join(f'<c:pt idx="{i}"><c:v>{c}</c:v></c:pt>' for i, c in enumerate(['Q1', 'Q2']))
        vals = ''.join(f'<c:pt idx="{i}"><c:v>{v}</c:v></c:pt>' for i, v in enumerate(values))
        return (
            f'<c:ser><c:tx><c:strRef><c:strCache><c:pt idx="0"><c:v>{name}</c:v></c:pt></c:strCache></c:strRef></c:tx>'
            f'<c:cat><c:strRef><c:strCache>{cats}</c:strCache></c:strRef></c:cat>'
            f'<c:val><c:numRef><c:numCache>{vals}</c:numCache></c:numRef></c:val></c:ser>'
        )

    chart_part = (
        f'<c:chartSpace {NS}><c:chart><c:title><c:tx><c:rich><a:p><a:r><a:t>Kosten</a:t></a:r></a:p></c:rich></c:tx></c:title>'
        f'<c:plotArea><c:barChart>{_series("2025", ["10", "12"])}{_series("2026", ["11"])}</c:barChart></c:plotArea>'
        '</c:chart></c:chartSpace>'
    )
    notes = (
        f'<p:notes {NS}><p:cSld><p:spTree>'
        + _sp(_para('Folienbild'), 'sldImg') + _sp(_para('Erst Budget klären.') + _para('Dann buchen.'), 'body')
        + _sp(_para('1'), 'sldNum')
        + '</p:spTree></p:cSld></p:notes>'
    )
    rels = _rels(
        ('rId1', 'slideLayout', '../slideLayouts/slideLayout1.xml'),
        ('rId2', 'diagramData', '../diagrams/data1.xml'),
        ('rId6', 'chart', '/ppt/charts/chart1.xml'),
        ('rId7', 'notesSlide', '../notesSlides/notesSlide1.xml'),
        ('rId8', 'hyperlink', 'https://example.org'),
    ).replace('Target="https://example.org"', 'Target="https://example.org" TargetMode="External"')
    path = _pptx(
        tmp_path,
        [_slide(_sp(_para('Prozess'), 'title') + smartart + chart)],
        extra={
            'ppt/diagrams/data1.xml': data,
            'ppt/charts/chart1.xml': chart_part,
            'ppt/notesSlides/notesSlide1.xml': notes,
        },
        slide_rels={1: rels},
    )
    body, _ = pptx_to_markdown(path)
    assert body == (
        '<!-- page:1/1 -->\n\n## Prozess\n\n- Planen\n- Buchen\n\n**Diagramm: Kosten**\n\n'
        '| Kategorie | 2025 | 2026 |\n| --- | --- | --- |\n| Q1 | 10 | 11 |\n| Q2 | 12 |  |\n\n'
        '**Notizen:** Erst Budget klären.\n\nDann buchen.\n'
    )


def test_missing_related_parts_are_skipped(tmp_path):
    rels = _rels(('rId2', 'diagramData', '../diagrams/missing.xml'), ('rId7', 'notesSlide', '../notesSlides/none.xml'))
    smartart = '<p:graphicFrame><a:graphic><a:graphicData><dgm:relIds r:dm="rId2"/></a:graphicData></a:graphic></p:graphicFrame>'
    chart = '<p:graphicFrame><a:graphic><a:graphicData><c:chart r:id="rId9"/></a:graphicData></a:graphic></p:graphicFrame>'
    path = _pptx(tmp_path, [_slide(_sp(_para('Text')) + smartart + chart)], slide_rels={1: rels})
    assert pptx_to_markdown(path) == ('<!-- page:1/1 -->\n\n## Folie 1\n\nText\n', 1)


def test_image_only_and_empty_decks_are_refused(tmp_path):
    with pytest.raises(RuntimeError, match='only 2 image'):
        pptx_to_markdown(_pptx(tmp_path, [_slide('<p:pic/>'), _slide('<p:grpSp><p:pic/></p:grpSp>')]))
    with pytest.raises(RuntimeError, match='contains no text'):
        pptx_to_markdown(_pptx(tmp_path, [], name='empty.pptx'))


def test_not_a_presentation(tmp_path):
    legacy = tmp_path / 'old.pptx'
    legacy.write_bytes(b'\xd0\xcf\x11\xe0 legacy .ppt')
    with pytest.raises(RuntimeError, match='Not a readable .pptx'):
        pptx_to_markdown(legacy)
    word = tmp_path / 'word.pptx'
    with zipfile.ZipFile(word, 'w') as archive:
        archive.writestr('word/document.xml', '<w:document/>')
    with pytest.raises(RuntimeError, match='ppt/presentation.xml is missing'):
        pptx_to_markdown(word)
    broken = _pptx(tmp_path, ['<p:sld'], name='broken.pptx')
    with pytest.raises(RuntimeError, match='XML is not readable'):
        pptx_to_markdown(broken)


def test_total_budget_across_parts(tmp_path, monkeypatch):
    monkeypatch.setattr(ooxml, 'MAX_TOTAL_BYTES', 3000)
    padding = ' ' * 1000
    slides = [_slide(_sp(_para(f'Folie {n}')) + padding) for n in range(5)]
    with pytest.raises(RuntimeError, match='too large'):
        pptx_to_markdown(_pptx(tmp_path, slides))


def test_conversion_reports_slides_as_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)
    monkeypatch.setattr(
        paddle_service, '_paddleocr_to_structure',
        lambda *_args: pytest.fail('a .pptx must not go through OCR'),
    )
    path = _pptx(tmp_path, [_slide(_sp(_para('Agenda'), 'title')), _slide(_sp(_para('Ziele'), 'title'))])

    markdown, details = paddle_service.convert_to_markdown_with_details(str(path), profile_id='ppocrv6_tiny')

    assert 'engine: pptx-native' in markdown
    assert 'pages: 2' in markdown
    assert '<!-- page:2/2 -->\n\n## Ziele' in markdown
    assert details['engine'] == 'pptx-native'
    assert details['page_count'] == 2


# --- Regressions from the adversarial review --------------------------------

CX = 'http://schemas.microsoft.com/office/drawing/2014/chartex'


def _frame(inner: str) -> str:
    return f'<p:graphicFrame><a:graphic><a:graphicData>{inner}</a:graphicData></a:graphic></p:graphicFrame>'


def test_multi_level_categories_assistant_nodes_and_chartex(tmp_path):
    cache = (
        '<c:multiLvlStrRef><c:multiLvlStrCache><c:ptCount val="4"/>'
        '<c:lvl><c:pt idx="0"><c:v>Q1</c:v></c:pt><c:pt idx="1"><c:v>Q2</c:v></c:pt>'
        '<c:pt idx="2"><c:v>Q1</c:v></c:pt><c:pt idx="3"><c:v>Q2</c:v></c:pt></c:lvl>'
        '<c:lvl><c:pt idx="0"><c:v>2023</c:v></c:pt><c:pt idx="2"><c:v>2024</c:v></c:pt></c:lvl>'
        '</c:multiLvlStrCache></c:multiLvlStrRef>'
    )
    values = ''.join(f'<c:pt idx="{i}"><c:v>{v}</c:v></c:pt>' for i, v in enumerate([10, 20, 30, 40]))
    chart = (
        f'<c:chartSpace {NS}><c:chart><c:plotArea><c:barChart><c:ser><c:cat>{cache}</c:cat>'
        f'<c:val><c:numRef><c:numCache>{values}</c:numCache></c:numRef></c:val></c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>'
    )
    data = (
        f'<dgm:dataModel {NS}><dgm:ptLst>'
        '<dgm:pt modelId="1"><dgm:t><a:p><a:r><a:t>CEO</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '<dgm:pt modelId="2" type="asst"><dgm:t><a:p><a:r><a:t>Assistenz</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '<dgm:pt modelId="3" type="pres"><dgm:t><a:p><a:r><a:t>layout</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '</dgm:ptLst></dgm:dataModel>'
    )
    chartex = (
        f'<cx:chartSpace xmlns:cx="{CX}" xmlns:a="{A}"><cx:chartData>'
        '<cx:data id="0"><cx:strDim type="cat"><cx:f>A2:A3</cx:f><cx:lvl ptCount="2">'
        '<cx:pt idx="0">Start</cx:pt><cx:pt idx="1">Ende</cx:pt></cx:lvl></cx:strDim>'
        '<cx:numDim type="val"><cx:f>B2:B3</cx:f><cx:lvl ptCount="2"><cx:pt idx="0">100</cx:pt><cx:pt idx="1">-20</cx:pt></cx:lvl></cx:numDim>'
        '</cx:data></cx:chartData><cx:chart><cx:title><cx:tx><cx:txData><cx:v>Wasserfall</cx:v></cx:txData></cx:tx></cx:title>'
        '<cx:plotArea><cx:plotAreaRegion><cx:series layoutId="waterfall"><cx:tx><cx:txData><cx:v>Saldo</cx:v></cx:txData></cx:tx>'
        '<cx:dataId val="0"/></cx:series></cx:plotAreaRegion></cx:plotArea></cx:chart></cx:chartSpace>'
    )
    shapes = (
        _frame('<c:chart r:id="rId6"/>')
        + _frame('<dgm:relIds r:dm="rId2"/>')
        + '<mc:AlternateContent><mc:Choice Requires="cx1">'
        + _frame(f'<cx:chart xmlns:cx="{CX}" r:id="rId7"/>')
        + '</mc:Choice><mc:Fallback>' + _sp(_para('Dieses Diagramm ist nicht verfügbar')) + '</mc:Fallback></mc:AlternateContent>'
    )
    rels = _rels(
        ('rId2', 'diagramData', '../diagrams/data1.xml'), ('rId6', 'chart', '../charts/chart1.xml'),
        ('rId7', 'chartEx', '../charts/chartEx1.xml'),
    )
    path = _pptx(
        tmp_path, [_slide(shapes)], slide_rels={1: rels},
        extra={'ppt/charts/chart1.xml': chart, 'ppt/diagrams/data1.xml': data, 'ppt/charts/chartEx1.xml': chartex},
    )
    body, _ = pptx_to_markdown(path)
    assert body == (
        '<!-- page:1/1 -->\n\n## Folie 1\n\n'
        '| Kategorie | Reihe 1 |\n| --- | --- |\n| 2023 / Q1 | 10 |\n| 2023 / Q2 | 20 |\n| 2024 / Q1 | 30 |\n| 2024 / Q2 | 40 |\n\n'
        '- CEO\n- Assistenz\n\n'
        '**Diagramm: Wasserfall**\n\n| Kategorie | Saldo |\n| --- | --- |\n| Start | 100 |\n| Ende | -20 |\n'
    )


def test_repeated_slide_entries_are_read_once(tmp_path):
    path = tmp_path / 'repeat.pptx'
    with zipfile.ZipFile(path, 'w') as archive:
        ids = ''.join(f'<p:sldId id="{256 + n}" r:id="rId1"/>' for n in range(1000))
        archive.writestr('ppt/presentation.xml', f'<p:presentation {NS}><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>')
        archive.writestr('ppt/_rels/presentation.xml.rels', _rels(('rId1', 'slide', 'slides/slide1.xml')))
        archive.writestr('ppt/slides/slide1.xml', _slide(_sp(_para('Einmal'))))
    assert pptx_to_markdown(path) == ('<!-- page:1/1 -->\n\n## Folie 1\n\nEinmal\n', 1)


def test_part_budget_applies_whatever_the_part_name(tmp_path, monkeypatch):
    # Relationships can point at any member: the per-part limit must not
    # depend on a .xml suffix.
    monkeypatch.setattr(ooxml, 'MAX_PART_BYTES', 50_000)
    path = tmp_path / 'odd.pptx'
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('ppt/presentation.xml', f'<p:presentation {NS}><p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>')
        archive.writestr('ppt/_rels/presentation.xml.rels', _rels(('rId1', 'slide', 'slides/slide1.BIN')))
        archive.writestr('ppt/slides/slide1.BIN', _slide(_sp(_para('x')) + '<a:p/>' * 20_000))
    with pytest.raises(RuntimeError, match='too large'):
        pptx_to_markdown(path)


def test_nested_paragraphs_are_not_walked_quadratically(tmp_path):
    # Invalid nesting a:p in a:p: the depth limit rejects deep chains, and a
    # shallow one is read without re-walking each level.
    deep = _slide(_sp('<a:p>' * 300 + '<a:r><a:t>x</a:t></a:r>' + '</a:p>' * 300, 'title'))
    with pytest.raises(RuntimeError, match='nested deeper'):
        pptx_to_markdown(_pptx(tmp_path, [deep]))
    shallow = _slide(_sp('<a:p><a:r><a:t>außen</a:t></a:r><a:p><a:r><a:t>innen</a:t></a:r></a:p></a:p>'))
    assert pptx_to_markdown(_pptx(tmp_path, [shallow], name='shallow.pptx'))[0].endswith('\n\naußen\n')


# --- Regressions from the second review round -------------------------------

MATH = 'http://schemas.openxmlformats.org/officeDocument/2006/math'
A14 = 'http://schemas.microsoft.com/office/drawing/2010/main'


def test_markdown_lookalike_text_and_equations(tmp_path):
    equation = (
        f'<a:p><a:r><a:t xml:space="preserve">Es gilt </a:t></a:r><mc:AlternateContent><mc:Choice Requires="a14">'
        f'<a14:m xmlns:a14="{A14}"><m:oMathPara xmlns:m="{MATH}"><m:oMath><m:r><m:t>E=m</m:t></m:r><m:sSup><m:e><m:r><m:t>c</m:t></m:r></m:e>'
        '<m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSup></m:oMath></m:oMathPara></a14:m></mc:Choice>'
        '<mc:Fallback><a:r><a:t>[Bild der Formel]</a:t></a:r></mc:Fallback></mc:AlternateContent></a:p>'
    )
    notes = (
        f'<p:notes {NS}><p:cSld><p:spTree>' + _sp(_para('# Nicht wichtig') + _para('```'), 'body')
        + '</p:spTree></p:cSld></p:notes>'
    )
    slides = [
        _slide(_sp(_para('Code-Beispiel'), 'title') + _sp(_para('```python') + _para('print(1)')) + _sp(equation)),
        _slide(_sp(_para('Folgefolie'), 'title')),
    ]
    path = _pptx(tmp_path, slides, slide_rels={1: _rels(('rId7', 'notesSlide', '../notesSlides/n1.xml'))},
                 extra={'ppt/notesSlides/n1.xml': notes})
    assert pptx_to_markdown(path)[0] == (
        '<!-- page:1/2 -->\n\n## Code-Beispiel\n\n\\```python\n\nprint(1)\n\nEs gilt E=mc^2\n\n'
        '**Notizen:** \\# Nicht wichtig\n\n\\```\n\n'
        '<!-- page:2/2 -->\n\n## Folgefolie\n'
    )


def test_bullets_follow_the_layout_and_the_shapes_list_style(tmp_path):
    layout = (
        f'<p:sldLayout {NS}><p:cSld><p:spTree>'
        '<p:sp><p:nvSpPr><p:nvPr><p:ph type="body" idx="1"/></p:nvPr></p:nvSpPr><p:txBody><a:bodyPr/>'
        '<a:lstStyle><a:lvl1pPr><a:buNone/></a:lvl1pPr></a:lstStyle><a:p/></p:txBody></p:sp>'
        '<p:sp><p:nvSpPr><p:nvPr><p:ph idx="2"/></p:nvPr></p:nvSpPr><p:txBody><a:bodyPr/><a:p/></p:txBody></p:sp>'
        '</p:spTree></p:cSld></p:sldLayout>'
    )
    header = _sp(_para('Vorteile') + _para('mit Punkt', bullet='<a:buChar char="•"/>'), 'body').replace(
        '<p:ph type="body"/>', '<p:ph type="body" idx="1"/>'
    )
    content = _sp(_para('Schnell') + _para('Günstig', lvl=1), 'obj').replace('<p:ph/>', '<p:ph idx="2"/>')
    numbered_box = _sp(_para('Erstens') + _para('Zweitens')).replace(
        '<a:bodyPr/>', '<a:bodyPr/><a:lstStyle><a:lvl1pPr><a:buAutoNum type="arabicPeriod"/></a:lvl1pPr></a:lstStyle>'
    )
    path = _pptx(
        tmp_path, [_slide(header + content + numbered_box)],
        slide_rels={1: _rels(('rId1', 'slideLayout', '../slideLayouts/slideLayout5.xml'))},
        extra={'ppt/slideLayouts/slideLayout5.xml': layout},
    )
    assert pptx_to_markdown(path)[0] == (
        '<!-- page:1/1 -->\n\n## Folie 1\n\nVorteile\n\n- mit Punkt\n- Schnell\n  - Günstig\n1. Erstens\n1. Zweitens\n'
    )


def test_smartart_follows_the_diagram_tree(tmp_path):
    data = (
        f'<dgm:dataModel {NS}><dgm:ptLst>'
        '<dgm:pt modelId="0" type="doc"/>'
        '<dgm:pt modelId="1"><dgm:t><a:p><a:r><a:t>Planen</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '<dgm:pt modelId="3"><dgm:t><a:p><a:r><a:t>Umsetzen</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '<dgm:pt modelId="2"><dgm:t><a:p><a:r><a:t>Prüfen</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '<dgm:pt modelId="4"><dgm:t><a:p><a:r><a:t>Teilschritt</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '<dgm:pt modelId="9"><dgm:t><a:p><a:r><a:t>Verwaist</a:t></a:r></a:p></dgm:t></dgm:pt>'
        '</dgm:ptLst><dgm:cxnLst>'
        '<dgm:cxn modelId="c1" srcId="0" destId="1" srcOrd="0"/><dgm:cxn modelId="c2" srcId="0" destId="2" srcOrd="1"/>'
        '<dgm:cxn modelId="c3" srcId="0" destId="3" srcOrd="2"/><dgm:cxn modelId="c4" srcId="1" destId="4" srcOrd="0"/>'
        '<dgm:cxn modelId="c5" type="presOf" srcId="1" destId="9" srcOrd="0"/>'
        '</dgm:cxnLst></dgm:dataModel>'
    )
    path = _pptx(tmp_path, [_slide(_frame('<dgm:relIds r:dm="rId2"/>'))],
                 slide_rels={1: _rels(('rId2', 'diagramData', '../diagrams/data1.xml'))}, extra={'ppt/diagrams/data1.xml': data})
    assert pptx_to_markdown(path)[0] == (
        '<!-- page:1/1 -->\n\n## Folie 1\n\n- Planen\n  - Teilschritt\n- Prüfen\n- Umsetzen\n- Verwaist\n'
    )


def test_chart_dates_percentages_literal_names_and_bounds(tmp_path):
    dates = ''.join(f'<c:pt idx="{i}"><c:v>{v}</c:v></c:pt>' for i, v in enumerate([45292, 45323]))
    shares = ''.join(f'<c:pt idx="{i}"><c:v>{v}</c:v></c:pt>' for i, v in enumerate([0.25, 0.5]))
    empty_series = '<c:ser><c:tx><c:v>leer</c:v></c:tx></c:ser>' * 100
    chart = (
        f'<c:chartSpace {NS}><c:chart><c:plotArea><c:lineChart>'
        f'<c:ser><c:tx><c:v>Anteil (literal)</c:v></c:tx><c:cat><c:numRef><c:numCache><c:formatCode>m/d/yyyy</c:formatCode>{dates}'
        f'</c:numCache></c:numRef></c:cat><c:val><c:numRef><c:numCache><c:formatCode>0%</c:formatCode>{shares}</c:numCache></c:numRef></c:val></c:ser>'
        f'{empty_series}</c:lineChart></c:plotArea></c:chart></c:chartSpace>'
    )
    month = chart.replace('m/d/yyyy', 'mmm yy').replace('0%', 'General')
    path = _pptx(
        tmp_path, [_slide(_frame('<c:chart r:id="rId6"/>')), _slide(_frame('<c:chart r:id="rId6"/>'))],
        slide_rels={1: _rels(('rId6', 'chart', '../charts/c1.xml')), 2: _rels(('rId6', 'chart', '../charts/c2.xml'))},
        extra={'ppt/charts/c1.xml': chart, 'ppt/charts/c2.xml': month},
    )
    body, _ = pptx_to_markdown(path)
    assert '| Kategorie | Anteil (literal) |\n| --- | --- |\n| 2024-01-01 | 25% |\n| 2024-02-01 | 50% |' in body
    assert '| 2024-01 | 0.25 |\n| 2024-02 | 0.5 |' in body
    assert 'leer' not in body  # series without values are left out


def test_large_charts_stay_cheap(tmp_path):
    # 20000 multi-level leaves took 3 s (quadratic), 1M series 2 GB.
    leaves = ''.join(f'<c:pt idx="{i}"><c:v>L{i}</c:v></c:pt>' for i in range(20_000))
    groups = ''.join(f'<c:pt idx="{i}"><c:v>G{i}</c:v></c:pt>' for i in range(0, 20_000, 2))
    series = ''.join(
        f'<c:ser><c:val><c:numLit><c:pt idx="0"><c:v>{n}</c:v></c:pt></c:numLit></c:val></c:ser>' for n in range(5_000)
    )
    chart = (
        f'<c:chartSpace {NS}><c:chart><c:plotArea><c:barChart><c:ser><c:cat><c:multiLvlStrRef><c:multiLvlStrCache>'
        f'<c:lvl>{leaves}</c:lvl><c:lvl>{groups}</c:lvl></c:multiLvlStrCache></c:multiLvlStrRef></c:cat>'
        f'<c:val><c:numLit><c:pt idx="0"><c:v>1</c:v></c:pt></c:numLit></c:val></c:ser>{series}'
        '</c:barChart></c:plotArea></c:chart></c:chartSpace>'
    )
    path = _pptx(tmp_path, [_slide(_frame('<c:chart r:id="rId6"/>'))],
                 slide_rels={1: _rels(('rId6', 'chart', '../charts/c1.xml'))}, extra={'ppt/charts/c1.xml': chart})
    started = time.monotonic()
    body, _ = pptx_to_markdown(path)
    assert time.monotonic() - started < 2
    table = [line for line in body.splitlines() if line.startswith('|')]
    assert table[2].startswith('| G0 / L0 | 1 | 0 |') and table[3].startswith('| G0 / L1 |')
    assert len(table) == 2 + ooxml.MAX_CHART_ROWS
    assert table[0].count(' | ') == ooxml.MAX_TABLE_COLUMNS - 1


def _chart_deck(tmp_path, category: str, value: str, name: str = 'chart.pptx'):
    chart = (
        f'<c:chartSpace {NS}><c:chart><c:plotArea><c:barChart><c:ser><c:cat>{category}</c:cat>'
        f'<c:val>{value}</c:val></c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>'
    )
    directory = tmp_path / name
    directory.mkdir()
    return _pptx(directory, [_slide(_frame('<c:chart r:id="rId6"/>'))],
                 slide_rels={1: _rels(('rId6', 'chart', '../charts/c1.xml'))}, extra={'ppt/charts/c1.xml': chart})


def test_many_category_levels_do_not_multiply_the_text(tmp_path):
    leaves = ''.join(f'<c:pt idx="{i}"><c:v>Blatt{i}</c:v></c:pt>' for i in range(200))
    groups = ''.join(f'<c:lvl><c:pt idx="0"><c:v>{"g" * 1000}</c:v></c:pt></c:lvl>' for _ in range(300))
    category = f'<c:multiLvlStrRef><c:multiLvlStrCache><c:lvl>{leaves}</c:lvl>{groups}</c:multiLvlStrCache></c:multiLvlStrRef>'
    body, _ = pptx_to_markdown(_chart_deck(tmp_path, category, '<c:numLit><c:pt idx="0"><c:v>1</c:v></c:pt></c:numLit>'))
    assert len(body) < 1_000_000
    rows = [line for line in body.splitlines() if line.startswith('| g')]
    assert len(rows) == 200
    assert all(f' / Blatt{i} |' in row for i, row in enumerate(rows))


@pytest.mark.parametrize('code', ['[', '"', '\\'])
def test_long_number_format_is_cheap(code):
    started = time.monotonic()
    assert ooxml._formatted('1', code * 100_000, False) == '1'
    assert time.monotonic() - started < 0.5


def test_long_number_format_in_a_chart_is_cheap(tmp_path):
    points = ''.join(f'<c:pt idx="{i}"><c:v>{i}</c:v></c:pt>' for i in range(20))
    value = f'<c:numRef><c:numCache><c:formatCode>{"[" * 40_000}</c:formatCode>{points}</c:numCache></c:numRef>'
    path = _chart_deck(tmp_path, f'<c:strLit>{points}</c:strLit>', value)
    started = time.monotonic()
    body, _ = pptx_to_markdown(path)
    assert time.monotonic() - started < 2
    assert '| 19 | 19 |' in body
