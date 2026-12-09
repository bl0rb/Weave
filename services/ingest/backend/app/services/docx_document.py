"""DOCX upload -> Markdown body, read from the Office Open XML directly.

PaddleX (PP-StructureV3) and the vision pipelines accept only PDF and image
files, so a .docx sent through OCR always failed ("PP-StructureV3 produced no
results"). A Word document is text already; this reads word/document.xml:

- headings: a paragraph whose style (styles.xml, along basedOn) or own
  properties carry an outline level, or whose style is named "heading N"/
  "Überschrift N" (Word stores the English name either way), "Title"/
  "Titel" -> ``#`` .. ``######``; outline level 9 ("body text", e.g. Word's
  "TOC Heading") is no heading;
- list paragraphs (numPr on the paragraph or its style) -> ``-`` or ``1.``
  by the level's format in numbering.xml (list styles via numStyleLink and
  level overrides resolved), nested by their level;
- tables -> Markdown tables, first row as header (``|`` escaped, the
  paragraphs of a cell joined by spaces, merged cells left empty, rows
  starting later in the grid (gridBefore) shifted right); a one-column
  table is a layout box and its paragraphs are rendered as such;
- content controls (sdt), custom XML and alternate content are unwrapped,
  also around table rows and cells;
- text boxes, charts (title and data table) and SmartArt (node texts)
  follow the paragraph (or table) they are anchored in as blocks of their
  own;
- equations as linear text (``E=mc^2``), Symbol-font characters as their
  Unicode letters (``α``);
- the final, visible text: deletions, moved-away text, hidden text (vanish)
  and ruby annotations dropped, insertions and moved-to text kept.

Text that would read as Markdown structure is escaped (ooxml.escape_line).
Images are counted, not read: a document of only images has no text to
convert and is refused with a hint instead of becoming an empty document.
Headers, footers, footnotes and comments are not part of the body. An
embedded altChunk (imported HTML/RTF) is not converted and is logged.

The package is read through app/services/ooxml.py (size and element
budgets, no DTDs, bounded depth, Strict Open XML namespaces mapped).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

from app.services.ooxml import (
    MATH_MARKERS,
    MAX_TABLE_COLUMNS,
    MC,
    ListItem,
    M,
    Package,
    alternate_choice,
    check_output,
    clean_lines,
    graphic_blocks,
    heading,
    iter_children,
    join_blocks,
    markdown_table,
    open_package,
    paragraph,
    small_int,
    table_cell,
)

logger = logging.getLogger(__name__)

_W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
_A = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
_DOCUMENT = 'word/document.xml'
_STYLES = 'word/styles.xml'
_NUMBERING = 'word/numbering.xml'

_HEADING_NAME_RE = re.compile(r'^(?:heading|überschrift)\s*([1-9])$', re.IGNORECASE)
_TITLE_NAMES = frozenset({'title', 'titel'})
_MAX_LEVEL = 8  # Word has list levels 0-8
_FALSE = ('0', 'false', 'off')

# Elements whose content is not part of the final text: tracked deletions
# and the old place of moved text, the fallback copy of alternate content,
# ruby annotations (the pronunciation above the base text).
_SKIPPED = frozenset({f'{_W}del', f'{_W}moveFrom', f'{MC}Fallback', f'{_W}rt'})
# Wrappers around blocks, rows and cells that carry no text of their own.
_WRAPPERS = frozenset({f'{_W}sdt', f'{_W}sdtContent', f'{_W}customXml'})

# Symbol font (w:sym, char F0xx): Latin letters stand for Greek ones, plus
# the mathematical signs documents use most.
_SYMBOL = {
    **dict(zip(map(ord, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'), 'ΑΒΧΔΕΦΓΗΙϑΚΛΜΝΟΠΘΡΣΤΥςΩΞΨΖ', strict=True)),
    **dict(zip(map(ord, 'abcdefghijklmnopqrstuvwxyz'), 'αβχδεφγηιϕκλμνοπθρστυϖωξψζ', strict=True)),
    0x22: '∀', 0x24: '∃', 0x27: '∋', 0x2A: '∗', 0x2D: '−', 0x40: '≅', 0x5E: '⊥', 0xA3: '≤', 0xA5: '∞',
    0xAB: '↔', 0xAC: '←', 0xAD: '↑', 0xAE: '→', 0xAF: '↓', 0xB0: '°', 0xB1: '±', 0xB3: '≥', 0xB4: '×',
    0xB5: '∝', 0xB6: '∂', 0xB7: '•', 0xB8: '÷', 0xB9: '≠', 0xBA: '≡', 0xBB: '≈', 0xBC: '…', 0xC7: '∩',
    0xC8: '∪', 0xCE: '∈', 0xCF: '∉', 0xD1: '∇', 0xD6: '√', 0xDB: '⇔', 0xDE: '⇒', 0xE5: '∑', 0xF2: '∫',
}


def _attr(element: ElementTree.Element | None, name: str = 'val') -> str | None:
    return element.get(f'{_W}{name}') if element is not None else None


def _on(element: ElementTree.Element | None) -> bool:
    """A toggle property (w:vanish) that is present and not switched off."""
    return element is not None and (_attr(element) or 'true').lower() not in _FALSE


@dataclass
class _Styles:
    # styleId -> heading level 1..6
    headings: dict[str, int] = field(default_factory=dict)
    # styleId -> (numId, ilvl) of a list style ("List Bullet", "Aufzählungszeichen")
    lists: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)


def _styles(root: ElementTree.Element | None) -> _Styles:
    styles = _Styles()
    if root is None:
        return styles
    # Own properties per paragraph style; level 0 means "explicitly no
    # heading" (outline level 9) and stops inheritance like a real level.
    own: dict[str, tuple[str | None, int | None, tuple[str | None, str | None] | None]] = {}
    for style in root.findall(f'{_W}style'):
        if style.get(f'{_W}type') != 'paragraph':
            continue
        style_id = style.get(f'{_W}styleId')
        if not style_id:
            continue
        name = (_attr(style.find(f'{_W}name')) or '').strip()
        outline = small_int(_attr(style.find(f'{_W}pPr/{_W}outlineLvl')), 9)
        level: int | None = None
        if outline is not None:
            level = outline + 1 if outline < 9 else 0
        elif match := _HEADING_NAME_RE.match(name):
            level = int(match.group(1))
        elif name.lower() in _TITLE_NAMES:
            level = 1
        num = style.find(f'{_W}pPr/{_W}numPr')
        numbering = (_attr(num.find(f'{_W}numId')), _attr(num.find(f'{_W}ilvl'))) if num is not None else None
        own[style_id] = (_attr(style.find(f'{_W}basedOn')), level, numbering)
    # Resolve along basedOn: a custom style based on "heading 2" is a
    # heading, one based on "List Bullet" a list item. Each chain is walked
    # once (memoised), cycles end it.
    resolved: dict[str, tuple[int | None, tuple[str | None, str | None] | None]] = {}
    for style_id in own:
        path: list[str] = []
        seen: set[str] = set()
        current: str | None = style_id
        while current in own and current not in resolved and current not in seen:
            seen.add(current)
            path.append(current)
            current = own[current][0]
        inherited = resolved.get(current or '', (None, None)) if current not in seen else (None, None)
        for item in reversed(path):
            _, level, numbering = own[item]
            inherited = (inherited[0] if level is None else level, inherited[1] if numbering is None else numbering)
            resolved[item] = inherited
    for style_id, (level, numbering) in resolved.items():
        if level:
            styles.headings[style_id] = min(level, 6)
        if numbering is not None:
            styles.lists[style_id] = numbering
    return styles


@dataclass
class _Numbering:
    """numbering.xml, resolved on lookup (a document can define thousands
    of lists over one definition; nothing is multiplied out)."""

    levels: dict[str, dict[int, str]] = field(default_factory=dict)  # abstractNumId -> level -> numFmt
    style_links: dict[str, str] = field(default_factory=dict)  # list style -> abstractNumId defining it
    num_style_links: dict[str, str] = field(default_factory=dict)  # abstractNumId -> list style it uses
    nums: dict[str, str] = field(default_factory=dict)  # numId -> abstractNumId
    overrides: dict[tuple[str, int], str] = field(default_factory=dict)  # (numId, level) -> numFmt

    def ordered(self, num_id: str, level: int) -> bool:
        fmt = self.overrides.get((num_id, level))
        abstract = self.nums.get(num_id, '')
        if fmt is None:
            fmt = self.levels.get(abstract, {}).get(level)
        if fmt is None and abstract in self.num_style_links:
            linked = self.style_links.get(self.num_style_links[abstract], '')
            fmt = self.levels.get(linked, {}).get(level)
        return fmt not in (None, 'bullet', 'none')


def _level_formats(container: ElementTree.Element) -> dict[int, str]:
    formats: dict[int, str] = {}
    for level in container.findall(f'{_W}lvl'):
        index = small_int(_attr(level, 'ilvl') or '0', _MAX_LEVEL + 1)
        fmt = _attr(level.find(f'{_W}numFmt'))
        if index is not None and index <= _MAX_LEVEL and fmt:
            formats[index] = fmt
    return formats


def _numbering(root: ElementTree.Element | None) -> _Numbering:
    numbering = _Numbering()
    if root is None:
        return numbering
    for abstract in root.findall(f'{_W}abstractNum'):
        abstract_id = _attr(abstract, 'abstractNumId') or ''
        numbering.levels[abstract_id] = _level_formats(abstract)
        if (link := _attr(abstract.find(f'{_W}styleLink'))) is not None:
            numbering.style_links.setdefault(link, abstract_id)
        if (link := _attr(abstract.find(f'{_W}numStyleLink'))) is not None:
            numbering.num_style_links[abstract_id] = link
    for num in root.findall(f'{_W}num'):
        num_id = _attr(num, 'numId') or ''
        numbering.nums[num_id] = _attr(num.find(f'{_W}abstractNumId')) or ''
        for override in num.findall(f'{_W}lvlOverride'):
            for index, fmt in _level_formats(override).items():
                numbering.overrides[(num_id, index)] = fmt
    return numbering


@dataclass
class _Context:
    package: Package
    relationships: dict[str, tuple[str, str]]
    styles: _Styles
    numbering: _Numbering
    images: int = 0


def _symbol(sym: ElementTree.Element) -> str:
    char, font = _attr(sym, 'char') or '', (_attr(sym, 'font') or '').lower()
    if not char or len(char) > 6 or not all(c in '0123456789abcdefABCDEF' for c in char):
        return ''
    code = int(char, 16)
    if 0xF000 <= code <= 0xF0FF:
        code -= 0xF000
    if font == 'symbol':
        return _SYMBOL.get(code, chr(code) if 0x20 <= code < 0x7F else '')
    if font.startswith(('wingdings', 'webdings')) or 0xE000 <= code <= 0xF8FF or code < 0x20 or code > 0x10FFFF:
        return ''  # pictographs and private-use code points have no text
    return chr(code)


@dataclass
class _Scan:
    """One pass over a paragraph: its text and what is anchored in it."""

    parts: list[str] = field(default_factory=list)
    text_boxes: list[ElementTree.Element] = field(default_factory=list)
    graphics: list[ElementTree.Element] = field(default_factory=list)
    images: int = 0


def _scan(element: ElementTree.Element) -> _Scan:
    scan = _Scan()
    stack: list[ElementTree.Element | str] = list(reversed(element))
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            scan.parts.append(node)
            continue
        tag = node.tag
        if tag in _SKIPPED or tag == f'{_W}p':
            continue
        if tag in (f'{_W}t', f'{M}t'):
            scan.parts.append(node.text or '')
        elif tag in (f'{_W}tab', f'{_W}ptab'):
            scan.parts.append(' ')
        elif tag in (f'{_W}br', f'{_W}cr'):
            scan.parts.append('\n')
        elif tag == f'{_W}noBreakHyphen':
            scan.parts.append('-')
        elif tag == f'{_W}sym':
            scan.parts.append(_symbol(node))
        elif tag == f'{_W}txbxContent':
            scan.text_boxes.append(node)
        elif tag == f'{_W}r' and _on(node.find(f'{_W}rPr/{_W}vanish')):
            continue  # hidden text
        else:
            if tag == f'{_A}graphicData':
                # A chart or SmartArt reference; Word 2010+ also puts text
                # boxes (wps:wsp/wps:txbx/w:txbxContent) in here.
                scan.graphics.append(node)
            elif tag in (f'{_W}drawing', f'{_W}pict', f'{_W}object'):
                scan.images += 1
            stack.extend(reversed(node))
            if tag in MATH_MARKERS:
                stack.append(MATH_MARKERS[tag])
    return scan


def _anchored(scan: _Scan, context: _Context) -> list[str | ListItem]:
    """Blocks of the text boxes, charts and SmartArt in a paragraph."""
    blocks: list[str | ListItem] = []
    for box in scan.text_boxes:
        blocks.extend(_blocks(box, context))
    for data in scan.graphics:
        blocks.extend(graphic_blocks(context.package, data, context.relationships) or [])
    return blocks


def _list_item(properties: ElementTree.Element | None, style_id: str | None, context: _Context) -> tuple[str, int] | None:
    numbering = properties.find(f'{_W}numPr') if properties is not None else None
    style_numbering = context.styles.lists.get(style_id or '')
    if numbering is None and style_numbering is None:
        return None
    # The paragraph's own numPr wins; a missing part comes from its style.
    style_num_id, style_ilvl = style_numbering or (None, None)
    num_id = (_attr(numbering.find(f'{_W}numId')) if numbering is not None else None) or style_num_id or ''
    ilvl = (_attr(numbering.find(f'{_W}ilvl')) if numbering is not None else None) or style_ilvl
    if num_id in ('', '0'):  # numId 0 switches numbering off
        return None
    depth = small_int(ilvl, _MAX_LEVEL) or 0
    return ('1.' if context.numbering.ordered(num_id, depth) else '-'), depth


def _paragraph(element: ElementTree.Element, context: _Context) -> list[str | ListItem]:
    scan = _scan(element)
    context.images += scan.images
    anchored = _anchored(scan, context)
    lines = clean_lines(''.join(scan.parts))
    if not lines:
        return anchored
    properties = element.find(f'{_W}pPr')
    style_id = _attr(properties.find(f'{_W}pStyle')) if properties is not None else None
    level = context.styles.headings.get(style_id or '')
    outline = small_int(_attr(properties.find(f'{_W}outlineLvl')) if properties is not None else None, 9)
    if outline is not None:
        # Level 9 is "body text": an explicit way to switch a heading off.
        level = min(outline + 1, 6) if outline < 9 else None
    text = ' '.join(lines)
    if level:
        return [heading(level, text), *anchored]
    item = _list_item(properties, style_id, context)
    if item is not None:
        marker, depth = item
        return [ListItem(depth, marker, text), *anchored]
    return [paragraph(lines), *anchored]


def _plain_texts(container: ElementTree.Element, context: _Context, extra: list[str | ListItem]) -> list[str]:
    """Text of every paragraph in a cell, through nested tables and text
    boxes. Charts and SmartArt go to ``extra`` (a table cannot hold them)."""
    texts: list[str] = []
    for child in container:
        if child.tag == f'{_W}p':
            scan = _scan(child)
            context.images += scan.images
            texts.append(' '.join(clean_lines(''.join(scan.parts))))
            for box in scan.text_boxes:
                texts.extend(_plain_texts(box, context, extra))
            for data in scan.graphics:
                extra.extend(graphic_blocks(context.package, data, context.relationships) or [])
        elif child.tag in (f'{_W}tbl', f'{_W}tr', f'{_W}tc') or child.tag in _WRAPPERS:
            texts.extend(_plain_texts(child, context, extra))
        elif child.tag == f'{MC}AlternateContent':
            choice = alternate_choice(child)
            if choice is not None:
                texts.extend(_plain_texts(choice, context, extra))
    return [text for text in texts if text]


def _grid_offset(row: ElementTree.Element, name: str) -> int:
    return small_int(_attr(row.find(f'{_W}trPr/{_W}{name}')), MAX_TABLE_COLUMNS) or 0


def _table(table: ElementTree.Element, context: _Context) -> list[str | ListItem]:
    grid: list[tuple[int, list[tuple[ElementTree.Element, int, bool]], int]] = []
    for row in iter_children(table, f'{_W}tr', _WRAPPERS):
        cells: list[tuple[ElementTree.Element, int, bool]] = []
        for cell in iter_children(row, f'{_W}tc', _WRAPPERS):
            properties = cell.find(f'{_W}tcPr')
            span = small_int(_attr(properties.find(f'{_W}gridSpan')) if properties is not None else None, MAX_TABLE_COLUMNS)
            merged = properties.find(f'{_W}vMerge') if properties is not None else None
            # A vertically merged continuation cell repeats nothing.
            continued = merged is not None and _attr(merged) in (None, 'continue')
            cells.append((cell, max(span or 1, 1), continued))
        grid.append((_grid_offset(row, 'gridBefore'), cells, _grid_offset(row, 'gridAfter')))
    if not any(cells for _, cells, _ in grid):
        return []
    if all(before + sum(span for _, span, _ in cells) + after <= 1 for before, cells, after in grid):
        # A one-column table is a box around paragraphs (notes, frames).
        blocks: list[str | ListItem] = []
        for _, cells, _ in grid:
            for cell, _, continued in cells:
                if not continued:
                    blocks.extend(_blocks(cell, context))
        return blocks
    rows: list[list[str]] = []
    extra: list[str | ListItem] = []
    for before, cells, after in grid:
        texts = [''] * before
        for cell, span, continued in cells:
            texts.append('' if continued else table_cell(' '.join(_plain_texts(cell, context, extra))))
            # Padding stops at the column cap: a span must not multiply a row.
            texts.extend([''] * min(span - 1, max(MAX_TABLE_COLUMNS - len(texts), 0)))
        texts.extend([''] * min(after, max(MAX_TABLE_COLUMNS - len(texts), 0)))
        if any(texts):
            rows.append(texts)
    return ([markdown_table(context.package, rows)] if rows else []) + extra


def _blocks(container: ElementTree.Element, context: _Context) -> list[str | ListItem]:
    blocks: list[str | ListItem] = []
    for child in container:
        tag = child.tag
        if tag in (f'{_W}p', f'{M}oMathPara'):
            blocks.extend(_paragraph(child, context))
        elif tag == f'{_W}tbl':
            blocks.extend(_table(child, context))
        elif tag in _WRAPPERS:
            blocks.extend(_blocks(child, context))
        elif tag == f'{MC}AlternateContent':
            choice = alternate_choice(child)
            if choice is not None:
                blocks.extend(_blocks(choice, context))
        elif tag == f'{_W}altChunk':
            logger.warning('Word document embeds an altChunk (imported HTML/RTF); its content is not converted')
    return blocks


def docx_to_markdown(source: Path) -> str:
    """Markdown body of a .docx upload (no frontmatter)."""
    label = 'Word document'
    with open_package(source, label=label, suffix='.docx', required=_DOCUMENT, kind=label) as package:
        # Styles and numbering first: they are condensed into small tables
        # and their trees are dropped before the document is parsed.
        styles, numbering = _styles(package.xml(_STYLES)), _numbering(package.xml(_NUMBERING))
        document = package.xml(_DOCUMENT)
        context = _Context(package, package.relationships(_DOCUMENT), styles, numbering)
        body = document.find(f'{_W}body') if document is not None else None
        blocks = _blocks(body, context) if body is not None else []
    if not blocks:
        if context.images:
            raise RuntimeError(
                f'The Word document contains no text, only {context.images} image(s); '
                'export it as PDF to have it read by OCR'
            )
        raise RuntimeError('The Word document contains no text')
    return check_output(label, join_blocks(blocks) + '\n')
