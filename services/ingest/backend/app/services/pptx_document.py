"""PPTX upload -> Markdown body, read from the Office Open XML directly.

PaddleX (PP-StructureV3) and the vision pipelines accept only PDF and image
files, so a .pptx sent through OCR always failed ("PP-StructureV3 produced no
results"). A presentation is text already; this reads the slides in the
order of ppt/presentation.xml. Every slide becomes one page:

- ``<!-- page:N/M -->`` marker (the knowledge chunker takes the page of a
  chunk, i.e. the slide number for citations, from it), then the title
  placeholder as ``## Title`` (``## Folie N`` without one; a hidden slide is
  marked "(ausgeblendet)");
- text shapes in the slide's shape order (groups and alternate content
  unwrapped): body/content placeholders as bullet lists nested by paragraph
  level, other text boxes as paragraphs; a bullet setting of the paragraph,
  of the shape's list style or of the matching placeholder on the slide
  layout (e.g. the unbulleted headers of "Comparison") decides first;
  ``1.`` for auto-numbered paragraphs; equations as linear text;
- tables -> Markdown tables (first row as header, ``|`` escaped, merged
  continuation cells empty; a one-column table becomes paragraphs);
- SmartArt -> its node texts as a nested list in diagram order;
- charts (also multi-level categories and Office 2016 chartEx) -> title
  plus a table of the cached categories and series values;
- speaker notes -> ``**Notizen:**`` before their first paragraph (a label,
  not a heading: the slide title stays the heading of the slide's chunks).

Text that would read as Markdown structure is escaped (ooxml.escape_line).
Slide numbers, dates, footers and pictures carry no content. Pictures are
counted: a deck of only images has no text to convert and is refused with a
hint instead of becoming an empty document.

The package is read through app/services/ooxml.py (size and element
budgets, no DTDs, bounded depth, Strict Open XML namespaces mapped).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

from app.services.ooxml import (
    MC,
    ListItem,
    Package,
    alternate_choice,
    check_output,
    drawing_paragraph_lines,
    drawing_text_lines,
    graphic_blocks,
    heading,
    join_blocks,
    markdown_table,
    open_package,
    paragraph,
    small_int,
    table_cell,
)

_P = '{http://schemas.openxmlformats.org/presentationml/2006/main}'
_A = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
_R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'

_PRESENTATION = 'ppt/presentation.xml'
_REL_SLIDE = '/slide'
_REL_NOTES = '/notesSlide'
_REL_LAYOUT = '/slideLayout'

# Placeholders without content of their own.
_SKIPPED_PLACEHOLDERS = frozenset({'sldNum', 'dt', 'ftr', 'hdr', 'sldImg'})
_TITLE_PLACEHOLDERS = frozenset({'title', 'ctrTitle'})
# Placeholders whose paragraphs are bullets unless switched off (a
# placeholder without a type is a content placeholder, "obj").
_BULLETED_PLACEHOLDERS = frozenset({'body', 'obj'})
_MAX_LEVEL = 8

# A list style's bullet per level: '-', '1.' or None (switched off).
_Bullets = dict[int, str | None]
_UNSET = object()


@dataclass
class _Context:
    package: Package
    relationships: dict[str, tuple[str, str]]
    layout: dict[tuple[str, str], _Bullets] = field(default_factory=dict)
    images: int = 0


def _placeholder(shape: ElementTree.Element) -> ElementTree.Element | None:
    return shape.find(f'{_P}nvSpPr/{_P}nvPr/{_P}ph')


def _placeholder_type(ph: ElementTree.Element | None) -> str | None:
    return None if ph is None else ph.get('type') or 'obj'


def _bullet(properties: ElementTree.Element | None) -> object:
    """'-', '1.' or None from a pPr/lvlNpPr; _UNSET when it sets none."""
    if properties is None:
        return _UNSET
    if properties.find(f'{_A}buNone') is not None:
        return None
    if properties.find(f'{_A}buAutoNum') is not None:
        return '1.'
    if properties.find(f'{_A}buChar') is not None or properties.find(f'{_A}buBlip') is not None:
        return '-'
    return _UNSET


def _list_style(body: ElementTree.Element | None) -> _Bullets:
    style = body.find(f'{_A}lstStyle') if body is not None else None
    bullets: _Bullets = {}
    for level in range(_MAX_LEVEL + 1):
        marker = _bullet(style.find(f'{_A}lvl{level + 1}pPr')) if style is not None else _UNSET
        if marker is not _UNSET:
            bullets[level] = marker  # type: ignore[assignment]
    return bullets


def _layout_bullets(package: Package, relationships: dict[str, tuple[str, str]]) -> dict[tuple[str, str], _Bullets]:
    """Bullet settings of the placeholders of a slide's layout, by
    ('idx', n) and ('type', t); cached per layout."""
    part = next((target for kind, target in relationships.values() if kind.endswith(_REL_LAYOUT)), None)
    if part is None:
        return {}
    if part not in package.cache:
        bullets: dict[tuple[str, str], _Bullets] = {}
        root = package.xml(part)
        tree = root.find(f'{_P}cSld/{_P}spTree') if root is not None else None
        for shape in tree.iter(f'{_P}sp') if tree is not None else ():
            ph = _placeholder(shape)
            style = _list_style(shape.find(f'{_P}txBody'))
            if ph is None or not style:
                continue
            if ph.get('idx'):
                bullets.setdefault(('idx', ph.get('idx') or ''), style)
            bullets.setdefault(('type', _placeholder_type(ph) or ''), style)
        package.cache[part] = bullets
    return package.cache[part]  # type: ignore[return-value]


def _text_shape(shape: ElementTree.Element, context: _Context) -> list[str | ListItem]:
    body = shape.find(f'{_P}txBody')
    if body is None:
        return []
    ph = _placeholder(shape)
    default = '-' if _placeholder_type(ph) in _BULLETED_PLACEHOLDERS else None
    inherited: _Bullets = {}
    if ph is not None:
        inherited = context.layout.get(('idx', ph.get('idx') or ''), {}) if ph.get('idx') else {}
        inherited = inherited or context.layout.get(('type', _placeholder_type(ph) or ''), {})
    own = _list_style(body)
    blocks: list[str | ListItem] = []
    for paragraph_element in body.findall(f'{_A}p'):
        lines = drawing_paragraph_lines(paragraph_element)
        if not lines:
            continue
        properties = paragraph_element.find(f'{_A}pPr')
        level = small_int(properties.get('lvl') if properties is not None else None, _MAX_LEVEL) or 0
        marker = _bullet(properties)
        if marker is _UNSET:
            marker = own.get(level, inherited.get(level, default))
        if marker is None:
            blocks.append(paragraph(lines))
        else:
            blocks.append(ListItem(level, str(marker), ' '.join(lines)))
    return blocks


def _cell(cell: ElementTree.Element) -> str:
    if cell.get('hMerge') in ('1', 'true') or cell.get('vMerge') in ('1', 'true'):
        return ''
    return ' '.join(drawing_text_lines(cell.find(f'{_A}txBody')))


def _table(table: ElementTree.Element, context: _Context) -> list[str | ListItem]:
    rows = [[_cell(cell) for cell in row.findall(f'{_A}tc')] for row in table.findall(f'{_A}tr')]
    rows = [row for row in rows if any(row)]
    if not rows:
        return []
    if max(len(row) for row in rows) == 1:
        return [paragraph([row[0]]) for row in rows]
    return [markdown_table(context.package, [[table_cell(text) for text in row] for row in rows])]


def _graphic_frame(frame: ElementTree.Element, context: _Context) -> list[str | ListItem]:
    data = frame.find(f'{_A}graphic/{_A}graphicData')
    if data is None:
        return []
    table = data.find(f'{_A}tbl')
    if table is not None:
        return _table(table, context)
    blocks = graphic_blocks(context.package, data, context.relationships)
    if blocks is None:
        context.images += 1  # an OLE object or another graphic without text
        return []
    return blocks


def _shapes(container: ElementTree.Element, context: _Context, title: list[str]) -> list[str | ListItem]:
    """Blocks of a shape tree; the title placeholder's text goes to ``title``."""
    blocks: list[str | ListItem] = []
    for shape in container:
        tag = shape.tag
        if tag == f'{_P}sp':
            ph_type = _placeholder_type(_placeholder(shape))
            if ph_type in _SKIPPED_PLACEHOLDERS:
                continue
            if ph_type in _TITLE_PLACEHOLDERS and not title:
                title.extend(drawing_text_lines(shape.find(f'{_P}txBody')))
                if title:
                    continue
            blocks.extend(_text_shape(shape, context))
        elif tag == f'{_P}grpSp':
            blocks.extend(_shapes(shape, context, title))
        elif tag == f'{_P}graphicFrame':
            blocks.extend(_graphic_frame(shape, context))
        elif tag == f'{_P}pic':
            context.images += 1
        elif tag == f'{MC}AlternateContent':
            choice = alternate_choice(shape)
            if choice is not None:
                blocks.extend(_shapes(choice, context, title))
    return blocks


def _notes(package: Package, part: str | None) -> list[str]:
    root = package.xml(part)
    tree = root.find(f'{_P}cSld/{_P}spTree') if root is not None else None
    if tree is None:
        return []
    paragraphs: list[str] = []
    for shape in tree.iter(f'{_P}sp'):
        body = shape.find(f'{_P}txBody')
        if _placeholder_type(_placeholder(shape)) != 'body' or body is None:
            continue
        for paragraph_element in body.findall(f'{_A}p'):
            lines = drawing_paragraph_lines(paragraph_element)
            if lines:
                paragraphs.append(paragraph(lines))
    if paragraphs:
        # A label, not a heading: the slide title stays the heading path.
        paragraphs[0] = f'**Notizen:** {paragraphs[0]}'
    return paragraphs


def _slide_parts(package: Package) -> list[str]:
    presentation = package.xml(_PRESENTATION)
    if presentation is None:
        return []
    relationships = package.relationships(_PRESENTATION)
    parts: list[str] = []
    seen: set[str] = set()
    for slide_id in presentation.iter(f'{_P}sldId'):
        target = relationships.get(slide_id.get(f'{_R}id') or '')
        # A slide is listed once; a repeated entry would only re-read it.
        if target and target[0].endswith(_REL_SLIDE) and target[1] not in seen and package.has(target[1]):
            seen.add(target[1])
            parts.append(target[1])
    return parts


def _slide(package: Package, part: str, number: int, total: int, images: list[int]) -> str | None:
    root = package.xml(part)
    tree = root.find(f'{_P}cSld/{_P}spTree') if root is not None else None
    if root is None or tree is None:
        return None
    relationships = package.relationships(part)
    context = _Context(package, relationships, _layout_bullets(package, relationships))
    title: list[str] = []
    blocks = _shapes(tree, context, title)
    images[0] += context.images
    notes_part = next((target for kind, target in relationships.values() if kind.endswith(_REL_NOTES)), None)
    notes = _notes(package, notes_part)
    if not blocks and not title and not notes:
        return None
    text = ' '.join(title) or f'Folie {number}'
    if root.get('show') in ('0', 'false'):
        text += ' (ausgeblendet)'
    return join_blocks([f'<!-- page:{number}/{total} -->', heading(2, text), *blocks, *notes])


def pptx_to_markdown(source: Path) -> tuple[str, int]:
    """Markdown body of a .pptx upload (no frontmatter) and its slide count."""
    label = 'Presentation'
    with open_package(source, label=label, suffix='.pptx', required=_PRESENTATION, kind='PowerPoint presentation') as package:
        parts = _slide_parts(package)
        images = [0]
        slides = [_slide(package, part, number, len(parts), images) for number, part in enumerate(parts, start=1)]
    sections = [slide for slide in slides if slide]
    if not sections:
        if images[0]:
            raise RuntimeError(
                f'The presentation contains no text, only {images[0]} image(s); '
                'export it as PDF to have it read by OCR'
            )
        raise RuntimeError('The presentation contains no text')
    return check_output(label, '\n\n'.join(sections) + '\n'), len(parts)
