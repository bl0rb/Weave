import base64
import contextvars
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import html
import importlib.util
import json as _json
import logging
import math
import platform
import re
import statistics
import threading
import time
import zipfile
from email.utils import parsedate_to_datetime
from io import BytesIO
from xml.parsers import expat
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast

from celery.exceptions import SoftTimeLimitExceeded
from fastapi import HTTPException, status
from pypdf import PdfReader, PdfWriter
from sqlalchemy import select
from sqlalchemy.orm import Session
import yaml

from app.core.config import settings
from app.database import session as db_session
from app.models.models import Job, RuntimeSetting, VlConnection
from app.services import job_attempts, ppstructure_pipeline
from app.services import safe_fetch as safe_fetch_module
from app.services.quality_gate import evaluate_document_quality
from app.services.form_latex import normalize_form_latex
from app.services.field_validation import validate_document
from app.services.mail_ingest import (
    MailParseError,
    _parse_bytes as _parse_eml_bytes,
    _walk_tree,
    _extract_envelope,
)

if TYPE_CHECKING:
    from app.services.transcript_refine import TranscriptRefinement

logger = logging.getLogger(__name__)

# Exceptions that must leave convert_to_markdown_with_details unchanged: no
# pypdf/spreadsheet fallback, no "skipped" attachment, no RuntimeError
# wrapping. Celery's soft time limit is an Exception subclass, so without
# this every broad except below would catch it -- a PDF over the limit then
# ended FINISHED with pypdf text instead of FAILED (process_job,
# app/workers/tasks.py, turns it into a readable failure).
class ConversionCancelled(Exception):
    """The job's claim is gone (deleted, cancelled or taken over) --
    process_job would discard the result anyway, so the conversion stops at
    the next page or chunk instead of paying for the rest."""


_NEVER_FALLBACK: tuple[type[BaseException], ...] = (SoftTimeLimitExceeded, ConversionCancelled)

# The cancel event of the running conversion (set by process_job's
# heartbeat once the claim is gone). A context variable rather than an
# argument threaded through every helper; a nested conversion (a mail
# attachment) inherits it.
_CANCEL_EVENT: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    'weave_conversion_cancel', default=None,
)


def _raise_if_cancelled() -> None:
    event = _CANCEL_EVENT.get()
    if event is not None and event.is_set():
        raise ConversionCancelled('the job is no longer claimed by this worker')


def _retry_wait(seconds: float) -> None:
    """A retry pause that ends at once when the conversion is cancelled."""
    event = _CANCEL_EVENT.get()
    if event is None:
        _sleep(seconds)
        return
    if event.wait(seconds):
        raise ConversionCancelled('the job is no longer claimed by this worker')

# Row in runtime_settings (app/models/models.py) holding the admin's choices.
_RUNTIME_SETTINGS_KEY = 'paddle'
_RUNTIME_SETTINGS_CACHE_SECONDS = 10
_runtime_settings_cache: tuple[float, dict] | None = None
_DEFAULT_PROFILE_ID = 'ppocrv6_tiny'
_PDF_CHUNK_PAGE_SIZE = 6
_PADDLE_VL_PIPELINES: dict[tuple[str, str], object] = {}
_PDF_CHUNK_PAGE_SIZE_BY_PROFILE: dict[str, int] = {
    'ppocrv6_medium_structurev3': 2,
    'ppocrv6_medium': 2,
    'ppocrv6_small_structurev3': 4,
    'ppocrv6_small': 4,
    'ppocrv6_tiny_structurev3': 6,
    'ppocrv6_tiny': 8,
    # OpenAI vision: always 1 page per request (vision API constraint)
    'openai_vision': 1,
}

_PADDLE_PROFILES: dict[str, dict[str, str]] = {
    'ppocrv6_tiny': {
        'value': 'ppocrv6_tiny',
        'label': 'PP-OCRv6 tiny det + rec',
        'description': 'Fastest OCR preset (det+rec) for CPU-first deployments with minimal memory usage.',
        'pipeline': 'ppstructurev3',
        'text_detection_model_name': 'PP-OCRv6_tiny_det',
        'text_recognition_model_name': 'PP-OCRv6_tiny_rec',
        'use_table_recognition': 'false',
    },
    'ppocrv6_tiny_structurev3': {
        'value': 'ppocrv6_tiny_structurev3',
        'label': 'PP-StructureV3 + PP-OCRv6 tiny det + rec',
        'description': 'Tiny det+rec with PP-StructureV3 layout parsing for tables/blocks.',
        'pipeline': 'ppstructurev3',
        'text_detection_model_name': 'PP-OCRv6_tiny_det',
        'text_recognition_model_name': 'PP-OCRv6_tiny_rec',
        'use_table_recognition': 'true',
    },
    'ppocrv6_small': {
        'value': 'ppocrv6_small',
        'label': 'PP-OCRv6 small det + rec',
        'description': 'Balanced OCR preset (det+rec) using the PP-OCRv6 small models.',
        'pipeline': 'ppstructurev3',
        'text_detection_model_name': 'PP-OCRv6_small_det',
        'text_recognition_model_name': 'PP-OCRv6_small_rec',
        'use_table_recognition': 'false',
    },
    'ppocrv6_small_structurev3': {
        'value': 'ppocrv6_small_structurev3',
        'label': 'PP-StructureV3 + PP-OCRv6 small det + rec',
        'description': 'Small det+rec with PP-StructureV3 for richer structured output.',
        'pipeline': 'ppstructurev3',
        'text_detection_model_name': 'PP-OCRv6_small_det',
        'text_recognition_model_name': 'PP-OCRv6_small_rec',
        'use_table_recognition': 'true',
    },
    'ppocrv6_medium': {
        'value': 'ppocrv6_medium',
        'label': 'PP-OCRv6 medium det + rec',
        'description': 'Higher-accuracy OCR preset (det+rec) with larger CPU footprint than small/tiny.',
        'pipeline': 'ppstructurev3',
        'text_detection_model_name': 'PP-OCRv6_medium_det',
        'text_recognition_model_name': 'PP-OCRv6_medium_rec',
        'use_table_recognition': 'false',
    },
    'ppocrv6_medium_structurev3': {
        'value': 'ppocrv6_medium_structurev3',
        'label': 'PP-StructureV3 + PP-OCRv6 medium det + rec',
        'description': 'Best structure quality preset: medium det+rec plus PP-StructureV3 for layouts/tables.',
        'pipeline': 'ppstructurev3',
        'text_detection_model_name': 'PP-OCRv6_medium_det',
        'text_recognition_model_name': 'PP-OCRv6_medium_rec',
        'use_table_recognition': 'true',
    },
    'paddlevl_1_6_0_9b': {
        'value': 'paddlevl_1_6_0_9b',
        'label': 'PaddleOCR-VL 1.6 (0.9B)',
        'description': 'Vision-language parsing profile for richer document understanding on GPU-enabled deployments.',
        'pipeline': 'paddlevl',
        'use_table_recognition': 'true',
        'text_detection_model_name': 'PaddleOCR-VL-1.6-0.9B',
        'text_recognition_model_name': 'PaddleOCR-VL-1.6-0.9B',
    },
    'openai_vision': {
        'value': 'openai_vision',
        'label': 'OpenAI-compatible Vision API',
        'description': 'Sends each PDF page as a base64 image to any OpenAI-compatible vision endpoint. Configure OPENAI_API_BASE_URL and OPENAI_API_BEARER_TOKEN.',
        'pipeline': 'openai_vision',
    },
}
# Every static preset is a 'kind': 'ocr' entry, set in one place rather than
# repeated per literal above -- distinguishes them from the 'kind': 'vl'
# entries get_paddle_capabilities appends per enabled VlConnection (see
# resolve_profile_selection / the 'vl:<connection_id>' profile_id contract).
for _profile in _PADDLE_PROFILES.values():
    _profile['kind'] = 'ocr'
del _profile

# Prefix marking a profile_id as "use this admin-configured VlConnection
# instead of a static preset" (value shape: 'vl:<connection_id>') -- see
# get_paddle_capabilities, resolve_profile_selection, and
# effective_pipeline_profile_id below; app/api/portal_benchmark.py's variant
# generation goes through resolve_profile_selection as well.
_VL_PROFILE_PREFIX = 'vl:'


def _default_runtime_settings() -> dict[str, str | int]:
    """`timeout_seconds` is not a setting: it reports the Celery soft
    time limit that actually stops a conversion
    (CELERY_TASK_SOFT_TIME_LIMIT_SECONDS). A stored value from before is
    ignored."""
    return {
        'default_profile': settings.paddle_default_profile,
        'timeout_seconds': int(settings.celery_task_soft_time_limit_seconds),
    }


def _load_runtime_settings(db: Session) -> dict:
    row = db.get(RuntimeSetting, _RUNTIME_SETTINGS_KEY)
    return dict(row.value) if row is not None and isinstance(row.value, dict) else {}


def _runtime_platform_label() -> str:
    return f"{platform.system().lower()}-{platform.machine().lower()}"


def _has_torch() -> bool:
    return importlib.util.find_spec('torch') is not None


def _has_paddle() -> bool:
    return importlib.util.find_spec('paddle') is not None


def _has_cuda() -> bool:
    try:
        import paddle  # noqa: PLC0415

        if paddle.is_compiled_with_cuda() and paddle.device.cuda.device_count() > 0:
            return True
    except Exception:
        pass

    try:
        import torch  # noqa: PLC0415
        return bool(torch.cuda.is_available())
    except Exception:
        return False


def _runtime_capability() -> dict:
    cuda_available = _has_cuda()
    info: dict = {
        'torch_available': _has_torch(),
        'paddle_available': _has_paddle(),
        'cuda_available': cuda_available,
        'selected_device': 'gpu' if cuda_available else 'cpu',
        'platform': _runtime_platform_label(),
    }
    if not cuda_available:
        info['no_cuda_reason'] = 'CUDA is unavailable in this deployment; OCR runtime will use CPU'
    return info


def get_runtime_capability() -> dict:
    return _runtime_capability()


def _paddleocr_available() -> bool:
    return importlib.util.find_spec('paddleocr') is not None


def is_paddle_available() -> bool:
    return _paddleocr_available()


def _fallback_pdf_to_markdown(source: Path) -> str:
    reader = PdfReader(str(source))
    sections: list[str] = []
    for index, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or '').strip()
        if not text:
            continue
        sections.append(f'## Page {index}\n\n{text}')

    if not sections:
        raise RuntimeError('PDF fallback extraction produced no text')
    return '\n\n'.join(sections)


def _pdf_page_count(source: Path) -> int:
    reader = PdfReader(str(source))
    return len(reader.pages)


def _to_markdown_table(headers: list[str], rows: list[list[str]]) -> str:
    if not headers:
        return ''
    header_line = '| ' + ' | '.join(headers) + ' |'
    divider_line = '| ' + ' | '.join(['---'] * len(headers)) + ' |'
    body_lines = ['| ' + ' | '.join(row) + ' |' for row in rows]
    return '\n'.join([header_line, divider_line, *body_lines])


# Spreadsheet budgets. An xlsx is a zip of XML that inflates
# ~1000:1, and pandas materialises every sheet as rows padded to the widest
# one (missing rows included), so a few-MiB upload can become GBs. Checked
# before pandas loads anything; far above any spreadsheet that still makes
# a readable document.
_XLSX_MAX_MEMBERS = 10_000
_XLSX_MAX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
# Per member above 1 MiB: real sheet XML stays well below, deflate bombs
# reach ~1000.
_XLSX_MAX_COMPRESSION_RATIO = 200
_SPREADSHEET_MAX_CELLS = 2_000_000
_XLSX_CELL_COLUMN_RE = re.compile(r'[A-Za-z]{1,3}')


class _GridTooLarge(Exception):
    pass


def _xlsx_sheet_grid(stream, budget: int) -> int:
    """Rows x widest row of one sheet XML, the grid pandas will build --
    counted with a bare expat parser (no tree), aborted as soon as it
    exceeds `budget`. Non-sheet XML has no spreadsheetml row/c: 0."""
    grid = {'rows': 0, 'cols': 0, 'col': 0}

    def start(name: str, attrs: dict) -> None:
        namespace, _, local = name.rpartition('}')
        if 'spreadsheetml' not in namespace or local not in ('row', 'c'):
            return
        ref = attrs.get('r', '')
        if local == 'row':
            # At most 10 digits: already beyond any budget, and int() of
            # a 5000-digit attribute would raise instead.
            digits = ref.lstrip('0')[:10] or '0'
            grid['rows'] = int(digits) if ref.isascii() and ref.isdigit() else grid['rows'] + 1
            grid['col'] = 0
        else:
            letters = _XLSX_CELL_COLUMN_RE.match(ref)
            if letters:
                grid['col'] = 0
                for char in letters.group(0).upper():
                    grid['col'] = grid['col'] * 26 + ord(char) - 64
            else:
                grid['col'] += 1
            grid['cols'] = max(grid['cols'], grid['col'])
        if grid['rows'] * grid['cols'] > budget:
            raise _GridTooLarge

    parser = expat.ParserCreate(namespace_separator='}')
    parser.StartElementHandler = start
    parser.ParseFile(stream)
    return grid['rows'] * grid['cols']


def _check_spreadsheet_budget(source: Path) -> None:
    too_large = RuntimeError(
        f'Spreadsheet is too large to convert (more than {_SPREADSHEET_MAX_CELLS} cells '
        f'or {_XLSX_MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MiB of sheet data)'
    )
    if source.suffix.lower() == '.xls':
        # BIFF is not compressed, but pandas pads every row to the widest
        # column; ragged_rows keeps this check itself to the real cells.
        import xlrd  # noqa: PLC0415

        try:
            book = xlrd.open_workbook(str(source), on_demand=True, ragged_rows=True)
        except xlrd.XLRDError as exc:
            raise RuntimeError(f'Spreadsheet could not be read: {exc}') from exc
        try:
            cells = 0
            for index in range(book.nsheets):
                sheet = book.sheet_by_index(index)
                cells += sheet.nrows * sheet.ncols
                book.unload_sheet(index)
                if cells > _SPREADSHEET_MAX_CELLS:
                    raise too_large
        finally:
            book.release_resources()
        return
    try:
        with zipfile.ZipFile(source) as archive:
            members = archive.infolist()
            # zipfile never inflates a member past its declared file_size,
            # so the declared sizes bound what openpyxl can read.
            if len(members) > _XLSX_MAX_MEMBERS or sum(m.file_size for m in members) > _XLSX_MAX_UNCOMPRESSED_BYTES:
                raise too_large
            if any(
                m.file_size > 1024 * 1024 and m.file_size > max(m.compress_size, 1) * _XLSX_MAX_COMPRESSION_RATIO
                for m in members
            ):
                raise too_large
            cells = 0
            for member in members:
                if member.filename.lower().endswith('.xml'):
                    with archive.open(member) as stream:
                        cells += _xlsx_sheet_grid(stream, _SPREADSHEET_MAX_CELLS - cells)
    except _GridTooLarge:
        raise too_large from None
    except (zipfile.BadZipFile, expat.ExpatError) as exc:
        raise RuntimeError(f'Spreadsheet is not a readable xlsx file: {exc}') from exc


def _fallback_spreadsheet_to_markdown(source: Path) -> tuple[str, int, int]:
    _check_spreadsheet_budget(source)
    import pandas as pd  # noqa: PLC0415

    suffix = source.suffix.lower()
    engine = 'xlrd' if suffix == '.xls' else None
    sheets = pd.read_excel(source, sheet_name=None, dtype=str, engine=engine)

    sections: list[str] = []
    sheet_count = 0
    row_count = 0

    for sheet_name, frame in sheets.items():
        if frame is None:
            continue
        frame = frame.fillna('')
        headers = [str(col).strip() or f'col_{index + 1}' for index, col in enumerate(frame.columns.tolist())]
        rows = [[str(value).replace('\n', ' ').strip() for value in record] for record in frame.values.tolist()]

        if not headers and not rows:
            continue

        table_md = _to_markdown_table(headers, rows)
        sections.append(f'## Sheet: {sheet_name}\n\n{table_md}'.strip())
        sheet_count += 1
        row_count += len(rows)

    if not sections:
        raise RuntimeError('Spreadsheet fallback extraction produced no rows')

    return '\n\n---\n\n'.join(sections), sheet_count, row_count


def _clean_block_text(value: str) -> str:
    return re.sub(r'\s+', ' ', value or '').strip()


# A3: PaddleOCR-VL emits five different codepoints for what is really only
# two checkbox states -- measured across 9 documents: 30x '□', 53x
# '☐', 32x '☒', 6x '☑'. Retrieval on "is this checked" is
# impossible against five spellings, so every glyph collapses to plain-text
# `[x]` / `[ ]` here, independent of block label (see its call site in
# _render_block_content).
#
# U+25CB ('○', a hollow circle) is deliberately NOT in this map: in the
# measured data it only ever shows up as a mis-recognized digit, never as a
# checkbox glyph. Don't "helpfully" add it back without re-measuring --
# doing so would turn real numbers into false checkboxes.
_CHECKBOX_MAP: dict[str, str] = {
    '☒': '[x]',  # ☒ BALLOT BOX WITH X
    '☑': '[x]',  # ☑ BALLOT BOX WITH CHECK
    '⊠': '[x]',  # ⊠ SQUARED TIMES
    '□': '[ ]',  # □ WHITE SQUARE
    '☐': '[ ]',  # ☐ BALLOT BOX
    '▢': '[ ]',  # ▢ WHITE SQUARE WITH ROUNDED CORNERS
}

# The LaTeX rendering PaddleOCR-VL uses for a checked box in form fields
# (`$ \checkmark $`). Handled here rather than by form_latex.py's generic
# LaTeX flattening: turning a checkmark into `[x]` is a checkbox-semantics
# decision, not a generic "simplify this LaTeX span" one.
_CHECKMARK_LATEX_RE = re.compile(r'\$\s*\\checkmark\s*\$')


def _normalize_checkbox_glyphs(text: str) -> str:
    """Unify every checkbox spelling PaddleOCR-VL emits into `[x]` / `[ ]`.

    Runs ahead of `normalize_form_latex` (see _render_block_content) so this
    fixed, well-measured substitution can never be affected by however that
    still-evolving normalizer ends up treating a `$ \\checkmark $` span.
    """
    if not text:
        return text
    result = _CHECKMARK_LATEX_RE.sub('[x]', text)
    for glyph, replacement in _CHECKBOX_MAP.items():
        if glyph in result:
            result = result.replace(glyph, replacement)
    return result


_TABLE_ROW_RE = re.compile(r'<tr[^>]*>(.*?)</tr>', re.DOTALL | re.IGNORECASE)
# Backreference (`</t\1>`) so an opening `<td>` can't be closed by a stray
# `</th>` or vice versa -- P1's `format_block_content=True` output carries
# presentational attributes on both (`<td style='text-align: center; ...'>`),
# which this still matches via `[^>]*`.
_TABLE_CELL_RE = re.compile(r'<t([dh])([^>]*)>(.*?)</t\1>', re.DOTALL | re.IGNORECASE)
_COLSPAN_RE = re.compile(r'colspan\s*=\s*["\']?(\d{1,9})', re.IGNORECASE)
# Same cap as xml_document: the table HTML is model output read from the
# document, and `colspan="1000000000"` must not allocate GBs of blank cells.
_MAX_COLSPAN = 50

# Checkbox glyphs are already normalised to these two tokens by
# _normalize_checkbox_glyphs, which runs on the whole block content before
# _render_block_content ever reaches the table branch -- see
# _first_row_is_header below, which keys off exactly these tokens.
_HEADER_OPTION_TOKENS = frozenset({'[x]', '[ ]'})


def _table_row_cells(row_html: str) -> tuple[list[str], bool]:
    """Extract one `<tr>`'s cell texts.

    `colspan` is expanded into extra blank cells so a spanning cell doesn't
    shift every column after it out of alignment with rows that don't span
    (measured need: bug 4). `rowspan` is deliberately left alone -- full
    rowspan support isn't required, and the spanned cell's content is still
    kept exactly once rather than dropped, which is all "ohne Inhalte zu
    verlieren" asks for.
    """
    cells: list[str] = []
    has_th = False
    for tag, attrs, body in _TABLE_CELL_RE.findall(row_html):
        if tag.lower() == 'h':
            has_th = True
        cell_text = re.sub(r'<[^>]+>', '', body)
        cell_text = html.unescape(cell_text)
        # PaddleOCR-VL sometimes emits a literal two-character '\n' inside a
        # cell (measured 39x) instead of a real line break -- e.g. a label
        # and a parenthetical clarification stacked on separate visual
        # lines. A real newline would be harmless here (the \s+ collapse
        # below folds it to a space); this literal backslash-n is NOT
        # whitespace, so it survives untouched and corrupts the row once
        # written into a GFM table cell (bug 2). `<br>` is chosen over a
        # plain space because collapsing distinct lines into one sentence
        # would blur content that was visually and semantically separate.
        cell_text = cell_text.replace('\\n', '<br>')
        cell_text = re.sub(r'\s+', ' ', cell_text).strip()
        # A bare '|' would otherwise be read as a new column boundary (bug 3).
        cell_text = cell_text.replace('|', '\\|')
        cell_text = cell_text or ' '
        colspan_match = _COLSPAN_RE.search(attrs)
        span = min(max(int(colspan_match.group(1)), 1), _MAX_COLSPAN) if colspan_match else 1
        cells.append(cell_text)
        cells.extend([' '] * (span - 1))
    return cells, has_th


def _first_row_is_header(rows: list[list[str]], first_row_has_th: bool) -> bool:
    """Decide whether `rows[0]` is a real header or the first data row
    (bug 1).

    Two shapes measured in the actual data are structurally identical
    without this check: a form's label/value row (`Nachname: | Cicekli`,
    where treating it as a header would turn "Cicekli" into a column name
    and delete it from the data) and a genuine option-header row
    (`... beigefuegt: | Ja | Nein`) with no `<th>` either. What tells them
    apart is what sits under columns 2..N in every *other* row: for the
    option-header shape, that's a checkbox mark (already normalised to
    '[x]'/'[ ]' upstream) or blank in every row -- a form never repeats the
    literal string 'Ja'/'Nein' as a *value*. For the label/value shape,
    those columns hold arbitrary data (names, dates, ...), which fails the
    check and correctly keeps it out of the header.

    Honest failure modes, accepted rather than chased further:
      - A genuine header whose columns are words (not checkbox marks) is
        missed. Falls back to a blank synthetic header, so no data is lost
        -- the would-be header row just prints as an ordinary data row too.
      - A coincidental table where columns 2..N are blank in every row is
        misclassified as a header (blank cells don't fail the check, since
        an all-blank option column is indistinguishable from
        "nobody checked either box").
    """
    if first_row_has_th:
        return True
    if len(rows) < 2 or len(rows[0]) < 2:
        return False
    saw_marker = False
    for col in range(1, len(rows[0])):
        for row in rows[1:]:
            cell = row[col].strip() if col < len(row) else ''
            if cell in _HEADER_OPTION_TOKENS:
                saw_marker = True
            elif cell != '':
                return False
    return saw_marker


def _html_table_to_markdown(table_html: str) -> str:
    """Convert a simple HTML table to a GitHub Flavored Markdown table.

    Returns '' when the markup has no parseable `<tr>` rows -- callers must
    not fall back to the raw HTML in that case (bug 5: that fallback used
    to leak `<table ...>` straight into the generated markdown).
    """
    rows: list[list[str]] = []
    first_row_has_th = False
    for row_match in _TABLE_ROW_RE.finditer(table_html):
        cells, has_th = _table_row_cells(row_match.group(1))
        if not cells:
            continue
        if not rows:
            first_row_has_th = has_th
        rows.append(cells)

    if not rows:
        return ''

    # Align all rows to the width of the widest row.
    max_cols = max(len(row) for row in rows)
    rows = [row + [' '] * (max_cols - len(row)) for row in rows]

    def md_row(cells: list[str]) -> str:
        return '| ' + ' | '.join(cells) + ' |'

    if _first_row_is_header(rows, first_row_has_th):
        header, data_rows = rows[0], rows[1:]
    else:
        # GFM still requires a header line; emit a blank one rather than
        # promoting a data row, and keep every row -- including this one
        # -- in the data section so nothing measured gets lost.
        header, data_rows = [' '] * max_cols, rows

    lines = [md_row(header), '| ' + ' | '.join(['---'] * max_cols) + ' |']
    lines.extend(md_row(row) for row in data_rows)
    return '\n'.join(lines)


# A block whose content already opens with its own ATX heading marker. With
# `format_block_content=True` (see `_paddlevl_to_structure`) PaddleOCR-VL puts
# a real hierarchy there itself -- `#` on the document title, `##`/`###` on
# nested section titles.
_ATX_HEADING_RE = re.compile(r'^#{1,6}\s+\S')


def _render_heading(cleaned: str, *, fallback_level: int) -> str:
    """Render a title block, keeping a heading level the engine already chose.

    Without `format_block_content` every title block arrives as bare text and
    the only thing we can do is stamp one flat level on all of them -- which
    is why untuned output has 105 `##` and not a single `#`, leaving
    hierarchical chunking exactly one level to work with. When the engine does
    supply a level, prefixing our own on top would produce `## # Title`, so
    take what it gives.
    """
    if _ATX_HEADING_RE.match(cleaned):
        return cleaned
    return f'{"#" * fallback_level} {cleaned}'


def _render_block_content(label: str, content: str, page_number: int) -> str:
    # LLM-generated blocks already contain valid Markdown — return verbatim.
    if label == 'llm_markdown':
        return (content or '').strip()

    # A3 + B1, both label-independent: checkbox glyphs and form-field LaTeX
    # artifacts (underlined blanks, arrays, ICD codes, ...) show up on
    # ordinary 'text' blocks too -- 3 of the 16 LaTeX-carrying blocks
    # measured have label 'text', so gating either step behind a label
    # branch below would silently miss them.
    normalised = _normalize_checkbox_glyphs(content or '')
    normalised, _latex_hits = normalize_form_latex(normalised)
    cleaned = _clean_block_text(normalised)

    if label in {'paragraph_title', 'doc_title'} and cleaned:
        return _render_heading(cleaned, fallback_level=2)
    if label in {'text', 'paragraph', 'content'} and cleaned:
        return cleaned
    if label == 'table_title' and cleaned:
        return _render_heading(cleaned, fallback_level=3)
    if label == 'table':
        if cleaned and '<table' in cleaned.lower():
            # Trust this fully, including an empty result: falling through
            # to the `cleaned` passthrough below on '' used to leak the raw
            # `<table ...>` markup straight into the generated markdown
            # (bug 5) whenever no `<tr>` row could be parsed out of it.
            return _html_table_to_markdown(cleaned)
        if cleaned:
            return cleaned
        return ''
    if label in {'figure', 'image'}:
        # Filled-in forms carry signatures and handwriting inside figure/image
        # regions -- keep the placeholder (downstream systems and tests rely
        # on it) but don't discard whatever content the block actually held.
        if cleaned:
            return f'*[Figure on page {page_number}]* {cleaned}'
        return f'*[Figure on page {page_number}]*'
    if label in {'header', 'footer', 'footnote', 'aside_text', 'reference'}:
        if cleaned:
            return f'> {cleaned}'
        return ''
    if cleaned:
        return cleaned
    return ''


def _build_rag_frontmatter(
    source_name: str,
    page_count: int,
    profile_label: str,
    metadata: dict[str, object] | None = None,
) -> str:
    """Render the YAML frontmatter block prepended to every generated
    markdown document (both the PP-StructureV3 path and the pypdf/spreadsheet
    fallback paths -- see `_fallback_convert_with_frontmatter`).

    `metadata` carries everything the caller already knows about this
    conversion: the worker (app/workers/tasks.py) enriches it from the Job
    row (job_id, document_version, content_sha256, previous_job_id,
    uploaded_by, team, tags, original_filename, collection_slug,
    collection_name) before calling convert_to_markdown_with_details;
    profile_id/engine/used_fallback are set by this module's own call sites,
    which are the only ones that actually know which pipeline/fallback ran.

    yaml.safe_dump (never f-string interpolation) so attacker-controlled
    values (filenames, emails, tags, ...) can't break out of the YAML block
    or inject sibling keys -- same discipline as
    app/services/confluence_markdown.render_frontmatter.
    """
    metadata = metadata or {}

    mode = str(metadata.get('mode') or 'single')
    if mode == 'import_attachment':
        # Internal job mode of Confluence attachments; the frontmatter
        # contract's enum only knows 'import'.
        mode = 'import'
    email = str(metadata.get('email') or '')
    department = str(metadata.get('department') or '')
    original_filename = str(metadata.get('original_filename') or '')
    document_version = metadata.get('document_version')
    tags = metadata.get('tags')
    used_fallback = bool(metadata.get('used_fallback'))

    # source_name is the UUID filename on disk -- useless as a citation target
    # in RAG. original_filename (when the caller supplies it) is the name the
    # user actually uploaded, so it's added right after `source` rather than
    # replacing it, keeping existing consumers of `source` unaffected.
    data: dict[str, object] = {
        'source': source_name,
    }
    if original_filename:
        data['original_filename'] = original_filename
    data['pages'] = page_count
    data['profile'] = profile_label
    data['profile_id'] = metadata.get('profile_id')
    data['mode'] = mode
    if email:
        data['email'] = email
    if department:
        data['department'] = department
    # Collections contract (see README.md's "Collections" section): the
    # collection's slug -- its stable cross-service identity, never the
    # display name -- and, alongside it, the display name itself. Both
    # optional: absent entirely for a job that was never uploaded through a
    # collection (see app/workers/tasks.py's metadata assembly).
    if metadata.get('collection_slug'):
        data['collection'] = metadata['collection_slug']
    if metadata.get('collection_name'):
        data['collection_name'] = metadata['collection_name']
    data['job_id'] = metadata.get('job_id')
    data['document_version'] = document_version if isinstance(document_version, int) else 1
    data['content_sha256'] = metadata.get('content_sha256')
    if metadata.get('previous_job_id'):
        data['previous_job_id'] = metadata['previous_job_id']
    if metadata.get('uploaded_by'):
        data['uploaded_by'] = metadata['uploaded_by']
    if metadata.get('team'):
        data['team'] = metadata['team']
    if isinstance(tags, list) and tags:
        data['tags'] = tags
    data['processed_at'] = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    data['engine'] = metadata.get('engine')
    if used_fallback:
        data['used_fallback'] = True
    data.update(metadata.get('author_frontmatter') or {})

    dumped = yaml.safe_dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False)
    return f'---\n{dumped}---\n'


def _prepend_frontmatter(frontmatter: str, body: str) -> str:
    """Join a `_build_rag_frontmatter` block with the document body WITHOUT
    the extra '---' a plain `'\\n\\n---\\n\\n'.join([frontmatter, body])`
    would add (A8): the frontmatter already ends in its own closing '---\\n'
    YAML delimiter, so treating it as just another list item to join
    doubles up -- measured as 8 `^---$` lines across 6 pages before this
    fix (2 real YAML delimiters + 6 redundant join separators, one per
    page). `body` may be empty, in which case the frontmatter is the whole
    document.
    """
    if not body:
        return frontmatter.strip()
    return (frontmatter.rstrip('\n') + '\n\n' + body).strip()


# A5 probe: measures whether the active engine emits per-block coordinates,
# which a geometric label/value pairing for form fields would need.
#
# Measured against paddleocr 3.7.0 / PaddleOCR-VL 1.6 on a six-page scanned
# form: every one of the 115 blocks carried BOTH `block_bbox` and
# `block_polygon_points`. The probe stays in place because that is one engine
# at one version -- the ppocrv6/PP-StructureV3 profiles and any future
# pipeline version emit their own shapes, and `keys_seen` is what tells us
# which. Note the plural: a block carrying two geometry keys must report both,
# otherwise the probe hides exactly the richer shape it exists to find.
_BLOCK_BBOX_KEY_CANDIDATES: tuple[str, ...] = (
    'block_bbox', 'block_polygon_points', 'bbox', 'block_box', 'box',
    'layout_bbox', 'coordinate', 'coordinates', 'poly', 'polygon',
)


def _is_usable_bbox_value(value: object) -> bool:
    """True if `value` looks like real per-block geometry: a flat sequence of
    at least 4 numbers (x0, y0, x1, y1, ...), or a polygon of at least 3
    [x, y]/(x, y) points.

    Deliberately tolerant on both shape and length: since the actual schema
    PaddleOCR-VL uses (if any) is exactly what this probe is trying to find
    out, over-fitting to one guessed format would just make the probe blind
    to whichever format is really in use. `bool` is excluded from "numeric"
    despite being an int subclass in Python, so a stray True/False can never
    be mistaken for a coordinate. Never raises -- broken/unexpected shapes
    simply count as "not usable".
    """
    try:
        if not isinstance(value, (list, tuple)) or len(value) == 0:
            return False

        def _is_number(item: object) -> bool:
            return isinstance(item, (int, float)) and not isinstance(item, bool)

        if all(_is_number(item) for item in value):
            return len(value) >= 4

        def _is_point(item: object) -> bool:
            return (
                isinstance(item, (list, tuple))
                and len(item) == 2
                and all(_is_number(coord) for coord in item)
            )

        if all(_is_point(item) for item in value):
            return len(value) >= 3

        return False
    except Exception:
        return False


def _find_usable_bbox_keys(block: dict) -> list[str]:
    """Return EVERY bbox-candidate key on `block` that carries a usable value
    (see `_is_usable_bbox_value`), in candidate order; empty if none do.

    All of them, not just the first: PaddleOCR-VL puts `block_bbox` and
    `block_polygon_points` on the same block, and stopping at the first match
    would report only the rectangle and leave the polygon undiscovered.
    """
    return [
        key for key in _BLOCK_BBOX_KEY_CANDIDATES
        if key in block and _is_usable_bbox_value(block[key])
    ]


# B2: module-level on/off switch for repeated-boilerplate suppression --
# a plain constant rather than a config system, since this is the kind of
# thing that might need a quick global revert if some consumer turns out to
# need every repeated header/footer/page-number on every page.
_DEDUPLICATE_REPEATED_BOILERPLATE = True

# Labels this applies to. Measured boilerplate (80x footer address, 47+6x
# "Seite X von Y", 42x "> Versicherungsnummer", ...) all comes from these
# three -- never from 'text', where the same suppression would risk
# collapsing genuinely distinct field values.
_BOILERPLATE_DEDUP_LABELS = frozenset({'header', 'footer', 'number'})

# Digit runs fold to '#' so "Seite 2 von 6" and "Seite 3 von 6" compare
# equal. Only ever applied to header/footer/number content (see
# _BOILERPLATE_DEDUP_LABELS) -- doing this on ordinary text would collapse
# an IBAN, a claim number, or a date into a false duplicate of an unrelated
# one.
_DIGIT_RUN_RE = re.compile(r'\d+')


def _boilerplate_key(content: str) -> str:
    """Normalize a header/footer/number block's raw content for repeat
    detection across pages: whitespace-collapsed, lowercased, digit runs
    folded to '#'.
    """
    return _DIGIT_RUN_RE.sub('#', _clean_block_text(content).lower())


# B3: module-level on/off switch for geometric label/value pairing -- same
# pattern as _DEDUPLICATE_REPEATED_BOILERPLATE (B2): a plain constant so a
# quick global revert is one line away if some consumer needs the old
# one-block-per-line output back.
_PAIR_LABEL_VALUE_GEOMETRY = True

# Labels that can be the LABEL half of a pair. Deliberately narrow (mirrors
# _render_block_content's own 'text'/'paragraph'/'content' passthrough
# group) -- a paragraph_title or table cell ending in ':' is not a form
# field waiting for a value next to it.
_LABEL_VALUE_LABEL_LABELS = frozenset({'text', 'paragraph', 'content'})

# Labels that can be the VALUE half of a pair. Formula labels are included
# on top of the plain-text ones because that is the measured failure mode
# (groups.json page 2: "Buchungsdatum:" is a 'text' block, but its value,
# "20 01 2026", is an 'inline_formula' block) -- excluding formulas would
# make the whole feature a no-op on the real data.
_LABEL_VALUE_VALUE_LABELS = frozenset({'text', 'paragraph', 'content', 'inline_formula', 'display_formula'})

# Vertical overlap a value candidate must share with the label, as a
# fraction of the LABEL's own height. 50% is chosen as the loosest
# threshold that still tells "same form line" apart from "next line down":
# measured label blocks are one text line tall (~25-30px in groups.json),
# so anything sharing less than half of that band is a different row, not
# a value sitting beside this label.
_LABEL_VALUE_MIN_OVERLAP_RATIO = 0.5

# Maximum horizontal gap allowed between a label's right edge and a value
# candidate's left edge, as a fraction of the page's estimated width (the
# widest block x1 seen on the page -- the real page width isn't threaded
# this deep into the pipeline, so the blocks themselves are the only
# available proxy for it). Calibrated against groups.json page 2: the real
# "Buchungsdatum:" value sits 125px to its right (10.5% of the ~1191px
# page), while the second date column two columns over -- which trap 3
# requires NOT be picked up -- sits 531px away (44.6%). 25% sits cleanly
# between the two, rejecting the cross-column jump while keeping the real
# pair.
_LABEL_VALUE_MAX_GAP_RATIO = 0.25


def _label_value_is_label_text(rendered: str) -> bool:
    """True when `rendered` (already cleaned/normalized) is a bare
    'Something:' label.

    This single check is what defeats trap 1 (side-by-side labels, e.g.
    'Nachname:' immediately followed by 'Vorname:' in the same form row): a
    block ending in ':' is excluded from being anyone's VALUE, so a naive
    "nearest block to the right" search can never swallow one label as
    another's value.
    """
    return rendered.rstrip().endswith(':')


def _extract_bbox_rect(block: dict, bbox_keys: list[str]) -> tuple[float, float, float, float] | None:
    """Reduce whichever geometry key(s) `_find_usable_bbox_keys` found on
    `block` to a single (x0, y0, x1, y1) rectangle for the label/value
    pairing geometry (B3).

    Prefers a flat bbox (already validated by `_is_usable_bbox_value` as
    >= 4 numbers) since it already IS the rectangle; falls back to the
    bounding box of a polygon of points. `bbox_keys` is candidate-ordered
    (see `_BLOCK_BBOX_KEY_CANDIDATES`) so a flat `block_bbox` wins over a
    `block_polygon_points` on the same block when both are present.
    """
    for key in bbox_keys:
        items = list(block[key])
        if all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in items):
            x0, y0, x1, y1 = items[0], items[1], items[2], items[3]
            return float(x0), float(y0), float(x1), float(y1)
        xs = [float(point[0]) for point in items]
        ys = [float(point[1]) for point in items]
        if xs and ys:
            return min(xs), min(ys), max(xs), max(ys)
    return None


def _pair_label_value_blocks(records: list[dict]) -> list[str]:
    """Fold decoupled 'Label:' / value block pairs into single
    'Label: Wert' lines (B3), for one page's already-rendered,
    already-boilerplate-filtered blocks.

    `records` items are {'label', 'rendered', 'bbox'} in document order;
    'bbox' is an (x0, y0, x1, y1) tuple or None. A block with no bbox can
    never be matched as either half of a pair -- it just passes through
    unchanged, which is the required fallback for engines/older jobs that
    don't emit block geometry at all.

    Deliberately conservative, per the brief: "a wrong pairing is worse
    than no pairing." A label with no value inside the vertical-overlap /
    max-gap window is emitted unchanged (trap 2: a value with no nearby
    label is likewise left standalone, never reached for from afar), and
    every value is consumed by at most one label (first-come by document
    order -- there is exactly one label per value in every measured case,
    so no ordering scheme has been observed to matter).
    """
    page_width = max((r['bbox'][2] for r in records if r['bbox']), default=0.0)
    max_gap = page_width * _LABEL_VALUE_MAX_GAP_RATIO

    value_indices = [
        i for i, r in enumerate(records)
        if r['bbox'] is not None
        and r['label'] in _LABEL_VALUE_VALUE_LABELS
        and not _label_value_is_label_text(r['rendered'])
    ]
    # Every OTHER label ("Something:") on the page with geometry -- used
    # below to stop a label reaching PAST a nearer label for a value that
    # is really the nearer label's. Without this, "Nachname: Vorname: Peter"
    # with Nachname's own field left blank (no value block emitted for it
    # at all) lets 'Nachname:' steal 'Peter' just because it is still
    # within the generic gap budget -- a wrong pairing, which is exactly
    # what the brief calls worse than no pairing.
    label_positions = [
        record['bbox']
        for record in records
        if record['bbox'] is not None
        and record['label'] in _LABEL_VALUE_LABEL_LABELS
        and _label_value_is_label_text(record['rendered'])
    ]
    used_values: set[int] = set()
    paired_into: dict[int, int] = {}  # label index -> its value's index

    for i, record in enumerate(records):
        if record['bbox'] is None or record['label'] not in _LABEL_VALUE_LABEL_LABELS:
            continue
        if not _label_value_is_label_text(record['rendered']):
            continue

        lx0, ly0, lx1, ly1 = record['bbox']
        label_height = ly1 - ly0
        if label_height <= 0:
            continue

        best_value: int | None = None
        best_gap = 0.0
        for j in value_indices:
            if j in used_values:
                continue
            vx0, vy0, vx1, vy1 = records[j]['bbox']
            if vx0 <= lx1:
                continue  # not to the label's right (trap 1/3 guard)
            overlap = min(ly1, vy1) - max(ly0, vy0)
            if overlap < label_height * _LABEL_VALUE_MIN_OVERLAP_RATIO:
                continue  # different form row
            gap = vx0 - lx1
            if gap > max_gap:
                continue  # too far -- likely a different column (trap 3)
            if any(
                lx1 <= mx0 < vx0
                and min(ly1, my1) - max(ly0, my0) >= label_height * _LABEL_VALUE_MIN_OVERLAP_RATIO
                for mx0, my0, mx1, my1 in label_positions
                if (mx0, my0, mx1, my1) != record['bbox']
            ):
                continue  # a nearer label sits between this label and the value
            if best_value is None or gap < best_gap:
                best_value, best_gap = j, gap

        if best_value is not None:
            paired_into[i] = best_value
            used_values.add(best_value)

    parts: list[str] = []
    for i, record in enumerate(records):
        if i in used_values:
            continue  # folded into its label's line below
        if i in paired_into:
            parts.append(f"{record['rendered']} {records[paired_into[i]]['rendered']}".strip())
        else:
            parts.append(record['rendered'])
    return parts


def _convert_structure_to_markdown(
    page_structures: list[dict],
    source_name: str = '',
    profile_label: str = '',
    metadata: dict[str, object] | None = None,
) -> tuple[str, dict]:
    sections: list[str] = []
    block_count = 0
    labels: dict[str, int] = {}
    page_count = len(page_structures)
    bbox_blocks_total = 0
    bbox_blocks_with_bbox = 0
    bbox_keys_seen: set[str] = set()
    # B2: tracked across the whole document (not reset per page) -- the
    # point is exactly to catch the SAME header/footer/number repeating on
    # every page and keep only its first occurrence.
    seen_boilerplate: set[str] = set()

    frontmatter = _build_rag_frontmatter(source_name, page_count, profile_label, metadata=metadata)

    for page_index, page in enumerate(page_structures, start=1):
        page_blocks = page.get('parsing_res_list', []) or []
        # Rendered blocks kept for this page, geometry attached (B3 needs the
        # whole page assembled before it can look for a value to a label's
        # right -- unlike boilerplate dedup above, pairing can't be decided
        # block-by-block as the loop goes).
        page_records: list[dict] = []

        ordered_blocks = sorted(
            page_blocks,
            key=lambda item: (
                item.get('block_order') is None,
                item.get('block_order') if item.get('block_order') is not None else 10**9,
                item.get('block_id', 10**9),
            ),
        )

        for block in ordered_blocks:
            label = str(block.get('block_label') or 'unknown')
            labels[label] = labels.get(label, 0) + 1
            # Counted over every block on the page (not just the ones that end
            # up with rendered content below) -- this is a probe into what the
            # pipeline emits, independent of what _render_block_content keeps.
            bbox_blocks_total += 1
            block_bbox_keys = _find_usable_bbox_keys(block)
            block_bbox_rect = None
            if block_bbox_keys:
                bbox_blocks_with_bbox += 1
                bbox_keys_seen.update(block_bbox_keys)
                block_bbox_rect = _extract_bbox_rect(block, block_bbox_keys)
            block_content = str(block.get('block_content') or '')
            rendered = _render_block_content(
                label=label,
                content=block_content,
                page_number=page_index,
            )
            if rendered and _DEDUPLICATE_REPEATED_BOILERPLATE and label in _BOILERPLATE_DEDUP_LABELS:
                boilerplate_key = _boilerplate_key(block_content)
                if boilerplate_key in seen_boilerplate:
                    # Repeat of a header/footer/number already emitted on an
                    # earlier page -- drop it instead of stamping it onto
                    # every page again (B2).
                    rendered = ''
                else:
                    seen_boilerplate.add(boilerplate_key)
            if rendered:
                page_records.append({'label': label, 'rendered': rendered, 'bbox': block_bbox_rect})
                block_count += 1

        if _PAIR_LABEL_VALUE_GEOMETRY:
            page_parts = _pair_label_value_blocks(page_records)
        else:
            page_parts = [record['rendered'] for record in page_records]

        if page_parts:
            page_header = f'<!-- page:{page_index}/{page_count} -->'
            sections.append(page_header + '\n\n' + '\n\n'.join(page_parts))

    body = ('\n\n---\n\n'.join(sections)).strip()
    markdown = _prepend_frontmatter(frontmatter, body)
    if not markdown or markdown == frontmatter.strip():
        raise RuntimeError('Structured PP-Structure conversion produced empty markdown')
    return markdown, {
        'page_count': page_count,
        'block_count': block_count,
        'block_labels': labels,
        'bbox_coverage': {
            'blocks_total': bbox_blocks_total,
            'blocks_with_bbox': bbox_blocks_with_bbox,
            'keys_seen': sorted(bbox_keys_seen),
        },
    }


def _adaptive_pdf_chunk_page_size(
    source: Path,
    profile_id: str,
    total_pages: int,
    capability: dict,
) -> tuple[int, dict[str, int | str | bool]]:
    default_chunk = _PDF_CHUNK_PAGE_SIZE_BY_PROFILE.get(profile_id, _PDF_CHUNK_PAGE_SIZE)
    file_size_mb = source.stat().st_size / (1024 * 1024)
    cpu_only = bool(capability.get('selected_device') == 'cpu')

    # Keep quality profile, but reduce chunk size for risky large PDFs on CPU to lower peak memory.
    adaptive_chunk = default_chunk
    if cpu_only and profile_id.startswith('ppocrv6_medium'):
        if total_pages >= 20 or file_size_mb >= 30:
            adaptive_chunk = 1
        elif total_pages >= 12 or file_size_mb >= 18:
            adaptive_chunk = min(adaptive_chunk, 2)
    elif cpu_only and profile_id.startswith('ppocrv6_small'):
        if total_pages >= 40 or file_size_mb >= 45:
            adaptive_chunk = min(adaptive_chunk, 2)
        elif total_pages >= 24 or file_size_mb >= 28:
            adaptive_chunk = min(adaptive_chunk, 3)

    adaptive_chunk = max(1, adaptive_chunk)
    return adaptive_chunk, {
        'enabled': adaptive_chunk != default_chunk,
        'chunk_page_size': adaptive_chunk,
        'default_chunk_page_size': default_chunk,
        'total_pages': total_pages,
        'file_size_mb': int(file_size_mb),
        'cpu_only': cpu_only,
    }


def _paddleocr_to_structure(
    source: Path,
    profile_id: str,
    profile: dict[str, str],
    capability: dict,
) -> tuple[list[dict], dict]:
    # One builder for the conversion and the OCR pod's model warm-up.
    # Built per conversion (no per-process cache): every load is a
    # miss, its time is the job's model load.
    load_started = time.monotonic()
    pipeline = ppstructure_pipeline.build(profile)
    pipeline_load = {
        'pipeline': profile.get('pipeline', 'ppstructurev3'),
        'cache_hit': False,
        'load_seconds': round(time.monotonic() - load_started, 3),
    }
    page_structures: list[dict] = []
    raw_outputs: list[dict] = []

    def _collect_results(pred_results: list) -> None:
        for result in pred_results:
            result_json = cast(dict, result.json)
            result_markdown = cast(dict, result.markdown)
            res_payload = cast(dict | None, result_json.get('res'))
            if not res_payload:
                continue
            page_structures.append(res_payload)
            raw_outputs.append({
                'json': result_json,
                'markdown': result_markdown,
            })

    chunking_meta: dict[str, int | str | bool] = {'enabled': False, 'chunk_page_size': _PDF_CHUNK_PAGE_SIZE}

    if source.suffix.lower() == '.pdf':
        reader = PdfReader(str(source))
        total_pages = len(reader.pages)
        if total_pages == 0:
            raise RuntimeError('PDF has no pages to process')
        _check_page_budget(total_pages)

        chunk_page_size, chunking_meta = _adaptive_pdf_chunk_page_size(
            source=source,
            profile_id=profile_id,
            total_pages=total_pages,
            capability=capability,
        )

        with TemporaryDirectory(prefix='weave_ingest_pdf_chunks_') as tmpdir:
            tmpdir_path = Path(tmpdir)
            for chunk_start in range(0, total_pages, chunk_page_size):
                _raise_if_cancelled()  # Never inside a chunk
                chunk_end = min(chunk_start + chunk_page_size, total_pages)
                writer = PdfWriter()
                for page_index in range(chunk_start, chunk_end):
                    writer.add_page(reader.pages[page_index])

                chunk_path = tmpdir_path / f'chunk_{chunk_start + 1}_{chunk_end}.pdf'
                with chunk_path.open('wb') as handle:
                    writer.write(handle)

                chunk_results = list(pipeline.predict(str(chunk_path)))
                if not chunk_results:
                    raise RuntimeError(
                        f'PaddleOCR PP-StructureV3 produced no results for PDF chunk {chunk_start + 1}-{chunk_end}'
                    )
                _collect_results(chunk_results)
    else:
        results = list(pipeline.predict(str(source)))
        if not results:
            raise RuntimeError('PaddleOCR PP-StructureV3 produced no results')
        _collect_results(results)

    if not page_structures:
        raise RuntimeError('PaddleOCR PP-StructureV3 returned no structured pages')

    return page_structures, {
        'raw_outputs': raw_outputs,
        'pdf_chunking': chunking_meta,
        'pipeline_load': pipeline_load,
    }


_OPENAI_VISION_DEFAULT_SYSTEM_PROMPT = (
    'You are a precise document OCR and layout extraction assistant. '
    'Given an image of a document page, extract all text and structure faithfully. '
    'Return only well-structured Markdown. '
    'Preserve headings, bullet lists, numbered lists, and tables (as GFM tables). '
    'Do not add commentary, preamble, or explanation outside the Markdown.'
)


class VlExtractionError(RuntimeError):
    """A vision-language endpoint could not extract a page, after the retries
    `_call_vision_chat_api` allows, or the VL pipeline is not configured.

    A PDF fails with it instead of ending in the pypdf fallback
    (convert_to_markdown_with_details): plain text without layout is not
    what a VL profile was chosen for, and the user should see the failure.
    `progress` (set by `_openai_vision_to_structure` for PDFs) records how
    far the document got -- process_job copies it into
    processing_info.execution. A RuntimeError subclass, so callers and
    messages stay as before. `kind` becomes execution.failure_kind:
    'vl_extraction' for a page or configuration error, 'vl_time_budget' when
    the projection stopped a document that would not finish in time."""

    def __init__(
        self, message: str, *, progress: dict[str, object] | None = None, kind: str = 'vl_extraction',
    ) -> None:
        super().__init__(message)
        self.progress = dict(progress or {})
        self.kind = kind


# Retries per page. 429 and gateway errors are typical for a busy or
# restarting endpoint; a network error (DNS, refused connection) may clear
# within seconds. A timeout is retried once only: the endpoint may already
# have processed, and billed, the page. Every other HTTP error (4xx, 500),
# invalid JSON and policy rejections fail at once.
_VL_RETRY_STATUSES = frozenset({429, 502, 503, 504})
_VL_MAX_RETRIES = 2
_VL_MAX_TIMEOUT_RETRIES = 1
_VL_RETRY_DEFAULT_DELAY_SECONDS = 5.0
_VL_RETRY_MAX_DELAY_SECONDS = 30.0
# Bounds one request in total (connect, upload, waiting, download), not
# only each socket operation; safe_fetch's own default is 300 s.
_VL_REQUEST_TOTAL_TIMEOUT_SECONDS = 120
# Indirection so tests can skip the waits and drive the clock.
_sleep = time.sleep
_monotonic = time.monotonic

# Time budget for a VL document. After _VL_PROJECTION_AFTER_PAGES pages, and
# again after every further page, the time so far plus the remaining pages
# at the median of the last _VL_PROJECTION_AFTER_PAGES page times is the
# projection; a document projected past _VL_TIME_BUDGET_SHARE of the soft
# time limit stops at once with a VlExtractionError instead of paying for
# more pages and then hitting the limit. The median keeps one slow page (a
# cold model, one Retry-After wait) from stopping a healthy document, while
# a lasting slowdown still shows within two pages. Page time includes
# rendering and retry waits. A retry that could not finish before
# _VL_RETRY_DEADLINE_SHARE of the soft limit is not attempted: the page
# then stops the document the same way. Scales with
# CELERY_TASK_SOFT_TIME_LIMIT_SECONDS; no fixed page cap.
_VL_PROJECTION_AFTER_PAGES = 3
_VL_TIME_BUDGET_SHARE = 0.8
_VL_RETRY_DEADLINE_SHARE = 0.95


def _vl_timing(page_seconds: list[float]) -> dict[str, object]:
    return {
        'pages': len(page_seconds),
        'seconds_total': round(sum(page_seconds), 3),
        'seconds_max': round(max(page_seconds, default=0.0), 3),
    }


def _retry_after_seconds(headers: dict[str, str], *, default: float) -> float:
    """Seconds to wait per the Retry-After header: delta-seconds or an
    HTTP date. Missing or unparsable values give `default`."""
    value = next((v for k, v in (headers or {}).items() if k.lower() == 'retry-after'), None)
    if value is None:
        return default
    value = value.strip()
    # isascii: str.isdigit() also accepts e.g. a Latin-1 superscript two,
    # which float() rejects.
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return default
    if when is None:
        return default
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _call_vision_chat_api(
    *,
    api_base: str,
    bearer_token: str,
    model_name: str,
    system_prompt: str,
    image_b64: str,
    page_num: int,
    connection_label: str,
    deadline: float | None = None,
) -> str:
    """POST one page image to an OpenAI-compatible /v1/chat/completions
    endpoint and return the extracted Markdown. Shared by
    `_openai_vision_to_structure` (explicit params rather than a closure over
    `settings`/`profile` so the same code path serves both the env-based
    profile and an admin-configured VlConnection override).

    `connection_label` (the VlConnection's admin-assigned name, or a generic
    label for the env-based profile -- see `_openai_vision_to_structure`) is
    what error messages raised here show the caller. `api_base` itself is a
    secret-adjacent, admin-configured value (may point at an internal/VPC-only
    host) that regular team members must never see: raised RuntimeErrors
    propagate straight into `job.error_message` / `processing_info.execution`
    (job detail response, `_fallback_convert_with_frontmatter`'s
    fallback_reason) and the portal profile comparison (portal_benchmark.py's
    `_variant` returns `job.error_message` verbatim) -- both readable by anyone
    who can see the job/document, not just admins. The full `api_base` is logged here
    instead, for operators with worker log access.

    Transient failures are retried (see _VL_RETRY_STATUSES and the limits
    beside it), honouring Retry-After up to _VL_RETRY_MAX_DELAY_SECONDS;
    every error raised here is a VlExtractionError. With `deadline` (a
    _monotonic() value) a retry that could not finish before it is not
    attempted; the error then carries kind 'vl_time_budget'.
    """
    payload = {
        'model': model_name,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {
                'role': 'user',
                'content': [
                    {
                        'type': 'image_url',
                        'image_url': {'url': f'data:image/png;base64,{image_b64}'},
                    },
                    {
                        'type': 'text',
                        'text': f'Extract the full text and layout of page {page_num} as Markdown.',
                    },
                ],
            },
        ],
        'max_tokens': 4096,
    }
    def _check_time_for_retry(delay: float, reason: str) -> None:
        if deadline is not None and _monotonic() + delay + _VL_REQUEST_TOTAL_TIMEOUT_SECONDS > deadline:
            logger.warning(
                'VL endpoint "%s" %s for page %s; no time left in the budget to retry', connection_label, reason, page_num,
            )
            raise VlExtractionError(
                f'VL endpoint "{connection_label}" {reason} for page {page_num}; '
                'no time left in the time budget to retry',
                kind='vl_time_budget',
            )

    retries = 0
    timeout_retries = 0
    while True:
        try:
            response = _vl_chat_completion(
                api_base, bearer_token, payload, timeout=120, total_timeout=_VL_REQUEST_TOTAL_TIMEOUT_SECONDS,
            )
        except safe_fetch_module.SafeFetchError as exc:
            # SafeFetchError embeds the URL it was fetching, and api_base may be an
            # internal/VPC-only host that must not reach job.error_message or the
            # log stream (see the api_base note in this function's docstring). The
            # detail goes to the chained exception; the message stays label-only.
            timed_out = getattr(exc, 'timed_out', False)
            if exc.transient and retries < _VL_MAX_RETRIES and (
                not timed_out or timeout_retries < _VL_MAX_TIMEOUT_RETRIES
            ):
                delay = min(_VL_RETRY_DEFAULT_DELAY_SECONDS * (retries + 1), _VL_RETRY_MAX_DELAY_SECONDS)
                _check_time_for_retry(delay, 'timed out' if timed_out else 'unreachable')
                retries += 1
                timeout_retries += int(timed_out)
                logger.warning(
                    'VL endpoint "%s" %s for page %s; retry %s/%s in %.0f s',
                    connection_label, 'timed out' if timed_out else 'unreachable', page_num,
                    retries, _VL_MAX_RETRIES, delay,
                )
                _retry_wait(delay)
                continue
            reason = 'timed out' if timed_out else 'unreachable'
            logger.warning('VL endpoint "%s" %s for page %s', connection_label, reason, page_num)
            raise VlExtractionError(f'VL endpoint "{connection_label}" {reason} for page {page_num}') from exc

        if response.status_code in _VL_RETRY_STATUSES and retries < _VL_MAX_RETRIES:
            delay = min(
                _retry_after_seconds(response.headers, default=_VL_RETRY_DEFAULT_DELAY_SECONDS * (retries + 1)),
                _VL_RETRY_MAX_DELAY_SECONDS,
            )
            _check_time_for_retry(delay, f'returned HTTP {response.status_code}')
            retries += 1
            logger.warning(
                'VL endpoint "%s" returned HTTP %s for page %s; retry %s/%s in %.0f s',
                connection_label, response.status_code, page_num, retries, _VL_MAX_RETRIES, delay,
            )
            _retry_wait(delay)
            continue
        break

    if response.status_code >= 400:
        error_body = response.body.decode(errors='replace')
        logger.warning(
            'VL endpoint "%s" returned HTTP %s for page %s: %s',
            connection_label, response.status_code, page_num, error_body[:400],
        )
        # The body stays in the server log only: this message becomes
        # job.error_message and is shown in the portal.
        raise VlExtractionError(
            f'VL endpoint "{connection_label}" returned HTTP {response.status_code} for page {page_num}'
        )

    try:
        body = _json.loads(response.body.decode())
    except ValueError as exc:
        logger.warning('VL endpoint "%s" returned invalid JSON for page %s', connection_label, page_num)
        raise VlExtractionError(
            f'VL endpoint "{connection_label}" returned invalid JSON for page {page_num}'
        ) from exc

    choices = (body.get('choices') or []) if isinstance(body, dict) else None
    if choices == []:
        logger.warning('VL endpoint "%s" returned no choices for page %s', connection_label, page_num)
        raise VlExtractionError(f'VL endpoint "{connection_label}" returned no choices for page {page_num}')
    text = _vl_message_text(choices)
    if text is None:
        logger.warning('VL endpoint "%s" returned an unexpected response format for page %s', connection_label, page_num)
        raise VlExtractionError(
            f'VL endpoint "{connection_label}" returned an unexpected response format for page {page_num}'
        )
    return text.strip()


def _vl_message_text(choices: object) -> str | None:
    if not isinstance(choices, list) or not isinstance(choices[0], dict):
        return None
    message = choices[0].get('message')
    if not isinstance(message, dict):
        return None
    content = message.get('content') or ''
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    texts = [part.get('text') if isinstance(part, dict) and part.get('type') == 'text' else None for part in content]
    return ''.join(texts) if all(isinstance(text, str) for text in texts) else None


# Cap on a VL response body. A page of extracted Markdown is far smaller;
# this only stops a hostile/broken endpoint from streaming unbounded data
# into the worker.
_VL_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


def _vl_chat_completion(
    api_base: str,
    bearer_token: str,
    payload: dict,
    timeout: float,
    total_timeout: float = safe_fetch_module.DEFAULT_TOTAL_TIMEOUT_SECONDS,
) -> 'safe_fetch_module.SafeFetchResponse':
    """POST a chat-completion request to a VL endpoint through safe_fetch.

    Routed through safe_fetch rather than urlopen so these outbound calls get
    the same treatment as every other admin-supplied URL in this codebase:
    the connection is pinned to the validated IP (no DNS rebinding), every
    redirect hop is re-checked, the Authorization header is dropped if a hop
    leaves the original origin, and cloud-metadata addresses stay blocked no
    matter what. Self-hosted endpoints on private networks -- the normal case
    here -- are permitted via VL_PRIVATE_HOST_ALLOWLIST.
    """
    return safe_fetch_module.safe_fetch(
        f'{api_base}/v1/chat/completions',
        method='POST',
        headers={
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {bearer_token}',
        },
        body=_json.dumps(payload).encode(),
        timeout=timeout,
        total_timeout=total_timeout,
        max_bytes=_VL_MAX_RESPONSE_BYTES,
        allowed_private_hosts=frozenset(settings.vl_private_host_allowlist),
    )


# OCR/vision budgets: every page is rendered and, on vision
# profiles, sent to a paid endpoint -- thousands of tiny shared pages or one
# 14400pt page must not turn into unbounded calls or a multi-GB bitmap.
_MAX_PDF_PAGES = 1_000
_MAX_RENDER_PIXELS = 25_000_000
_IMAGE_SUFFIXES = frozenset({'.png', '.jpg', '.jpeg'})


def _check_page_budget(total_pages: int) -> None:
    if total_pages > _MAX_PDF_PAGES:
        raise RuntimeError(f'PDF has {total_pages} pages; OCR is limited to {_MAX_PDF_PAGES} pages per document')


def _check_image_budget(source: Path) -> None:
    """Pillow's own decompression-bomb guard on the image header (no
    pixel data decoded): above Image.MAX_IMAGE_PIXELS it only warns, so
    that bound is enforced here as well."""
    from PIL import Image  # noqa: PLC0415

    try:
        with Image.open(source) as image:
            pixels = image.width * image.height
    except Image.DecompressionBombError as exc:
        raise RuntimeError(f'Image is too large to process: {exc}') from exc
    if Image.MAX_IMAGE_PIXELS and pixels > Image.MAX_IMAGE_PIXELS:
        raise RuntimeError(f'Image is too large to process ({pixels} pixels, limit {Image.MAX_IMAGE_PIXELS})')


def _page_to_base64_png(doc, page_index: int) -> str:
    """Render one page of an open pypdfium2 PdfDocument as base64 PNG."""
    page = doc[page_index]
    try:
        width, height = page.get_size()
        scale = 2.0  # 144 dpi — good quality / reasonable token cost
        area = max(width * height, 1.0)
        if area * scale * scale > _MAX_RENDER_PIXELS:
            # Oversized page: render at a lower dpi instead of allocating a
            # bitmap of up to 28800^2 pixels.
            scale = math.sqrt(_MAX_RENDER_PIXELS / area)
        bitmap = page.render(scale=scale)
        try:
            pil_image = bitmap.to_pil()
        finally:
            bitmap.close()
    finally:
        page.close()
    buf = BytesIO()
    pil_image.save(buf, format='PNG')
    return base64.b64encode(buf.getvalue()).decode()


def _openai_vision_to_structure(
    source: Path,
    profile: dict[str, str],
    *,
    vl_override: dict[str, str] | None = None,
) -> tuple[list[dict], dict]:
    """Convert a document to structured pages by sending each page as a base64
    PNG to an OpenAI-compatible vision endpoint.

    Absent `vl_override`, requires:
        OPENAI_API_BASE_URL  – e.g. https://api.openai.com or http://localhost:11434
        OPENAI_API_BEARER_TOKEN – API key / bearer token

    `vl_override` (base_url/api_key/model/system_prompt, all optional keys)
    lets an admin-configured VlConnection (see resolve_profile_selection,
    app/workers/tasks.py) take priority over the env-based profile on a
    per-job basis, without touching the env-based path when absent (`None`
    is a no-op -- byte-identical to the pre-override behavior).

    The endpoint is expected to be compatible with the OpenAI chat-completions API
    (POST /v1/chat/completions). The model name falls back to the profile's
    'vision_model' key, then 'gpt-4o'.
    """
    try:
        from pypdf import PdfReader  # noqa: PLC0415
        import pypdfium2  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError(
            f'pypdfium2 is required for the OpenAI vision pipeline: {exc}'
        ) from exc

    api_base = ((vl_override or {}).get('base_url') or settings.openai_api_base_url or '').rstrip('/')
    bearer_token = (vl_override or {}).get('api_key') or settings.openai_api_bearer_token or ''
    if not api_base:
        raise VlExtractionError(
            'OPENAI_API_BASE_URL is not configured. '
            'Set it via environment variable before using the openai_vision profile.'
        )
    if not bearer_token:
        raise VlExtractionError(
            'OPENAI_API_BEARER_TOKEN is not configured. '
            'Set it via environment variable before using the openai_vision profile.'
        )

    model_name = (vl_override or {}).get('model') or profile.get('vision_model') or 'gpt-4o'
    system_prompt = ((vl_override or {}).get('system_prompt') or '').strip() or _OPENAI_VISION_DEFAULT_SYSTEM_PROMPT
    # Shown to any teammate who can see the job/benchmark run (error
    # messages, fallback_reason, report/export -- see _call_vision_chat_api's
    # docstring); the connection's admin-assigned name, never its base_url.
    # No VlConnection is attached on the env-based (no 'vl:' selection) path, so
    # there's no name to borrow -- fall back to a generic, non-secret label.
    connection_label = (vl_override or {}).get('name') or 'OpenAI vision (env-configured)'

    def _call_vision_api(image_b64: str, page_num: int, deadline: float | None = None) -> str:
        return _call_vision_chat_api(
            api_base=api_base,
            bearer_token=bearer_token,
            model_name=model_name,
            system_prompt=system_prompt,
            image_b64=image_b64,
            page_num=page_num,
            connection_label=connection_label,
            # Only the PDF loop has a budget; a single image keeps the plain call.
            **({'deadline': deadline} if deadline is not None else {}),
        )

    suffix = source.suffix.lower()
    page_structures: list[dict] = []
    raw_outputs: list[dict] = []
    page_seconds: list[float] = []

    if suffix == '.pdf':
        reader = PdfReader(str(source))
        total_pages = len(reader.pages)
        if total_pages == 0:
            raise RuntimeError('PDF has no pages to process')
        _check_page_budget(total_pages)

        # Opened once for all pages (not once per page, never closed).
        pdf_document = pypdfium2.PdfDocument(str(source))
        soft_limit = settings.celery_task_soft_time_limit_seconds
        time_budget = _VL_TIME_BUDGET_SHARE * soft_limit
        retry_deadline = _monotonic() + _VL_RETRY_DEADLINE_SHARE * soft_limit
        try:
            for page_index in range(total_pages):
                _raise_if_cancelled()  # Never inside a VL request
                page_num = page_index + 1
                page_started = _monotonic()
                image_b64 = _page_to_base64_png(pdf_document, page_index)
                try:
                    markdown_text = _call_vision_api(image_b64, page_num, deadline=retry_deadline)
                except (VlExtractionError, SoftTimeLimitExceeded) as exc:
                    # Also on the soft limit, which retries against a
                    # throttling endpoint can reach: process_job records it.
                    exc.progress = {
                        'vl_pages_done': page_index,
                        'vl_pages_total': total_pages,
                        'vl_failed_page': page_num,
                        'vl_timing': _vl_timing(page_seconds),
                    }
                    raise
                page_seconds.append(_monotonic() - page_started)
                # Wrap output in the same page_structures schema the rest of the pipeline expects
                page_structures.append({
                    'parsing_res_list': [
                        {
                            'block_label': 'llm_markdown',
                            'block_content': markdown_text,
                            'block_order': 0,
                            'block_id': 0,
                        }
                    ]
                })
                raw_outputs.append({'page': page_num, 'markdown': markdown_text})
                pages_done = page_num
                if _VL_PROJECTION_AFTER_PAGES <= pages_done < total_pages:
                    recent = statistics.median(page_seconds[-_VL_PROJECTION_AFTER_PAGES:])
                    projected = sum(page_seconds) + recent * (total_pages - pages_done)
                    if projected > time_budget:
                        logger.warning(
                            'Stopping VL extraction of %s after %s of %s pages: projected %.0f s, budget %.0f s',
                            source.name, pages_done, total_pages, projected, time_budget,
                        )
                        raise VlExtractionError(
                            f'VL extraction of {total_pages} pages is projected to take {projected:.0f} s, '
                            f'over the time budget of {time_budget:.0f} s (stopped after {pages_done} pages). '
                            'Split the document or use a faster connection or profile.',
                            progress={
                                'vl_pages_done': pages_done,
                                'vl_pages_total': total_pages,
                                'vl_timing': _vl_timing(page_seconds),
                            },
                            kind='vl_time_budget',
                        )
        finally:
            pdf_document.close()
    else:
        # For non-PDF files (images) render directly
        with source.open('rb') as fh:
            image_b64 = base64.b64encode(fh.read()).decode()
        page_started = _monotonic()
        markdown_text = _call_vision_api(image_b64, 1)
        page_seconds.append(_monotonic() - page_started)
        page_structures.append({
            'parsing_res_list': [
                {
                    'block_label': 'llm_markdown',
                    'block_content': markdown_text,
                    'block_order': 0,
                    'block_id': 0,
                }
            ]
        })
        raw_outputs.append({'page': 1, 'markdown': markdown_text})

    if not page_structures:
        raise RuntimeError('OpenAI vision pipeline returned no structured pages')

    return page_structures, {
        'raw_outputs': raw_outputs,
        'pdf_chunking': {'enabled': False, 'chunk_page_size': 1},
        'vision_model': model_name,
        'api_base': api_base,
        'vl_timing': _vl_timing(page_seconds),
    }


def test_vl_connection(
    base_url: str,
    model: str,
    api_key: str,
    system_prompt: str,
    timeout_seconds: float = 20.0,
) -> dict[str, object]:
    """Probe an OpenAI-compatible vision endpoint with one minimal,
    text-only chat-completion request (no image) -- just enough to confirm
    the endpoint is reachable and the credential is accepted, without the
    cost/latency of a real page render. Used by
    POST /api/v1/auth/admin/vl-connections/{id}/test.

    Goes through safe_fetch like every other outbound call to an
    admin-supplied URL; private endpoints (self-hosted vLLM/Ollama/etc.) are
    permitted via VL_PRIVATE_HOST_ALLOWLIST, while DNS-rebinding protection,
    per-hop redirect checks and the unconditional cloud-metadata block stay
    in force.

    The result deliberately reports only status and latency, never the remote
    response body: echoing it back would turn this endpoint into a probe for
    mapping internal services from the outside.
    """
    normalized_base = (base_url or '').rstrip('/')
    payload = {
        'model': model,
        'messages': [
            {'role': 'system', 'content': system_prompt or _OPENAI_VISION_DEFAULT_SYSTEM_PROMPT},
            {'role': 'user', 'content': 'Reply with a single word to confirm connectivity.'},
        ],
        'max_tokens': 16,
    }
    started = time.monotonic()
    try:
        response = _vl_chat_completion(normalized_base, api_key, payload, timeout=timeout_seconds)
    except safe_fetch_module.SafeFetchError as exc:
        # Covers unreachable hosts, blocked/private targets and size caps.
        latency_ms = int((time.monotonic() - started) * 1000)
        # Same reasoning as _call_vision_chat_api: the URL stays out of the
        # log stream, which the admin Logs tab renders.
        logger.warning('VL connection test failed: endpoint unreachable or not permitted')
        return {'ok': False, 'detail': 'Endpoint unreachable or not permitted', 'latency_ms': latency_ms}
    except Exception as exc:  # pragma: no cover - defensive catch-all
        latency_ms = int((time.monotonic() - started) * 1000)
        logger.warning('VL connection test raised %s', type(exc).__name__)
        return {'ok': False, 'detail': 'Connection test failed', 'latency_ms': latency_ms}

    latency_ms = int((time.monotonic() - started) * 1000)

    if response.status_code >= 400:
        # Body intentionally logged, not returned -- see the docstring.
        logger.warning(
            'VL connection test returned HTTP %s: %s',
            response.status_code, response.body.decode(errors='replace')[:400],
        )
        return {'ok': False, 'detail': f'HTTP {response.status_code}', 'latency_ms': latency_ms}

    return {'ok': True, 'detail': 'Connected', 'latency_ms': latency_ms}


def _paddlevl_to_structure(
    source: Path,
    capability: dict,
) -> tuple[list[dict], dict]:
    from paddleocr import PaddleOCRVL  # noqa: PLC0415

    if source.suffix.lower() == '.pdf':
        _check_page_budget(_pdf_page_count(source))
    device = 'gpu' if capability.get('selected_device') == 'gpu' else 'cpu'
    pipeline_key = ('v1.6', device)
    cached_pipeline = _PADDLE_VL_PIPELINES.get(pipeline_key)
    pipeline_load = {'pipeline': 'paddlevl', 'cache_hit': cached_pipeline is not None, 'load_seconds': 0.0}
    if cached_pipeline is None:
        load_started = time.monotonic()
        cached_pipeline = PaddleOCRVL(pipeline_version='v1.6', device=device)
        _PADDLE_VL_PIPELINES[pipeline_key] = cached_pipeline
        pipeline_load['load_seconds'] = round(time.monotonic() - load_started, 3)
    pipeline = cast(PaddleOCRVL, cached_pipeline)

    # `format_block_content=True` is the one predict() parameter measured to
    # change what lands in `parsing_res_list`: title blocks arrive with the
    # heading level the pipeline itself assigned (`#` document title, `##`/
    # `###` sections) instead of bare text, so `_render_heading` can keep a
    # real hierarchy rather than flattening everything to `##`. Table blocks
    # additionally gain presentational HTML attributes, which
    # `_html_table_to_markdown` already strips.
    #
    # Measured on a six-page scanned form, nine parameter sets against one
    # input, and deliberately NOT set here:
    #   temperature / top_p        -- byte-identical output; this pipeline
    #                                 already decodes greedily
    #   max_pixels                 -- byte-identical on this input; unproven
    #   merge_layout_blocks        -- byte-identical
    #   markdown_ignore_labels     -- only shapes PaddleOCR's own markdown
    #                                 rendering, which this module does not
    #                                 consume; header/footer blocks stay in
    #                                 `parsing_res_list` regardless
    # None of them changed the number of LaTeX-carrying blocks (16 in every
    # run), so the formula artefacts cannot be configured away here.
    results = list(pipeline.predict(str(source), format_block_content=True))
    if not results:
        raise RuntimeError('PaddleOCR-VL produced no results')

    page_structures: list[dict] = []
    raw_outputs: list[dict] = []

    for result in results:
        result_json = cast(dict, getattr(result, 'json', {}) or {})
        res_payload = cast(dict | None, result_json.get('res')) if isinstance(result_json, dict) else None
        if not isinstance(res_payload, dict):
            continue
        page_structures.append(res_payload)
        raw_outputs.append({'json': result_json})

    if not page_structures:
        raise RuntimeError('PaddleOCR-VL returned no structured pages')

    return page_structures, {
        'raw_outputs': raw_outputs,
        'pdf_chunking': {'enabled': False, 'chunk_page_size': 1},
        'pipeline_load': pipeline_load,
    }


def get_paddle_status(db: Session) -> tuple[str, str | None, dict | None, int]:
    try:
        from app.workers.celery_app import celery_app

        replies = celery_app.control.broadcast('weave_ocr_status', reply=True, timeout=5.0) or []
        workers = [
            answer for reply in replies for answer in reply.values()
            if isinstance(answer, dict) and answer.get('serves_ocr')
        ]
        if not workers:
            return 'stopped', 'No worker serves the OCR queue', None, 0
        if not any(worker.get('paddle_available') for worker in workers):
            return 'stopped', 'PaddleOCR package not available in worker image', None, len(workers)
        return 'running', None, _last_ocr_runtime(db, {worker.get('host') for worker in workers}), len(workers)
    except Exception:
        # The exception text can name broker hosts/URLs; log it, answer
        # generically.
        logger.exception('Paddle probe failed')
        return 'failed', 'Paddle-Statusabfrage fehlgeschlagen', None, 0


def _last_ocr_runtime(db: Session, hosts: set) -> dict | None:
    info = db.scalar(
        select(Job.processing_info).where(Job.heartbeat_at.is_not(None)).order_by(Job.heartbeat_at.desc()).limit(1)
    )
    attempts = job_attempts.attempts(info)
    if not attempts or attempts[-1].get('host') not in hosts:
        return None
    runtime = info.get('runtime')
    return runtime if isinstance(runtime, dict) else None


def get_paddle_settings(db: Session | None = None) -> dict[str, str | int]:
    """The admin-chosen runtime settings over the configured defaults.

    With `db` (the settings endpoints) the row is read fresh; without it
    (the worker, every conversion) a per-process copy younger than
    _RUNTIME_SETTINGS_CACHE_SECONDS is reused, so a change reaches every
    replica within that many seconds. An unreadable table falls back to
    the defaults rather than failing a conversion."""
    global _runtime_settings_cache
    defaults = _default_runtime_settings()
    now = time.monotonic()
    cached = _runtime_settings_cache
    if db is None and cached is not None and now - cached[0] < _RUNTIME_SETTINGS_CACHE_SECONDS:
        payload = cached[1]
    else:
        try:
            if db is not None:
                payload = _load_runtime_settings(db)
            else:
                with db_session.SessionLocal() as own_db:
                    payload = _load_runtime_settings(own_db)
        except Exception:
            payload = {}
        _runtime_settings_cache = (now, payload)

    if not payload:
        return defaults

    runtime = dict(defaults)
    if payload.get('default_profile'):
        runtime['default_profile'] = payload['default_profile']
    return runtime


def update_paddle_settings(db: Session, *, default_profile: str) -> None:
    global _runtime_settings_cache
    selected_profile = default_profile.strip() if default_profile.strip() in _PADDLE_PROFILES else _DEFAULT_PROFILE_ID
    payload = {'default_profile': selected_profile}
    row = db.get(RuntimeSetting, _RUNTIME_SETTINGS_KEY)
    if row is None:
        db.add(RuntimeSetting(key=_RUNTIME_SETTINGS_KEY, value=payload))
    else:
        row.value = payload
    db.commit()
    _runtime_settings_cache = None


def get_paddle_capabilities(
    vl_connections: Sequence[VlConnection] = (),
) -> dict[str, list[dict[str, str]]]:
    """Static presets (unchanged, 'kind': 'ocr') plus one dynamic 'kind':
    'vl' entry per already-enabled VlConnection the caller passes in --
    static entries always first, per the profile_id contract used across
    upload/collections-start/restart/mail/import (see
    resolve_profile_selection).

    Takes already-loaded connections rather than a db session/query itself:
    this module touches the database only for its runtime settings, and callers (routes.py's /paddle/capabilities endpoint
    and its restart-time profile validator) already need a Session for
    other things, so loading the enabled-connections list is cheapest done
    once there and handed in -- see routes.py's _enabled_vl_connections.
    """
    profile_order = [
        'ppocrv6_tiny',
        'ppocrv6_tiny_structurev3',
        'ppocrv6_small',
        'ppocrv6_small_structurev3',
        'ppocrv6_medium',
        'ppocrv6_medium_structurev3',
        'paddlevl_1_6_0_9b',
        'openai_vision',
    ]
    profiles = [
        _PADDLE_PROFILES[profile_id]
        for profile_id in profile_order
        if profile_id in _PADDLE_PROFILES
    ]
    profiles.extend(
        {
            'value': f'{_VL_PROFILE_PREFIX}{connection.id}',
            'label': f'VL: {connection.name}',
            'description': f'{connection.model} — vision-language connection',
            'kind': 'vl',
        }
        for connection in vl_connections
    )
    return {'profiles': profiles}


def _vl_connection_settings(db: Session, connection_id: str) -> tuple[dict[str, str], VlConnection | None]:
    """Shared lookup behind resolve_profile_selection and
    vl_settings_for_worker: settings fields always carry vl_connection_id
    (even when the connection is missing/disabled) plus variant_label when
    the connection still exists, so a caller either raises on a bad
    connection (resolve_profile_selection, for API endpoints) or lets
    process_job's own disabled/missing-connection check fail just that one
    job later (vl_settings_for_worker, for background workers -- see its
    docstring)."""
    connection = db.get(VlConnection, connection_id)
    fields: dict[str, str] = {'vl_connection_id': connection_id}
    if connection is not None:
        fields['variant_label'] = connection.name
    return fields, connection


def resolve_profile_selection(db: Session, profile_id: str | None) -> dict[str, str]:
    """Translates a client-supplied profile_id into the extra
    processing_info.settings fields it implies (vl_connection_id + a
    human-readable label under 'variant_label'; also used for
    app/api/portal_benchmark.py's comparison variants) -- see
    app/workers/tasks.py's vl_override build in process_job for the consumer,
    which only needs settings.vl_connection_id to work unchanged.

    Static preset ids (the _PADDLE_PROFILES keys) need no extra settings
    and return {}. An unrecognized *static-looking* id also returns {},
    deliberately un-validated -- exactly today's behavior
    (paddle_service._resolve_profile silently clamps it to the default
    profile downstream; upload_document has never validated profile_id, and
    this must not become stricter for that path). Only a
    'vl:<connection_id>' selection is strictly checked here, because an
    unknown/disabled connection has no equivalent silent fallback the way a
    bad static id falls back to a default OCR preset: raises 422 in that
    case, matching the wording already used for unknown static profiles
    (see routes.py's restart_job validator).
    """
    if not isinstance(profile_id, str) or not profile_id.startswith(_VL_PROFILE_PREFIX):
        return {}
    connection_id = profile_id[len(_VL_PROFILE_PREFIX):]
    fields, connection = _vl_connection_settings(db, connection_id)
    if connection is None or not connection.enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown profile '{profile_id}'",
        )
    return {'profile_id': profile_id, **fields}


def vl_settings_for_worker(db: Session, profile_id: str | None) -> dict[str, str]:
    """Non-raising counterpart to resolve_profile_selection for Celery
    workers (app/workers/import_tasks.py's attachment-OCR dispatch), which
    must never abort a whole run/page over an HTTP-shaped exception --
    workers in this codebase deliberately stay FastAPI-free. The connection
    was already validated once, at request time
    (import_routes.py's create_import_run calls resolve_profile_selection);
    if it has since been deleted/disabled, this still returns
    vl_connection_id so process_job's own disabled-connection check
    (tasks.py, process_job) fails just that one child job with its normal clear
    message, instead of silently dropping the selection."""
    if not isinstance(profile_id, str) or not profile_id.startswith(_VL_PROFILE_PREFIX):
        return {}
    connection_id = profile_id[len(_VL_PROFILE_PREFIX):]
    fields, _connection = _vl_connection_settings(db, connection_id)
    return {'profile_id': profile_id, **fields}


def effective_pipeline_profile_id(profile_id: str | None) -> str | None:
    """The real OCR/VL pipeline id to hand to process_job.delay /
    convert_to_markdown_with_details -- a 'vl:<connection_id>' selection
    always resolves to 'openai_vision' (the same real profile
    app/api/portal_benchmark.py dispatches its vl variants with), matching the
    settings.vl_connection_id the worker's vl_override build already reads
    unchanged (tasks.py, process_job). The stored settings.profile_id stays the
    display value ('vl:<connection_id>', see resolve_profile_selection) --
    this function is only for the argument passed to the Celery task /
    conversion call, never for what's persisted."""
    if isinstance(profile_id, str) and profile_id.startswith(_VL_PROFILE_PREFIX):
        return 'openai_vision'
    return profile_id


def _resolve_profile(profile_id: str | None) -> tuple[str, dict[str, str]]:
    requested_profile = (profile_id or '').strip() or cast(str, get_paddle_settings()['default_profile'])
    if requested_profile not in _PADDLE_PROFILES:
        requested_profile = _DEFAULT_PROFILE_ID
    return requested_profile, _PADDLE_PROFILES[requested_profile]


# Attached .eml files are converted recursively through
# convert_to_markdown_with_details: unbounded, a 1 MiB mail nests
# hundreds of levels deep and keeps every level's attachment bytes alive at
# once. One budget per outermost mail, shared down the recursion: nesting
# depth, converted attachments, and their total bytes (a single upload's
# limit -- the outer mail itself can hold no more).
_EML_MAX_NESTED_MAILS = 2
_EML_MAX_ATTACHMENTS = 100


@dataclass
class _EmlBudget:
    depth: int
    attachments: int
    bytes: int


_eml_budget: ContextVar[_EmlBudget | None] = ContextVar('_eml_budget', default=None)


# A page marker line as written by the converters (`<!-- page:N/M -->`), the
# shape the knowledge chunker tracks pages by.
_PAGE_MARKER_LINE_RE = re.compile(r'^<!--\s*page:\s*\d+(?:\s*/\s*\d+)?\s*-->[ \t]*(?:\n+|$)', re.MULTILINE)


def _eml_to_markdown(
    source: Path,
    selected_profile_id: str,
    selected_profile: dict[str, str],
    metadata: dict[str, object] | None = None,
    vl_override: dict[str, str] | None = None,
) -> tuple[str, int]:
    """Convert a .eml (RFC-822 email) file to markdown.

    Returns (markdown_content, page_count_for_attachments).
    The function:
    1. Parses the email envelope and body
    2. Renders the body (HTML or plain text) to markdown
    3. For each attachment, if supported, processes it through the conversion pipeline
    4. Combines them all into one markdown document

    This is used as a first-class document handler (not tied to mail ingestion),
    so it uses the standard frontmatter/versioning like any other document type.
    """
    from app.services.confluence_markdown import html_to_markdown

    # Read and parse the .eml file
    raw_eml = source.read_bytes()
    try:
        msg = _parse_eml_bytes(raw_eml)
    except MailParseError as exc:
        # mail_ingest stays free of Celery, so its catch-all wraps a soft
        # time limit that fires mid-parse; hand the limit on unwrapped.
        if isinstance(exc.__cause__, _NEVER_FALLBACK):
            raise exc.__cause__ from None
        raise
    envelope = _extract_envelope(msg)
    chosen_body, leaves = _walk_tree(msg)

    sections: list[str] = []
    total_attachment_pages = 0

    # Envelope header first -- otherwise a directly-uploaded .eml silently
    # loses From/To/Subject/Date (only the mail-ingestion inbox path put
    # these into frontmatter; this standalone conversion path did not).
    header_lines = []
    if envelope.from_address:
        header_lines.append(f'**From:** {envelope.from_address}')
    if envelope.to:
        header_lines.append(f'**To:** {", ".join(envelope.to)}')
    if envelope.subject:
        header_lines.append(f'**Subject:** {envelope.subject}')
    if envelope.sent_at:
        header_lines.append(f'**Date:** {envelope.sent_at.isoformat()}')
    if header_lines:
        sections.append('\n'.join(header_lines))

    # Render the email body
    if chosen_body is not None:
        content_type = chosen_body.get_content_type()
        if content_type == 'text/html':
            html_content = chosen_body.get_content()
            if not isinstance(html_content, str):
                html_content = html_content.decode('utf-8', errors='replace')
            # Use the same HTML->markdown conversion as mail_ingest
            rendered, _images, _links = html_to_markdown(html_content, base_url='', capture_attachments=False)
        else:
            text_content = chosen_body.get_content()
            rendered = text_content if isinstance(text_content, str) else text_content.decode('utf-8', errors='replace')

        if rendered.strip():
            sections.append(rendered.strip())

    # Process attachments
    budget = _eml_budget.get()
    token = None
    if budget is None:
        budget = _EmlBudget(depth=0, attachments=_EML_MAX_ATTACHMENTS, bytes=settings.max_upload_bytes)
        token = _eml_budget.set(budget)
    try:
        for leaf in leaves:
            if leaf.outcome != 'job':
                # Skip inline and skipped attachments
                if leaf.outcome == 'skipped' and leaf.skip_reason:
                    sections.append(f'(skipped: {leaf.filename} — {leaf.skip_reason})')
                continue

            nested_mail = Path(leaf.filename).suffix.lower() == '.eml'
            if nested_mail and budget.depth >= _EML_MAX_NESTED_MAILS:
                sections.append(f'(skipped: {leaf.filename} — nested_too_deep)')
                continue
            if budget.attachments <= 0:
                sections.append(f'(skipped: {leaf.filename} — too_many_attachments)')
                continue
            if len(leaf.content) > budget.bytes:
                sections.append(f'(skipped: {leaf.filename} — attachment_budget_exceeded)')
                continue
            budget.attachments -= 1
            budget.bytes -= len(leaf.content)

            # This is a job-outcome attachment — process it through the pipeline
            budget.depth += int(nested_mail)
            try:
                # Write the attachment to a temporary file
                temp_file = Path(source.parent) / f'_temp_attachment_{leaf.index}_{leaf.filename}'
                temp_file.write_bytes(leaf.content)

                try:
                    # Recursively convert the attachment using the same profile
                    # and, for a 'vl:<connection>' job, the same VL connection:
                    # without it the pages would go to the endpoint from the
                    # environment, not to the one chosen for this document.
                    attachment_md, attachment_details = convert_to_markdown_with_details(
                        str(temp_file),
                        profile_id=selected_profile_id,
                        metadata=metadata,
                        vl_override=vl_override,
                    )

                    # Extract just the body (strip frontmatter)
                    parts = attachment_md.split('---\n', 2)
                    if len(parts) >= 3:
                        attachment_body = parts[2].strip()
                    else:
                        attachment_body = attachment_md.strip()
                    # Page markers count the attachment's own pages (a PDF's
                    # pages, a deck's slides). In the mail they would carry
                    # on into the next sections, and the knowledge chunker
                    # would cite those with the attachment's last page.
                    attachment_body = _PAGE_MARKER_LINE_RE.sub('', attachment_body).strip()

                    # Add as an attachment section
                    if attachment_body:
                        sections.append(f'## Attachment: {leaf.filename}\n\n{attachment_body}')

                    # Sum up pages
                    if isinstance(attachment_details.get('page_count'), int):
                        total_attachment_pages += attachment_details['page_count']
                finally:
                    temp_file.unlink(missing_ok=True)
            except _NEVER_FALLBACK:
                raise
            except VlExtractionError as exc:
                # Like a PDF uploaded on its own: a VL failure on a PDF
                # attachment (also one inside a nested mail) fails the mail,
                # it never silently drops the attachment. Any other
                # attachment (an image the endpoint rejects) is skipped as
                # before.
                if Path(leaf.filename).suffix.lower() not in {'.pdf', '.eml'}:
                    sections.append(f'(skipped: {leaf.filename} — conversion error: {str(exc)[:50]})')
                else:
                    raise VlExtractionError(f'Attachment {leaf.filename}: {exc}', kind=exc.kind) from exc
            except Exception as exc:
                # If attachment conversion fails, log it as skipped
                sections.append(f'(skipped: {leaf.filename} — conversion error: {str(exc)[:50]})')
            finally:
                budget.depth -= int(nested_mail)
    finally:
        if token is not None:
            _eml_budget.reset(token)

    # Combine all sections
    body = '\n\n---\n\n'.join(sections) if sections else '(empty email)'

    # page_count is 1 for the email body + sum of attachment pages
    page_count = max(1, total_attachment_pages)

    return body, page_count


def _fallback_convert_with_frontmatter(
    source: Path,
    suffix: str,
    selected_profile_id: str,
    selected_profile: dict[str, str],
    metadata: dict[str, object] | None,
    fallback_reason: str,
    capability: dict,
) -> tuple[str, dict]:
    """Shared pypdf/spreadsheet fallback body for both call sites in
    `convert_to_markdown_with_details` (PaddleOCR unavailable, and the
    primary PP-StructureV3 path raising). Prepends the same RAG frontmatter
    the successful path emits -- with used_fallback: true and the applicable
    fallback engine -- so fallback output is never missing the header that
    `PUT /jobs/{id}/save` and downstream RAG ingestion both expect.
    `suffix` must be '.pdf', '.xls', or '.xlsx'.
    """
    engine = 'pypdf-fallback' if suffix == '.pdf' else 'spreadsheet-fallback'
    # Fallback output is text without layout or OCR; the job still ends
    # FINISHED. The warning makes that visible in the worker log (and so in
    # the admin Logs tab) instead of only in the job's execution details.
    logger.warning(
        'Conversion of %s fell back to %s (profile %s): %s',
        source.name, engine, selected_profile_id, fallback_reason,
    )
    frontmatter_metadata = {
        **(metadata or {}),
        'profile_id': selected_profile_id,
        'engine': engine,
        'used_fallback': True,
    }

    extra: dict[str, object] = {}
    if suffix == '.pdf':
        body = _fallback_pdf_to_markdown(source)
        page_count = _pdf_page_count(source)
    else:
        body, sheet_count, row_count = _fallback_spreadsheet_to_markdown(source)
        page_count = max(1, sheet_count)
        extra = {'sheet_count': sheet_count, 'row_count': row_count}

    frontmatter = _build_rag_frontmatter(
        source.name, page_count, selected_profile['label'], metadata=frontmatter_metadata
    )
    markdown = _prepend_frontmatter(frontmatter, body)
    quality_gate = evaluate_document_quality(markdown, field_validation=validate_document(markdown))
    return markdown, {
        'engine': engine,
        'used_fallback': True,
        'fallback_reason': fallback_reason,
        'profile_id': selected_profile_id,
        'profile_label': selected_profile['label'],
        'page_count': page_count,
        **extra,
        'quality_gate': quality_gate,
        **capability,
    }



# --- Text documents (.md / .xml / .vtt / .docx / .pptx): no OCR, no PaddleOCR dependency ---

# .docx and .pptx are here because PaddleX accepts only PDF and images:
# through OCR a Word or PowerPoint upload always failed ("PP-StructureV3
# produced no results").
_TEXT_DOCUMENT_ENGINES: dict[str, str] = {
    '.md': 'text-md', '.xml': 'text-xml', '.vtt': 'text-vtt', '.docx': 'docx-native', '.pptx': 'pptx-native',
}


def _decode_text_upload(data: bytes) -> str:
    """UTF-8 (BOM stripped) with a Latin-1 fallback -- a stray Windows
    export must become readable text, never a conversion failure."""
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return data.decode('latin-1')


def _split_markdown_frontmatter(text: str) -> tuple[str, str]:
    """The leading YAML frontmatter block of an uploaded .md ('' without one)
    and its body: the pipeline prepends its own `_build_rag_frontmatter` block,
    and two consecutive `---` blocks would make the RAG frontmatter unparseable."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != '---':
        return '', text
    for index in range(1, len(lines)):
        if lines[index].strip() in ('---', '...'):
            return '\n'.join(lines[1:index]), '\n'.join(lines[index + 1:]).lstrip('\n')
    return '', text


# What an uploaded .md says about its own content and the search reports or
# filters by. Everything else in its frontmatter is dropped: what the pipeline
# writes itself must not come from the file.
_AUTHOR_FRONTMATTER_KEYS = frozenset({
    'valid_from', 'valid_until', 'valid_to', 'document_status', 'answer_hint', 'document_type', 'language',
})


_MAX_AUTHOR_FRONTMATTER_CHARS = 64 * 1024


def _author_frontmatter(source: Path) -> dict[str, str]:
    """The _AUTHOR_FRONTMATTER_KEYS of an uploaded .md that hold plain text."""
    block, _body = _split_markdown_frontmatter(_decode_text_upload(source.read_bytes()))
    if len(block) > _MAX_AUTHOR_FRONTMATTER_CHARS:
        logger.info('frontmatter of %s ignored: more than %s characters', source.name, _MAX_AUTHOR_FRONTMATTER_CHARS)
        return {}
    try:
        # Only composed, never constructed: aliases and merge keys stay
        # unexpanded, and a date stays as it was written.
        root = yaml.compose(block, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        # Often no frontmatter at all, but text between two rules.
        logger.info('frontmatter of %s ignored: %s', source.name, type(exc).__name__)
        return {}
    if not isinstance(root, yaml.MappingNode):
        return {}
    return {
        key.value: value.value.strip()
        for key, value in root.value
        if isinstance(key, yaml.ScalarNode) and key.value in _AUTHOR_FRONTMATTER_KEYS
        and isinstance(value, yaml.ScalarNode) and value.tag != 'tag:yaml.org,2002:null' and value.value.strip()
    }


def _text_document_to_markdown(
    source: Path,
    suffix: str,
    original_title: str | None = None,
    transcript_refinement: 'TranscriptRefinement | None' = None,
) -> str:
    """Body markdown for a .md (passed through, own frontmatter stripped),
    .vtt (WebVTT meeting transcript rendered as speaker turns, boilerplate
    removed -- see app/services/vtt_transcript.py) or .xml (an outline, or
    one article per embedded HTML body for content exports -- see
    app/services/xml_document.py) upload; a .docx is read from its Office
    Open XML (app/services/docx_document.py)."""
    if suffix == '.docx':
        from app.services.docx_document import docx_to_markdown

        return docx_to_markdown(source)
    text = _decode_text_upload(source.read_bytes())
    if suffix == '.md':
        return _split_markdown_frontmatter(text)[1].strip() + '\n'
    if suffix == '.vtt':
        from app.services.vtt_transcript import vtt_to_markdown

        body = vtt_to_markdown(text, title=original_title)
        if transcript_refinement is not None:
            from app.services import transcript_refine

            body = transcript_refine.refine_transcript(body, transcript_refinement)
        return body
    from app.services.xml_document import xml_to_markdown

    return xml_to_markdown(text)


# PP-OCRv6's recognition models are one shared model for Chinese, English,
# Japanese and the Latin-script languages (paddleocr 3.7's _PPOCRV6_LANGS):
# there is no Latin-only v6 model, so its character set includes CJK. On
# noisy regions of a German/English page (stamps, logos, signatures, low-res
# glyphs) it occasionally emits a stray ideograph or full-width punctuation.
# PaddleOCR-VL is multilingual too. Cleaned up after OCR rather than by
# switching to the older latin_PP-OCRv5_mobile_rec model, which would cost
# recognition quality on every page to fix a rare artefact.
_CJK_CHARS_RE = re.compile(r'[぀-ヿ㐀-䶿一-鿿豈-﫿]+')
_LATIN_LETTER_RE = re.compile(r'[A-Za-zÀ-ɏ]')
# Full-width ASCII (U+FF01-FF5E) maps 1:1 onto ASCII; plus the CJK
# punctuation the models emit most often in Latin text.
_FULLWIDTH_TO_ASCII = {code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)} | {
    0x3000: ' ', 0x3001: ',', 0x3002: '.', 0x300C: '"', 0x300D: '"', 0x300E: '"', 0x300F: '"',
}
# Above this share of CJK among all letters the document really is (partly)
# Chinese/Japanese and is left untouched.
_STRAY_CJK_MAX_SHARE = 0.05


def _strip_stray_cjk(markdown: str) -> tuple[str, int]:
    """Remove stray CJK characters from a predominantly Latin-script OCR
    result and map full-width punctuation to ASCII. Returns the cleaned
    markdown and the number of CJK characters removed. The YAML frontmatter
    (file name, metadata) is never touched, and a document whose CJK share
    exceeds _STRAY_CJK_MAX_SHARE is returned unchanged."""
    frontmatter, body = '', markdown
    if markdown.startswith('---\n'):
        end = markdown.find('\n---\n', 4)
        if end != -1:
            frontmatter, body = markdown[: end + 5], markdown[end + 5 :]

    cjk_count = sum(len(match) for match in _CJK_CHARS_RE.findall(body))
    latin_count = len(_LATIN_LETTER_RE.findall(body))
    if latin_count == 0 or cjk_count / (cjk_count + latin_count) > _STRAY_CJK_MAX_SHARE:
        return markdown, 0

    cleaned_lines = []
    for line in body.translate(_FULLWIDTH_TO_ASCII).split('\n'):
        stripped = _CJK_CHARS_RE.sub('', line)
        if stripped != line:
            # Collapse the gap a removed character leaves between two words,
            # keeping leading indentation (lists, code) intact.
            indent = len(stripped) - len(stripped.lstrip(' '))
            stripped = stripped[:indent] + re.sub(r' {2,}', ' ', stripped[indent:]).rstrip()
        cleaned_lines.append(stripped)
    return frontmatter + '\n'.join(cleaned_lines), cjk_count


def convert_to_markdown_with_details(
    input_path: str,
    profile_id: str | None = None,
    metadata: dict[str, object] | None = None,
    vl_override: dict[str, str] | None = None,
    transcript_refinement: 'TranscriptRefinement | None' = None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, dict]:
    """With `cancel_event`, the conversion raises ConversionCancelled
    before it starts, between PDF chunks, between VL pages and during VL
    retry waits once the event is set -- never inside a running VL request,
    PP-Structure chunk or PaddleOCR-VL run. Without it, a nested call
    (a mail attachment) keeps the caller's event."""
    token = _CANCEL_EVENT.set(cancel_event) if cancel_event is not None else None
    try:
        _raise_if_cancelled()
        return _convert_to_markdown_with_details(
            input_path, profile_id, metadata, vl_override, transcript_refinement,
        )
    finally:
        if token is not None:
            _CANCEL_EVENT.reset(token)


def _convert_to_markdown_with_details(
    input_path: str,
    profile_id: str | None,
    metadata: dict[str, object] | None,
    vl_override: dict[str, str] | None,
    transcript_refinement: 'TranscriptRefinement | None',
) -> tuple[str, dict]:
    source = Path(input_path).resolve()
    if not source.exists():
        raise FileNotFoundError(f'Input file not found: {source}')

    selected_profile_id, selected_profile = _resolve_profile(profile_id)
    capability = _runtime_capability()
    suffix = source.suffix.lower()

    # .eml (email) files are processed directly without PaddleOCR dependency
    if suffix == '.eml':
        try:
            body, page_count = _eml_to_markdown(source, selected_profile_id, selected_profile, metadata, vl_override)
            frontmatter_metadata = {
                **(metadata or {}),
                'profile_id': selected_profile_id,
                'engine': 'mail-eml',
                'used_fallback': False,
            }
            frontmatter = _build_rag_frontmatter(
                source.name, page_count, selected_profile['label'], metadata=frontmatter_metadata
            )
            markdown = _prepend_frontmatter(frontmatter, body)
            quality_gate = evaluate_document_quality(markdown, field_validation=validate_document(markdown))
            return markdown, {
                'engine': 'mail-eml',
                'used_fallback': False,
                'profile_id': selected_profile_id,
                'profile_label': selected_profile['label'],
                'page_count': page_count,
                'quality_gate': quality_gate,
                **capability,
            }
        except (*_NEVER_FALLBACK, VlExtractionError):
            raise
        except Exception as exc:
            raise RuntimeError(f'Failed to convert .eml file: {exc}') from exc

    # .md / .xml / .vtt / .docx / .pptx are text already: pass through (md),
    # render an outline (xml), a speaker-turn transcript (vtt), the Word body
    # (docx) or the slides (pptx) and skip OCR entirely, same first-class
    # handling as .eml above.
    if suffix in _TEXT_DOCUMENT_ENGINES:
        engine = _TEXT_DOCUMENT_ENGINES[suffix]
        original_filename = str((metadata or {}).get('original_filename') or '')
        page_count = 1
        try:
            if suffix == '.pptx':
                # One page per slide, with page markers for citations
                # (app/services/pptx_document.py).
                from app.services.pptx_document import pptx_to_markdown

                body, page_count = pptx_to_markdown(source)
            else:
                body = _text_document_to_markdown(
                    source,
                    suffix,
                    original_title=Path(original_filename).stem if original_filename else None,
                    transcript_refinement=transcript_refinement if suffix == '.vtt' else None,
                )
        except _NEVER_FALLBACK:
            raise
        except Exception as exc:
            raise RuntimeError(f'Failed to convert {suffix} file: {exc}') from exc
        frontmatter_metadata = {
            **(metadata or {}),
            'profile_id': selected_profile_id,
            'engine': engine,
            'used_fallback': False,
            'author_frontmatter': _author_frontmatter(source) if suffix == '.md' else {},
        }
        frontmatter = _build_rag_frontmatter(source.name, page_count, selected_profile['label'], metadata=frontmatter_metadata)
        markdown = _prepend_frontmatter(frontmatter, body)
        # Read from the file itself, not recognised: the OCR noise heuristics
        # must not grade the author's own text down (native_text).
        quality_gate = evaluate_document_quality(
            markdown, field_validation=validate_document(markdown), native_text=True
        )
        return markdown, {
            'engine': engine,
            'used_fallback': False,
            'profile_id': selected_profile_id,
            'profile_label': selected_profile['label'],
            'page_count': page_count,
            'quality_gate': quality_gate,
            **({'transcript_instructions_applied': True} if transcript_refinement is not None and suffix == '.vtt' else {}),
            **capability,
        }

    if not _paddleocr_available():
        if suffix in {'.pdf', '.xls', '.xlsx'}:
            return _fallback_convert_with_frontmatter(
                source, suffix, selected_profile_id, selected_profile, metadata,
                'PaddleOCR is not installed in this worker image', capability,
            )
        raise RuntimeError('PaddleOCR is not installed in this worker image')

    try:
        if suffix in _IMAGE_SUFFIXES:
            _check_image_budget(source)
        selected_pipeline = selected_profile.get('pipeline', 'ppstructurev3')
        converter = 'ppstructure-json-to-rag-markdown'
        if selected_pipeline == 'openai_vision':
            page_structures, extraction_meta = _openai_vision_to_structure(
                source, selected_profile, vl_override=vl_override
            )
            converter = 'openai-vision-to-rag-markdown'
        elif selected_pipeline == 'paddlevl':
            page_structures, extraction_meta = _paddlevl_to_structure(source, capability)
            converter = 'paddlevl-json-to-rag-markdown'
        else:
            page_structures, extraction_meta = _paddleocr_to_structure(
                source,
                selected_profile_id,
                selected_profile,
                capability,
            )
        frontmatter_metadata = {
            **(metadata or {}),
            'profile_id': selected_profile_id,
            'engine': 'paddleocr',
            'used_fallback': False,
        }
        markdown, block_stats = _convert_structure_to_markdown(
            page_structures,
            source_name=source.name,
            profile_label=selected_profile['label'],
            metadata=frontmatter_metadata,
        )
        markdown, stray_cjk_removed = _strip_stray_cjk(markdown)
        quality_gate = evaluate_document_quality(
            markdown,
            page_structures=page_structures,
            raw_outputs=cast(list[dict], extraction_meta.get('raw_outputs', [])),
            block_stats=block_stats,
            field_validation=validate_document(markdown),
        )
        return markdown, {
            'engine': 'paddleocr',
            'used_fallback': False,
            'profile_id': selected_profile_id,
            'profile_label': selected_profile['label'],
            'page_count': block_stats['page_count'],
            'profile': selected_profile,
            'structure': {
                'page_count': block_stats['page_count'],
                'block_count': block_stats['block_count'],
                'block_labels': block_stats['block_labels'],
                'bbox_coverage': block_stats['bbox_coverage'],
            },
            'quality_gate': quality_gate,
            'pdf_chunking': extraction_meta.get('pdf_chunking'),
            'stray_cjk_removed': stray_cjk_removed,
            'converter': converter,
            # Per-page timing of VL documents (openai_vision only), the
            # measurement behind the time budget above.
            **({'vl_timing': extraction_meta['vl_timing']} if extraction_meta.get('vl_timing') else {}),
            # How long the local pipeline took to load, and whether this
            # process had it already (PP-Structure, PaddleOCR-VL).
            **({'pipeline_load': extraction_meta['pipeline_load']} if extraction_meta.get('pipeline_load') else {}),
            **capability,
        }
    except _NEVER_FALLBACK:
        raise
    except Exception as exc:
        suffix = source.suffix.lower()
        if isinstance(exc, VlExtractionError) and suffix == '.pdf':
            # A VL profile was chosen for layout-aware extraction; pypdf text
            # would silently replace it. Spreadsheets keep their fallback:
            # the VL pipeline sends them as one image, which endpoints reject.
            raise
        if suffix in {'.pdf', '.xls', '.xlsx'}:
            return _fallback_convert_with_frontmatter(
                source, suffix, selected_profile_id, selected_profile, metadata, str(exc), capability,
            )
        raise


def convert_to_markdown(input_path: str, profile_id: str | None = None) -> str:
    markdown, _ = convert_to_markdown_with_details(input_path, profile_id=profile_id)
    return markdown
