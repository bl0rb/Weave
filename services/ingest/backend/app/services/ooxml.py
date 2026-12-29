"""Reading Office Open XML packages (.docx, .pptx) within a budget.

Shared by docx_document and pptx_document: package access, the drawing
parts both formats embed (charts, SmartArt), DrawingML text and Markdown
helpers.

Uploads are untrusted, so every limit is enforced here:

- before anything is parsed: a bounded number of members, and no XML part
  larger than ``MAX_PART_BYTES`` once inflated or with a deflate-bomb
  compression ratio; the same check again for every part actually read,
  whatever its name (relationships can point anywhere in the archive);
- while parsing: the inflated bytes of all parts read count against
  ``MAX_TOTAL_BYTES`` and their elements against ``MAX_ELEMENTS`` (memory
  follows the element count, not the bytes); a DOCTYPE is rejected (Office
  never writes one, and internal entities would amplify the input);
  elements nest at most ``MAX_DEPTH`` levels (bounds every recursive walk);
  a namespace URI has at most ``MAX_NAMESPACE_CHARS`` characters and a
  package at most ``MAX_NAMES`` different element and attribute names;
- while rendering: tables have at most ``MAX_TABLE_COLUMNS`` columns and a
  document at most ``MAX_TABLE_CELLS`` cells, charts at most
  ``MAX_CHART_ROWS`` rows and ``MAX_TABLE_COLUMNS - 1`` series, and the
  Markdown at most ``MAX_OUTPUT_CHARS`` characters. Every walk is linear in
  the number of elements.

Strict Open XML files (purl.oclc.org namespaces) are read like the usual
Transitional ones: their namespaces are mapped while parsing.

Text from the document is escaped where it would otherwise be read as
Markdown structure (``escape_line``): a paragraph "```" or "# 12 Personen"
must not open a code block or a heading in the knowledge chunker.
"""

from __future__ import annotations

import bisect
import posixpath
import re
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Self
from xml.etree import ElementTree
from xml.parsers import expat

MAX_MEMBERS = 10_000
MAX_PART_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
# Real Office XML compresses about 5-20:1; a deflate bomb about 1000:1.
MAX_COMPRESSION_RATIO = 200
_RATIO_FLOOR_BYTES = 1024 * 1024
# Word writes about 2-5 elements per word, so this admits documents of several
# hundred thousand words. An element costs a few hundred bytes as a tree:
# a crafted file peaks at about 800 MB before it is refused -- below what an
# OCR conversion in the same worker uses.
MAX_ELEMENTS = 2_000_000
# Word and PowerPoint nest far less (a table in a table in a text box is
# still below 100 levels).
MAX_DEPTH = 256
MAX_NAMESPACE_CHARS = 256
MAX_NAMES = 50_000
PARSE_CHUNK = 16 * 1024
MAX_TABLE_COLUMNS = 64
MAX_TABLE_CELLS = 1_000_000
MAX_OUTPUT_CHARS = 64 * 1024 * 1024
# A chart table is for retrieval, not a data dump.
MAX_CHART_ROWS = 200
_MAX_POINT_CHARS = 1_000
_MAX_CATEGORY_GROUPS = 8
_MAX_NUMBER_FORMAT_CHARS = 255
_MAX_SMARTART_DEPTH = 8

A = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
MC = '{http://schemas.openxmlformats.org/markup-compatibility/2006}'
M = '{http://schemas.openxmlformats.org/officeDocument/2006/math}'
C = '{http://schemas.openxmlformats.org/drawingml/2006/chart}'
DGM = '{http://schemas.openxmlformats.org/drawingml/2006/diagram}'
CX = '{http://schemas.microsoft.com/office/drawing/2014/chartex}'
_REL = '{http://schemas.openxmlformats.org/package/2006/relationships}Relationship'

_STRICT_PREFIX = '{http://purl.oclc.org/ooxml/'
_STRICT_RE = re.compile(r'^\{http://purl\.oclc\.org/ooxml/([^/}]+)/([^}]+)\}')
_WHITESPACE_RE = re.compile(r'[ \t ]+')

# Equations (OMML): the text is linearised, with ^ before a superscript, _
# before a subscript and / before a denominator ("E=mc^2", "a/b").
MATH_MARKERS = {f'{M}sup': '^', f'{M}sub': '_', f'{M}den': '/'}


def _transitional(name: str) -> str:
    """{http://purl.oclc.org/ooxml/drawingml/main}p ->
    {http://schemas.openxmlformats.org/drawingml/2006/main}p"""
    if not name.startswith(_STRICT_PREFIX):
        return name
    return _STRICT_RE.sub(r'{http://schemas.openxmlformats.org/\1/2006/\2}', name, count=1)


class _Rejected(ValueError):
    pass


class BoundedBuilder(ElementTree.TreeBuilder):
    def __init__(self, names: set[str] | None = None) -> None:
        super().__init__()
        self._names = set() if names is None else names
        self._depth = 0

    def start_ns(self, prefix: str, uri: str) -> None:
        if len(uri) > MAX_NAMESPACE_CHARS:
            raise _Rejected(f'a namespace URI is longer than {MAX_NAMESPACE_CHARS} characters')

    def start(self, tag: str, attrs: dict[str, str]) -> ElementTree.Element:
        self._depth += 1
        if self._depth > MAX_DEPTH:
            raise _Rejected(f'elements nested deeper than {MAX_DEPTH} levels')
        self._names.add(tag)
        self._names.update(attrs)
        if len(self._names) > MAX_NAMES:
            raise _Rejected(f'more than {MAX_NAMES} different element and attribute names')
        return super().start(tag, attrs)

    def end(self, tag: str) -> ElementTree.Element:
        self._depth -= 1
        return super().end(tag)


class _Builder(BoundedBuilder):
    """BoundedBuilder that refuses DTDs, bounds the element count and maps
    Strict namespaces to Transitional ones."""

    def __init__(self, package: Package) -> None:
        super().__init__(package.xml_names)
        self._package = package

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise _Rejected('a DOCTYPE is not allowed in an Office document')

    def start(self, tag: str, attrs: dict[str, str]) -> ElementTree.Element:
        self._package.elements += 1
        if self._package.elements > MAX_ELEMENTS:
            raise too_large(self._package.label)
        if tag.startswith(_STRICT_PREFIX) or any(key.startswith(_STRICT_PREFIX) for key in attrs):
            tag = _transitional(tag)
            attrs = {_transitional(key): value for key, value in attrs.items()}
        return super().start(tag, attrs)

    def end(self, tag: str) -> ElementTree.Element:
        return super().end(_transitional(tag))


def parse_xml(chunks: Iterable[bytes | str], builder: BoundedBuilder) -> ElementTree.Element:
    parser = expat.ParserCreate(namespace_separator='}')
    parser.buffer_text = True
    names: dict[str, str] = {}

    def qualified(name: str) -> str:
        if '}' not in name:
            return name
        return names.setdefault(name, f'{{{name}')

    def start(tag: str, attrs: dict[str, str]) -> None:
        builder.start(qualified(tag), {qualified(key): value for key, value in attrs.items()})

    def end(tag: str) -> None:
        builder.end(qualified(tag))

    def undefined_entity(text: str) -> None:
        if text.startswith('&'):
            raise ElementTree.ParseError(f'undefined entity {text}')

    parser.StartNamespaceDeclHandler = lambda prefix, uri: builder.start_ns(prefix or '', uri or '')
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    parser.CommentHandler = lambda _text: None
    parser.ProcessingInstructionHandler = lambda _target, _text: None
    parser.DefaultHandlerExpand = undefined_entity
    if hasattr(builder, 'doctype'):
        parser.StartDoctypeDeclHandler = lambda name, system, pubid, _internal: builder.doctype(name, pubid, system)
    try:
        for chunk in chunks:
            parser.Parse(chunk)
        parser.Parse(b'', True)
    except expat.ExpatError as exc:
        raise ElementTree.ParseError(str(exc)) from exc
    return builder.close()


def too_large(label: str) -> RuntimeError:
    return RuntimeError(f'{label} is too large to convert')


def _over_budget(info: zipfile.ZipInfo) -> bool:
    return info.file_size > MAX_PART_BYTES or (
        info.file_size > _RATIO_FLOOR_BYTES and info.file_size > max(info.compress_size, 1) * MAX_COMPRESSION_RATIO
    )


class Package:
    """An opened, budget-checked package. Use as a context manager."""

    def __init__(self, archive: zipfile.ZipFile, label: str):
        self._archive = archive
        self.label = label
        self._names = {info.filename for info in archive.infolist()}
        self._read_bytes = 0
        self._cells = 0
        self.elements = 0
        self.xml_names: set[str] = set()
        # Per-package memo for parts read by many others (slide layouts).
        self.cache: dict[str, object] = {}

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._archive.close()

    def has(self, name: str | None) -> bool:
        return bool(name) and name in self._names

    def xml(self, name: str | None) -> ElementTree.Element | None:
        """Root element of a part, None when the package lacks it."""
        if not name or name not in self._names:
            return None
        info = self._archive.getinfo(name)
        self._read_bytes += info.file_size
        if _over_budget(info) or self._read_bytes > MAX_TOTAL_BYTES:
            raise too_large(self.label)
        # zipfile never inflates a member past its declared size (and fails
        # on a CRC mismatch), so the budget above bounds what is parsed.
        try:
            with self._archive.open(info) as stream:
                return parse_xml(iter(lambda: stream.read(PARSE_CHUNK), b''), _Builder(self))
        except (ElementTree.ParseError, _Rejected, LookupError, ValueError) as exc:
            # LookupError/ValueError: an unknown or unusable declared encoding.
            raise RuntimeError(f'{self.label} XML is not readable ({name}): {exc}') from exc
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, OSError, EOFError) as exc:
            # NotImplementedError: a compression method zipfile cannot inflate.
            raise RuntimeError(f'{self.label} archive is damaged ({name}): {exc}') from exc

    def relationships(self, part: str) -> dict[str, tuple[str, str]]:
        """``rId -> (type, part name)`` of a part's internal relationships."""
        directory, filename = posixpath.split(part)
        root = self.xml(posixpath.join(directory, '_rels', f'{filename}.rels'))
        if root is None:
            return {}
        out: dict[str, tuple[str, str]] = {}
        for rel in root.iter(_REL):
            rel_id, target = rel.get('Id'), rel.get('Target')
            if not rel_id or not target or rel.get('TargetMode') == 'External':
                continue
            resolved = target.lstrip('/') if target.startswith('/') else posixpath.join(directory, target)
            out[rel_id] = (rel.get('Type') or '', posixpath.normpath(resolved))
        return out

    def charge_cells(self, count: int) -> None:
        self._cells += count
        if self._cells > MAX_TABLE_CELLS:
            raise too_large(self.label)


def open_package(source: Path, *, label: str, suffix: str, required: str, kind: str) -> Package:
    """Opens ``source`` after the budget check; ``required`` is the main
    part (word/document.xml, ppt/presentation.xml)."""
    try:
        archive = zipfile.ZipFile(source)
    except (zipfile.BadZipFile, OSError) as exc:
        raise RuntimeError(f'Not a readable {suffix} file: {exc}') from exc
    members = archive.infolist()
    if len(members) > MAX_MEMBERS or any(
        _over_budget(m) for m in members if m.filename.lower().endswith(('.xml', '.rels'))
    ):
        archive.close()
        raise too_large(label)
    if not any(m.filename == required for m in members):
        archive.close()
        raise RuntimeError(f'Not a {kind}: {required} is missing (an old binary format or a renamed file?)')
    return Package(archive, label)


# --- Markdown helpers -------------------------------------------------------


def small_int(value: str | None, maximum: int) -> int | None:
    """A non-negative integer attribute, capped at ``maximum``; None unless
    it is plain ASCII digits ("²" is a digit to str.isdigit, but not to
    int, and a 5000-digit value would exceed int's conversion limit)."""
    if not value or len(value) > 9 or not (value.isascii() and value.isdigit()):
        return None
    return min(int(value), maximum)


def clean_lines(text: str) -> list[str]:
    """Non-empty lines of ``text`` with runs of blanks collapsed."""
    lines = (_WHITESPACE_RE.sub(' ', line).strip() for line in text.split('\n'))
    return [line for line in lines if line]


# Line starts Markdown (and the knowledge chunker) would read as structure:
# headings, quotes, list markers, code fences, HTML/page markers, table
# rows and delimiter rows, thematic breaks and setext underlines.
_STRUCTURE_RE = re.compile(
    r'^(?:#{1,6}(?:[ \t]|$)|>|[-+*](?:[ \t]|$)|`{3,}|~{3,}|<|\||:?-+:?[ \t]*\||(?:[-*_][ \t]*){3,}$|=+[ \t]*$)'
)
_ORDERED_RE = re.compile(r'^(\d{1,9})([.)])(?:[ \t]|$)')


def escape_line(line: str) -> str:
    """``line`` as literal Markdown text (see the module docstring)."""
    ordered = _ORDERED_RE.match(line)
    if ordered:
        return line[: ordered.end(1)] + '\\' + line[ordered.end(1) :]
    if _STRUCTURE_RE.match(line):
        return '\\' + line
    return line


def paragraph(lines: list[str]) -> str:
    """A paragraph block; its line breaks stay hard breaks."""
    return '  \n'.join(escape_line(line) for line in lines)


def heading(level: int, text: str) -> str:
    if text.endswith('#'):
        # A trailing "#" would be read as the heading's closing sequence.
        text = text[:-1] + '\\#'
    return f'{"#" * level} {text}'


@dataclass(frozen=True)
class ListItem:
    """A list item block; join_blocks indents it under the open items."""

    depth: int
    marker: str  # '-' or '1.'
    text: str


def table_cell(text: str) -> str:
    return ' '.join(text.split()).replace('|', '\\|')


def markdown_table(package: Package, rows: list[list[str]]) -> str:
    """GFM table, first row as header. Rows are padded to the widest; past
    MAX_TABLE_COLUMNS the remaining cells are joined into the last column
    (no text is lost, but a crafted row cannot widen every other row)."""
    rows = [
        row[: MAX_TABLE_COLUMNS - 1] + [' '.join(cell for cell in row[MAX_TABLE_COLUMNS - 1 :] if cell)]
        if len(row) > MAX_TABLE_COLUMNS else row
        for row in rows
    ]
    width = max(len(row) for row in rows)
    package.charge_cells(width * len(rows))
    rows = [row + [''] * (width - len(row)) for row in rows]
    lines = ['| ' + ' | '.join(rows[0]) + ' |', '| ' + ' | '.join(['---'] * width) + ' |']
    lines.extend('| ' + ' | '.join(row) + ' |' for row in rows[1:])
    return '\n'.join(lines)


def join_blocks(blocks: list[str | ListItem]) -> str:
    """Markdown blocks joined by a blank line; consecutive list items form
    one list, each indented by the marker widths of its open parents (an
    item under "1. " needs three spaces, under "- " two)."""
    out: list[str] = []
    widths: list[int] = []
    previous_item = False
    for block in blocks:
        if isinstance(block, ListItem):
            # A level cannot be skipped: an item opens at most one level
            # below the last one.
            depth = min(block.depth, len(widths)) if previous_item else 0
            line = f'{" " * sum(widths[:depth])}{block.marker} {escape_line(block.text)}'
            widths = widths[:depth] + [len(block.marker) + 1]
            if out:
                out.append('\n' if previous_item else '\n\n')
            out.append(line)
            previous_item = True
        else:
            if out:
                out.append('\n\n')
            out.append(block)
            widths, previous_item = [], False
    return ''.join(out)


def check_output(label: str, markdown: str) -> str:
    if len(markdown) > MAX_OUTPUT_CHARS:
        raise too_large(label)
    return markdown


# --- DrawingML text ---------------------------------------------------------


def drawing_paragraph_lines(paragraph_element: ElementTree.Element) -> list[str]:
    """Lines of one a:p: runs, fields and equations joined, a:br a line
    break. Reads the first mc:Choice only (the fallback repeats it as a
    picture or text) and does not descend into a nested a:p (invalid, but
    it would make the walk over nested paragraphs quadratic)."""
    parts: list[str] = []
    stack: list[ElementTree.Element | str] = list(reversed(paragraph_element))
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            parts.append(node)
            continue
        tag = node.tag
        if tag in (f'{A}t', f'{M}t'):
            parts.append(node.text or '')
        elif tag == f'{A}br':
            parts.append('\n')
        elif tag not in (f'{A}p', f'{MC}Fallback'):
            stack.extend(reversed(node))
            if tag in MATH_MARKERS:
                stack.append(MATH_MARKERS[tag])
    return clean_lines(''.join(parts))


def drawing_text_lines(container: ElementTree.Element | None) -> list[str]:
    """Lines of the a:p children of a text body (txBody, rich, dgm:t)."""
    if container is None:
        return []
    lines: list[str] = []
    for paragraph_element in container.findall(f'{A}p'):
        lines.extend(drawing_paragraph_lines(paragraph_element))
    return lines


def alternate_choice(element: ElementTree.Element) -> ElementTree.Element | None:
    """The first mc:Choice of an mc:AlternateContent: the full content (the
    fallback is a picture or a copy of it for older readers)."""
    return element.find(f'{MC}Choice')


# --- Charts and SmartArt (graphicData of a pptx graphicFrame or a docx drawing) ---


def graphic_blocks(
    package: Package, data: ElementTree.Element, relationships: dict[str, tuple[str, str]]
) -> list[str | ListItem] | None:
    """Blocks of a chart or SmartArt a:graphicData refers to; None when the
    graphic is neither (a picture, an OLE object)."""
    smartart = data.find(f'{DGM}relIds')
    if smartart is not None:
        return smartart_blocks(package, _target(relationships, smartart.get(f'{R}dm')))
    chart = data.find(f'{C}chart')
    if chart is not None:
        return chart_blocks(package, _target(relationships, chart.get(f'{R}id')))
    chartex = data.find(f'{CX}chart')
    if chartex is not None:
        return chartex_blocks(package, _target(relationships, chartex.get(f'{R}id')))
    return None


def _target(relationships: dict[str, tuple[str, str]], rel_id: str | None) -> str | None:
    target = relationships.get(rel_id or '')
    return target[1] if target else None


def smartart_blocks(package: Package, part: str | None) -> list[str | ListItem]:
    """Node texts as a nested list, in diagram order: the parent-child
    connections (parOf) of the data model, children by srcOrd. Without
    connections, the stored order."""
    data = package.xml(part)
    points = data.find(f'{DGM}ptLst') if data is not None else None
    if points is None:
        return []
    texts: dict[str, str] = {}
    roots: list[str] = []
    for point in points.findall(f'{DGM}pt'):
        model_id, kind = point.get('modelId') or '', point.get('type', 'node')
        if kind == 'doc':
            roots.append(model_id)
        elif kind in ('node', 'asst'):
            # Content nodes and assistants (org charts); presentation
            # points and transitions carry no text.
            texts[model_id] = ' '.join(drawing_text_lines(point.find(f'{DGM}t')))
    children: dict[str, list[tuple[int, str]]] = {}
    connections = data.find(f'{DGM}cxnLst')
    for connection in connections.findall(f'{DGM}cxn') if connections is not None else ():
        if connection.get('type', 'parOf') != 'parOf':
            continue
        order = small_int(connection.get('srcOrd'), 10**9) or 0
        children.setdefault(connection.get('srcId') or '', []).append((order, connection.get('destId') or ''))
    blocks: list[str | ListItem] = []
    seen: set[str] = set()
    # Depth-first from the document point; depth counts content levels.
    stack: list[tuple[str, int]] = [(root, -1) for root in reversed(roots)]
    while stack:
        model_id, depth = stack.pop()
        if model_id in seen:
            continue
        seen.add(model_id)
        if texts.get(model_id):
            blocks.append(ListItem(min(depth, _MAX_SMARTART_DEPTH), '-', texts[model_id]))
        child_depth = depth + 1 if model_id in texts else depth
        stack.extend((child, max(child_depth, 0)) for _, child in sorted(children.get(model_id, []), reverse=True))
    # Nodes the connections do not reach (no cxnLst, or a broken one).
    blocks.extend(ListItem(0, '-', text) for model_id, text in texts.items() if text and model_id not in seen)
    return blocks


_FORMAT_LITERALS_RE = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.')
_DATE_FORMAT_RE = re.compile(r'[dy]|m{3,}|(?:^|[^h:])m{1,2}[/.\- ]|^m{1,2}$')


def _formatted(text: str, number_format: str | None, date1904: bool) -> str:
    """A cached chart value as the chart shows it: dates (a serial day
    number with a date format) as ISO dates, percentages with %."""
    if not number_format:
        return text
    fmt = _FORMAT_LITERALS_RE.sub('', number_format[:_MAX_NUMBER_FORMAT_CHARS]).lower().strip()
    if fmt in ('general', 'standard', '@'):
        return text
    try:
        value = float(text)
    except ValueError:
        return text
    if '%' in fmt:
        return f'{value * 100:g}%'
    if not _DATE_FORMAT_RE.search(fmt) or not 0 < value < 2_958_466:
        return text
    day = (date(1904, 1, 1) if date1904 else date(1899, 12, 30)) + timedelta(days=int(value))
    if 'd' in fmt or 'y' not in fmt:
        return day.isoformat()
    return f'{day:%Y-%m}' if 'm' in fmt else str(day.year)


def _points(
    container: ElementTree.Element | None, point_tag: str, value_tag: str, date1904: bool = False
) -> dict[int, str]:
    points: dict[int, str] = {}
    if container is None:
        return points
    format_code = container.find(f'{C}formatCode')
    default_format = format_code.text if format_code is not None else None
    for point in container.findall(point_tag):
        index = small_int(point.get('idx'), 10**9)
        value = point.find(value_tag) if value_tag else point
        if index is not None and value is not None and value.text is not None:
            text = value.text[:_MAX_POINT_CHARS]
            points[index] = table_cell(_formatted(text, point.get('formatCode') or default_format, date1904))
    return points


def _cache(reference: ElementTree.Element | None) -> ElementTree.Element | None:
    """The point container under c:tx/c:cat/c:val/...: strRef/strCache,
    numRef/numCache or an inline strLit/numLit."""
    if reference is None:
        return None
    for path in (f'{C}strRef/{C}strCache', f'{C}numRef/{C}numCache', f'{C}strLit', f'{C}numLit'):
        found = reference.find(path)
        if found is not None:
            return found
    return None


def _categories(reference: ElementTree.Element | None, date1904: bool) -> dict[int, str]:
    """Category labels of the first MAX_CHART_ROWS points."""
    if reference is None:
        return {}
    levels = reference.findall(f'{C}multiLvlStrRef/{C}multiLvlStrCache/{C}lvl')
    if not levels:
        return _points(_cache(reference), f'{C}pt', f'{C}v', date1904)
    # Multi-level categories: the first level holds the leaves, every
    # further one the outer groups, each keyed at the index it starts at.
    leaves = _points(levels[0], f'{C}pt', f'{C}v')
    outer = []
    for level in levels[1 : _MAX_CATEGORY_GROUPS + 1]:
        groups = sorted(_points(level, f'{C}pt', f'{C}v').items())
        outer.append(([start for start, _ in groups], [label for _, label in groups]))
    labels: dict[int, str] = {}
    for index in sorted(leaves)[:MAX_CHART_ROWS]:
        names = []
        for starts, group_labels in reversed(outer):
            position = bisect.bisect_right(starts, index) - 1
            if position >= 0 and group_labels[position]:
                names.append(group_labels[position])
        prefix = ' / '.join(names)[:_MAX_POINT_CHARS]
        labels[index] = f'{prefix} / {leaves[index]}' if prefix else leaves[index]
    return labels


def _chart_table(package: Package, categories: dict[int, str], series: list[tuple[str, dict[int, str]]]) -> list[str]:
    indices = sorted(set(categories) | {index for _, values in series for index in values})[:MAX_CHART_ROWS]
    if not series or not indices:
        return []
    rows = [['Kategorie', *(name for name, _ in series)]]
    rows.extend([categories.get(index, str(index + 1)), *(values.get(index, '') for _, values in series)] for index in indices)
    return [markdown_table(package, rows)]


def chart_blocks(package: Package, part: str | None) -> list[str | ListItem]:
    """Title and a table of the cached category/series values of a chart."""
    space = package.xml(part)
    chart = space.find(f'{C}chart') if space is not None else None
    if chart is None:
        return []
    date1904 = space.find(f'{C}date1904') is not None and space.find(f'{C}date1904').get('val') in ('1', 'true')
    blocks: list[str | ListItem] = []
    title = chart.find(f'{C}title/{C}tx')
    title_text = ' '.join(drawing_text_lines(title.find(f'{C}rich'))) if title is not None else ''
    if title is not None and not title_text:
        title_text = ' '.join(_points(_cache(title), f'{C}pt', f'{C}v').values())
    if title_text:
        blocks.append(f'**Diagramm: {title_text}**')
    categories: dict[int, str] = {}
    series: list[tuple[str, dict[int, str]]] = []
    plot = chart.find(f'{C}plotArea')
    for ser in (ser for kind in (plot if plot is not None else ()) for ser in kind.findall(f'{C}ser')):
        if len(series) >= MAX_TABLE_COLUMNS - 1:
            break
        values = _points(_cache(ser.find(f'{C}val')), f'{C}pt', f'{C}v', date1904) or _points(
            _cache(ser.find(f'{C}yVal')), f'{C}pt', f'{C}v', date1904
        )
        if not values:
            continue
        name_element = ser.find(f'{C}tx')
        name = ' '.join(_points(_cache(name_element), f'{C}pt', f'{C}v').values())
        if not name and name_element is not None and name_element.find(f'{C}v') is not None:
            name = (name_element.find(f'{C}v').text or '')[:_MAX_POINT_CHARS]  # a literal name
        categories = categories or _categories(ser.find(f'{C}cat'), date1904) or _categories(ser.find(f'{C}xVal'), date1904)
        series.append((table_cell(name) or f'Reihe {len(series) + 1}', values))
    blocks.extend(_chart_table(package, categories, series))
    return blocks


def chartex_blocks(package: Package, part: str | None) -> list[str | ListItem]:
    """Office 2016 charts (waterfall, treemap, sunburst, funnel, histogram,
    box & whisker): title and the cached data of chartEx."""
    space = package.xml(part)
    if space is None:
        return []
    blocks: list[str | ListItem] = []
    title = space.find(f'{CX}chart/{CX}title/{CX}tx')
    if title is not None:
        text = ' '.join(drawing_text_lines(title.find(f'{CX}rich'))) or ' '.join(
            (value.text or '').strip() for value in title.iter(f'{CX}v')
        )
        if text.strip():
            blocks.append(f'**Diagramm: {" ".join(text.split())[:_MAX_POINT_CHARS]}**')
    names = {
        series.find(f'{CX}dataId').get('val'): ' '.join(v.text or '' for v in series.iter(f'{CX}v')).strip()[:_MAX_POINT_CHARS]
        for series in space.iter(f'{CX}series')
        if series.find(f'{CX}dataId') is not None
    }
    categories: dict[int, str] = {}
    columns: list[tuple[str, dict[int, str]]] = []
    for data in space.findall(f'{CX}chartData/{CX}data'):
        string_level = data.find(f'{CX}strDim/{CX}lvl')
        if string_level is not None and not categories:
            categories = _points(string_level, f'{CX}pt', '')
        for number, dimension in enumerate(data.findall(f'{CX}numDim'), start=1):
            if len(columns) >= MAX_TABLE_COLUMNS - 1:
                break
            values = _points(dimension.find(f'{CX}lvl'), f'{CX}pt', '')
            name = names.get(data.get('id')) or f'Reihe {len(columns) + 1}'
            columns.append((table_cell(name if number == 1 else f'{name} ({dimension.get("type", number)})'), values))
    blocks.extend(_chart_table(package, categories, columns))
    return blocks


def iter_children(element: ElementTree.Element, tag: str, wrappers: frozenset[str]) -> Iterator[ElementTree.Element]:
    """Children named ``tag``, looking through wrapper elements (content
    controls, custom XML, alternate content)."""
    for child in element:
        if child.tag == tag:
            yield child
        elif child.tag in wrappers:
            yield from iter_children(child, tag, wrappers)
        elif child.tag == f'{MC}AlternateContent':
            choice = alternate_choice(child)
            if choice is not None:
                yield from iter_children(choice, tag, wrappers)
