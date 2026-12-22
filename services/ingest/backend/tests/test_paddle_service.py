import io
import json
import sys
import time
import types
from pathlib import Path

import pytest
import yaml

from app.models.models import VlConnection
from app.services import paddle_service, security
from app.services.quality_gate import evaluate_document_quality
from conftest import TestingSessionLocal


def test_runtime_capability_cpu_selected(monkeypatch):
    monkeypatch.setattr(paddle_service, '_has_torch', lambda: True)
    monkeypatch.setattr(paddle_service, '_has_cuda', lambda: False)

    cap = paddle_service.get_runtime_capability()
    assert cap['selected_device'] == 'cpu'
    assert cap['cuda_available'] is False


def test_convert_to_markdown_with_paddle_backend(monkeypatch, tmp_path):
    source = tmp_path / 'sample.pdf'
    source.write_bytes(b'%PDF-1.4 test')

    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny',
        'timeout_seconds': 30,
    })
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)
    monkeypatch.setattr(
        paddle_service,
        '_paddleocr_to_structure',
        lambda _source, _profile_id, _profile, _capability: (
            [
                {
                    'page_index': 0,
                    'parsing_res_list': [
                        {
                            'block_label': 'paragraph_title',
                            'block_content': 'Parsed title',
                            'block_bbox': [0, 0, 10, 10],
                            'block_id': 1,
                            'block_order': 1,
                        },
                        {
                            'block_label': 'text',
                            'block_content': 'Parsed text',
                            'block_bbox': [0, 10, 10, 20],
                            'block_id': 2,
                            'block_order': 2,
                        },
                    ],
                }
            ],
            {
                'raw_outputs': [
                    {
                        'json': {'res': {'dt_scores': [0.99, 0.97], 'rec_score': 0.98}},
                        'markdown': {'markdown': 'sample'},
                    }
                ],
                'pdf_chunking': None,
            },
        ),
    )

    markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')
    assert 'Parsed title' in markdown
    assert 'Parsed text' in markdown
    assert details['engine'] == 'paddleocr'
    assert details['used_fallback'] is False
    assert details['profile_id'] == 'ppocrv6_tiny'
    assert details['converter'] == 'ppstructure-json-to-rag-markdown'
    assert details['quality_gate']['grade'] in {'A', 'B', 'C'}
    assert details['quality_gate']['recommendation'] in {'allow', 'warn', 'block'}


def test_convert_to_markdown_falls_back_to_pypdf_when_paddle_missing(monkeypatch, tmp_path):
    source = tmp_path / 'sample.pdf'
    source.write_bytes(b'%PDF-1.4 test')

    class FakePage:
        def __init__(self, text: str):
            self._text = text

        def extract_text(self):
            return self._text

    class FakeReader:
        def __init__(self, _path: str):
            self.pages = [FakePage('Hello from PDF')]

    monkeypatch.setattr(paddle_service, 'PdfReader', FakeReader)
    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny',
        'timeout_seconds': 30,
    })
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: False)

    markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')
    assert 'Hello from PDF' in markdown
    assert details['engine'] == 'pypdf-fallback'
    assert details['used_fallback'] is True
    assert details['quality_gate']['grade'] in {'A', 'B', 'C'}


def test_non_pdf_uses_paddle_profile(monkeypatch, tmp_path):
    # Images are the non-PDF input PaddleX takes (.docx/.pptx are read natively).
    source = tmp_path / 'sample.png'
    source.write_bytes(b'test')
    monkeypatch.setattr(paddle_service, '_check_image_budget', lambda _source: None)

    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny',
        'timeout_seconds': 30,
    })
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)
    monkeypatch.setattr(
        paddle_service,
        '_paddleocr_to_structure',
        lambda _source, _profile_id, _profile, _capability: (
            [
                {
                    'page_index': 0,
                    'parsing_res_list': [
                        {
                            'block_label': 'text',
                            'block_content': 'docx parsed',
                            'block_bbox': [0, 0, 10, 10],
                            'block_id': 1,
                            'block_order': 1,
                        }
                    ],
                }
            ],
            {
                'raw_outputs': [
                    {
                        'json': {'res': {'confidence': 0.99}},
                        'markdown': {'markdown': 'docx parsed'},
                    }
                ],
                'pdf_chunking': None,
            },
        ),
    )

    markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')
    assert 'docx parsed' in markdown
    assert details['engine'] == 'paddleocr'
    assert details['quality_gate']['grade'] in {'A', 'B', 'C'}


def test_get_paddle_capabilities_exposes_profiles():
    caps = paddle_service.get_paddle_capabilities()
    assert any(profile['value'] == 'ppocrv6_tiny' for profile in caps['profiles'])
    assert any(profile['value'] == 'ppocrv6_small' for profile in caps['profiles'])
    assert any(profile['value'] == 'ppocrv6_medium' for profile in caps['profiles'])
    assert any(profile['value'] == 'ppocrv6_tiny_structurev3' for profile in caps['profiles'])
    assert any(profile['value'] == 'ppocrv6_small_structurev3' for profile in caps['profiles'])
    assert any(profile['value'] == 'ppocrv6_medium_structurev3' for profile in caps['profiles'])
    assert any(profile['value'] == 'paddlevl_1_6_0_9b' for profile in caps['profiles'])
    # Every static preset is 'kind': 'ocr' -- distinguishes it from the
    # dynamic 'kind': 'vl' entries appended below.
    assert all(profile['kind'] == 'ocr' for profile in caps['profiles'])


def _make_vl_connection_row(*, name: str = 'Test VL', model: str = 'vl-model', enabled: bool = True) -> VlConnection:
    db = TestingSessionLocal()
    try:
        connection = VlConnection(
            name=name,
            base_url='https://vl.example.com',
            model=model,
            api_key_encrypted=security.encrypt_vl_api_key('secret-key'),
            system_prompt='',
            enabled=enabled,
        )
        db.add(connection)
        db.commit()
        db.refresh(connection)
        db.expunge(connection)
        return connection
    finally:
        db.close()


def test_get_paddle_capabilities_appends_vl_entries_static_profiles_first():
    connection = _make_vl_connection_row(name='Prod Vision', model='gpt-4o')

    caps = paddle_service.get_paddle_capabilities(vl_connections=[connection])
    profiles = caps['profiles']

    static_count = 8  # 6 ppocrv6 presets + paddlevl_1_6_0_9b + openai_vision
    assert [p['kind'] for p in profiles[:static_count]] == ['ocr'] * static_count
    vl_entry = profiles[static_count]
    assert vl_entry == {
        'value': f'vl:{connection.id}',
        'label': 'VL: Prod Vision',
        'description': 'gpt-4o — vision-language connection',
        'kind': 'vl',
    }


def test_resolve_profile_selection_static_profile_and_unknown_static_are_no_ops():
    db = TestingSessionLocal()
    try:
        assert paddle_service.resolve_profile_selection(db, 'ppocrv6_tiny') == {}
        # Deliberately un-validated here, same as today's silent clamp
        # downstream (paddle_service._resolve_profile) -- see
        # resolve_profile_selection's docstring.
        assert paddle_service.resolve_profile_selection(db, 'not-a-real-profile') == {}
        assert paddle_service.resolve_profile_selection(db, None) == {}
    finally:
        db.close()


def test_resolve_profile_selection_vl_profile_returns_settings_shape():
    connection = _make_vl_connection_row(name='Selectable Conn')
    db = TestingSessionLocal()
    try:
        resolved = paddle_service.resolve_profile_selection(db, f'vl:{connection.id}')
    finally:
        db.close()
    assert resolved == {
        'profile_id': f'vl:{connection.id}',
        'vl_connection_id': connection.id,
        'variant_label': 'Selectable Conn',
    }


def test_resolve_profile_selection_rejects_unknown_and_disabled_vl_connection():
    disabled = _make_vl_connection_row(enabled=False)
    db = TestingSessionLocal()
    try:
        with pytest.raises(paddle_service.HTTPException) as unknown_exc:
            paddle_service.resolve_profile_selection(db, 'vl:does-not-exist')
        assert unknown_exc.value.status_code == 422
        assert unknown_exc.value.detail == "Unknown profile 'vl:does-not-exist'"

        with pytest.raises(paddle_service.HTTPException) as disabled_exc:
            paddle_service.resolve_profile_selection(db, f'vl:{disabled.id}')
        assert disabled_exc.value.status_code == 422
        assert disabled_exc.value.detail == f"Unknown profile 'vl:{disabled.id}'"
    finally:
        db.close()


def test_vl_settings_for_worker_never_raises_and_keeps_connection_id():
    db = TestingSessionLocal()
    try:
        # Static profile: no-op, same as resolve_profile_selection.
        assert paddle_service.vl_settings_for_worker(db, 'ppocrv6_tiny') == {}
        # Unknown/deleted connection: does not raise (unlike
        # resolve_profile_selection) -- still carries vl_connection_id so
        # process_job's own disabled/missing-connection check can fail just
        # that one job later (see the function's docstring).
        assert paddle_service.vl_settings_for_worker(db, 'vl:does-not-exist') == {
            'profile_id': 'vl:does-not-exist',
            'vl_connection_id': 'does-not-exist',
        }
    finally:
        db.close()

    connection = _make_vl_connection_row(name='Worker Conn')
    db = TestingSessionLocal()
    try:
        resolved = paddle_service.vl_settings_for_worker(db, f'vl:{connection.id}')
    finally:
        db.close()
    assert resolved == {
        'profile_id': f'vl:{connection.id}',
        'vl_connection_id': connection.id,
        'variant_label': 'Worker Conn',
    }


def test_effective_pipeline_profile_id_translates_vl_to_openai_vision():
    assert paddle_service.effective_pipeline_profile_id('vl:some-connection-id') == 'openai_vision'
    assert paddle_service.effective_pipeline_profile_id('ppocrv6_tiny') == 'ppocrv6_tiny'
    assert paddle_service.effective_pipeline_profile_id(None) is None


def test_convert_to_markdown_uses_paddlevl_profile(monkeypatch, tmp_path):
    source = tmp_path / 'sample.pdf'
    source.write_bytes(b'%PDF-1.4 test')

    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny',
        'timeout_seconds': 30,
    })
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)
    monkeypatch.setattr(
        paddle_service,
        '_paddlevl_to_structure',
        lambda _source, _capability: (
            [
                {
                    'page_index': 0,
                    'parsing_res_list': [
                        {
                            'block_label': 'paragraph_title',
                            'block_content': 'VL title',
                            'block_bbox': [0, 0, 10, 10],
                            'block_id': 1,
                            'block_order': 1,
                        },
                        {
                            'block_label': 'text',
                            'block_content': 'VL text',
                            'block_bbox': [0, 10, 10, 20],
                            'block_id': 2,
                            'block_order': 2,
                        },
                    ],
                }
            ],
            {
                'raw_outputs': [
                    {
                        'json': {'res': {'confidence': 0.99}},
                    }
                ],
                'pdf_chunking': {'enabled': False, 'chunk_page_size': 1},
            },
        ),
    )

    markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='paddlevl_1_6_0_9b')
    assert 'VL title' in markdown
    assert 'VL text' in markdown
    assert details['engine'] == 'paddleocr'
    assert details['used_fallback'] is False
    assert details['profile_id'] == 'paddlevl_1_6_0_9b'
    assert details['converter'] == 'paddlevl-json-to-rag-markdown'


def test_convert_structure_to_markdown_renders_rag_blocks():
    markdown, stats = paddle_service._convert_structure_to_markdown(
        [
            {
                'page_index': 0,
                'parsing_res_list': [
                    {
                        'block_label': 'paragraph_title',
                        'block_content': 'Heading',
                        'block_bbox': [1, 2, 3, 4],
                        'block_id': 10,
                        'block_order': 1,
                    },
                    {
                        'block_label': 'table',
                        'block_content': '<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>',
                        'block_bbox': [5, 6, 7, 8],
                        'block_id': 11,
                        'block_order': 2,
                    },
                ],
            }
        ],
        source_name='test.pdf',
        profile_label='PP-OCRv6 tiny det + rec',
        metadata={
            'mode': 'collection',
            'email': 'team@example.com',
            'department': 'Sales',
            'profile_id': 'ppocrv6_tiny',
            'engine': 'paddleocr',
            'job_id': 'job-123',
            'document_version': 2,
            'content_sha256': 'abc123',
            'previous_job_id': 'job-122',
            'uploaded_by': 'alice',
            'team': 'Research',
            'tags': ['finance', 'invoices'],
        },
    )

    assert markdown.startswith('---\n')
    assert '## Heading' in markdown
    # yaml.safe_dump renders plain scalars unquoted (no more manual
    # f-string double-quoting).
    assert 'source: test.pdf' in markdown
    assert 'profile_id: ppocrv6_tiny' in markdown
    assert 'mode: collection' in markdown
    assert 'email: team@example.com' in markdown
    assert 'department: Sales' in markdown
    assert 'job_id: job-123' in markdown
    assert 'document_version: 2' in markdown
    assert 'content_sha256: abc123' in markdown
    assert 'previous_job_id: job-122' in markdown
    assert 'uploaded_by: alice' in markdown
    assert 'team: Research' in markdown
    assert 'tags:' in markdown and '- finance' in markdown and '- invoices' in markdown
    assert 'engine: paddleocr' in markdown
    assert 'used_fallback' not in markdown  # only included when true
    # Table rendered as markdown, not raw HTML
    assert '| A | B |' in markdown
    assert '| 1 | 2 |' in markdown
    assert '---' in markdown  # separator present
    assert stats['block_count'] == 2


def test_build_rag_frontmatter_omits_empty_optional_keys():
    frontmatter = paddle_service._build_rag_frontmatter(
        'plain.pdf', 3, 'PP-OCRv6 tiny det + rec', metadata={'engine': 'paddleocr', 'profile_id': 'ppocrv6_tiny'}
    )

    assert frontmatter.startswith('---\n')
    assert frontmatter.rstrip('\n').endswith('---')
    assert 'email:' not in frontmatter
    assert 'department:' not in frontmatter
    assert 'previous_job_id:' not in frontmatter
    assert 'uploaded_by:' not in frontmatter
    assert 'team:' not in frontmatter
    assert 'tags:' not in frontmatter
    assert 'used_fallback' not in frontmatter
    assert 'job_id: null' in frontmatter
    assert 'content_sha256: null' in frontmatter
    assert 'document_version: 1' in frontmatter


def test_build_rag_frontmatter_includes_used_fallback_only_when_true():
    frontmatter = paddle_service._build_rag_frontmatter(
        'plain.pdf', 1, 'pypdf fallback', metadata={'engine': 'pypdf-fallback', 'used_fallback': True}
    )
    assert 'used_fallback: true' in frontmatter


def _split_frontmatter(frontmatter: str) -> dict:
    """Parse a `_build_rag_frontmatter` block (`---\\n<yaml>---\\n`) with a
    real YAML parser instead of substring matching, so a value that itself
    contains a colon or a `---` line can't produce a false-positive (or
    false-negative) match. Mirrors _split_frontmatter in
    test_confluence_markdown.py, which the docstring on _build_rag_frontmatter
    calls out as the same discipline this function follows.
    """
    assert frontmatter.startswith('---\n')
    end = frontmatter.index('\n---\n', 3)
    return yaml.safe_load(frontmatter[4:end + 1])


def test_build_rag_frontmatter_includes_original_filename_when_present():
    frontmatter = paddle_service._build_rag_frontmatter(
        'a1b2c3.pdf', 2, 'PP-OCRv6 tiny det + rec',
        metadata={'engine': 'paddleocr', 'original_filename': 'Quarterly Report.pdf'},
    )
    data = _split_frontmatter(frontmatter)
    assert data['source'] == 'a1b2c3.pdf'
    assert data['original_filename'] == 'Quarterly Report.pdf'
    # Placed right after `source`, ahead of the rest of the block (A4).
    assert list(data.keys())[:2] == ['source', 'original_filename']


def test_build_rag_frontmatter_omits_original_filename_when_absent():
    frontmatter = paddle_service._build_rag_frontmatter(
        'a1b2c3.pdf', 2, 'PP-OCRv6 tiny det + rec', metadata={'engine': 'paddleocr'},
    )
    data = _split_frontmatter(frontmatter)
    assert data['source'] == 'a1b2c3.pdf'
    assert 'original_filename' not in data


@pytest.mark.parametrize(
    'hostile_filename',
    [
        'weird: name #1.pdf',
        'multi\nline\nname.pdf',
        '---\nsource: spoofed\n---.pdf',
    ],
)
def test_build_rag_frontmatter_original_filename_survives_yaml_hostile_names(hostile_filename):
    frontmatter = paddle_service._build_rag_frontmatter(
        'a1b2c3.pdf', 1, 'PP-OCRv6 tiny det + rec',
        metadata={'engine': 'paddleocr', 'original_filename': hostile_filename},
    )
    data = _split_frontmatter(frontmatter)
    # yaml.safe_dump quoting keeps the hostile filename as one scalar value
    # instead of letting it inject a sibling key or open a second document.
    assert data['original_filename'] == hostile_filename
    assert data['source'] == 'a1b2c3.pdf'


def test_convert_structure_to_markdown_bbox_coverage_no_boxes():
    _, stats = paddle_service._convert_structure_to_markdown(
        [
            {
                'page_index': 0,
                'parsing_res_list': [
                    {'block_label': 'text', 'block_content': 'no box here', 'block_id': 1, 'block_order': 1},
                    {'block_label': 'text', 'block_content': 'still no box', 'block_id': 2, 'block_order': 2},
                ],
            }
        ],
    )
    coverage = stats['bbox_coverage']
    assert coverage['blocks_total'] == 2
    assert coverage['blocks_with_bbox'] == 0
    assert coverage['keys_seen'] == []


def test_convert_structure_to_markdown_bbox_coverage_flat_list_is_counted():
    _, stats = paddle_service._convert_structure_to_markdown(
        [
            {
                'page_index': 0,
                'parsing_res_list': [
                    {
                        'block_label': 'text',
                        'block_content': 'boxed',
                        'block_bbox': [1, 2, 3, 4],
                        'block_id': 1,
                        'block_order': 1,
                    },
                ],
            }
        ],
    )
    coverage = stats['bbox_coverage']
    assert coverage['blocks_total'] == 1
    assert coverage['blocks_with_bbox'] == 1
    assert coverage['keys_seen'] == ['block_bbox']


def test_convert_structure_to_markdown_bbox_coverage_polygon_is_counted():
    _, stats = paddle_service._convert_structure_to_markdown(
        [
            {
                'page_index': 0,
                'parsing_res_list': [
                    {
                        'block_label': 'text',
                        'block_content': 'boxed',
                        'poly': [[0, 0], [10, 0], [10, 10], [0, 10]],
                        'block_id': 1,
                        'block_order': 1,
                    },
                ],
            }
        ],
    )
    coverage = stats['bbox_coverage']
    assert coverage['blocks_total'] == 1
    assert coverage['blocks_with_bbox'] == 1
    assert coverage['keys_seen'] == ['poly']


def test_convert_structure_to_markdown_bbox_coverage_reports_every_geometry_key():
    """A block carrying two geometry keys must report both.

    This is the real PaddleOCR-VL 1.6 shape: measured on a six-page scanned
    form, all 115 blocks carried `block_bbox` AND `block_polygon_points`.
    Reporting only the first match would hide the polygon -- precisely the
    richer shape a geometric label/value pairing would want.
    """
    _, stats = paddle_service._convert_structure_to_markdown(
        [
            {
                'page_index': 0,
                'parsing_res_list': [
                    {
                        'block_label': 'text',
                        'block_content': 'boxed twice',
                        'block_bbox': [0, 0, 10, 10],
                        'block_polygon_points': [[0, 0], [10, 0], [10, 10], [0, 10]],
                        'block_id': 1,
                        'block_order': 1,
                    },
                ],
            }
        ],
    )
    coverage = stats['bbox_coverage']
    assert coverage['blocks_total'] == 1
    # counted once as a block, but both key names surface
    assert coverage['blocks_with_bbox'] == 1
    assert coverage['keys_seen'] == ['block_bbox', 'block_polygon_points']


def test_convert_structure_to_markdown_bbox_coverage_broken_values_are_not_counted():
    _, stats = paddle_service._convert_structure_to_markdown(
        [
            {
                'page_index': 0,
                'parsing_res_list': [
                    {
                        'block_label': 'text', 'block_content': 'a', 'block_id': 1, 'block_order': 1,
                        'block_bbox': ['x', 'y', 'z', 'w'],  # strings, not numbers
                    },
                    {
                        'block_label': 'text', 'block_content': 'b', 'block_id': 2, 'block_order': 2,
                        'bbox': [1, 2, 3],  # flat but too short (needs >= 4)
                    },
                    {
                        'block_label': 'text', 'block_content': 'c', 'block_id': 3, 'block_order': 3,
                        'block_box': None,
                    },
                ],
            }
        ],
    )
    coverage = stats['bbox_coverage']
    assert coverage['blocks_total'] == 3
    assert coverage['blocks_with_bbox'] == 0
    assert coverage['keys_seen'] == []


# --- FEATURE: A8 -- frontmatter no longer double-separated -------------------
#
# _build_rag_frontmatter already ends its own block in a closing '---\n' YAML
# delimiter. Before A8, _convert_structure_to_markdown (and the pypdf/.eml
# fallback paths) treated that frontmatter as just another list item to join
# with '\n\n---\n\n', wedging a redundant separator right after it -- measured
# as 8 `^---$` lines across a real 6-page document (2 real YAML delimiters +
# 6 redundant join separators, one per page).

def test_prepend_frontmatter_joins_without_doubled_separator():
    frontmatter = '---\nsource: x\n---\n'
    result = paddle_service._prepend_frontmatter(frontmatter, 'body text')
    assert result == '---\nsource: x\n---\n\nbody text'
    assert '---\n\n---' not in result


def test_prepend_frontmatter_empty_body_returns_frontmatter_only():
    frontmatter = '---\nsource: x\n---\n'
    assert paddle_service._prepend_frontmatter(frontmatter, '') == frontmatter.strip()


def test_convert_structure_to_markdown_single_page_has_exactly_two_separator_lines():
    markdown, _ = paddle_service._convert_structure_to_markdown(
        [{'parsing_res_list': [{'block_label': 'text', 'block_content': 'Only page', 'block_id': 1, 'block_order': 1}]}],
    )
    # The two YAML frontmatter delimiters only -- no extra page separator is
    # needed (and none must be introduced) when there is nothing to separate
    # the frontmatter from but the page content itself.
    separator_lines = [line for line in markdown.splitlines() if line == '---']
    assert len(separator_lines) == 2


def test_convert_structure_to_markdown_two_pages_have_exactly_three_separator_lines():
    markdown, _ = paddle_service._convert_structure_to_markdown(
        [
            {'parsing_res_list': [{'block_label': 'text', 'block_content': 'Page one', 'block_id': 1, 'block_order': 1}]},
            {'parsing_res_list': [{'block_label': 'text', 'block_content': 'Page two', 'block_id': 1, 'block_order': 1}]},
        ],
    )
    # 2 YAML delimiters + exactly 1 real separator between the two pages --
    # NOT 2 + 2 (the A8 bug: a redundant separator between frontmatter and
    # the first page on top of the legitimate one between the two pages).
    separator_lines = [line for line in markdown.splitlines() if line == '---']
    assert len(separator_lines) == 3
    assert 'Page one' in markdown
    assert 'Page two' in markdown


def test_fallback_convert_with_frontmatter_does_not_double_separator(monkeypatch, tmp_path):
    source = tmp_path / 'sample.pdf'
    source.write_bytes(b'%PDF-1.4 test')

    class FakePage:
        def extract_text(self):
            return 'Hello from PDF'

    class FakeReader:
        def __init__(self, _path):
            self.pages = [FakePage()]

    monkeypatch.setattr(paddle_service, 'PdfReader', FakeReader)
    markdown, _ = paddle_service._fallback_convert_with_frontmatter(
        source, '.pdf', 'ppocrv6_tiny', paddle_service._PADDLE_PROFILES['ppocrv6_tiny'],
        None, 'test fallback reason', {'selected_device': 'cpu'},
    )
    separator_lines = [line for line in markdown.splitlines() if line == '---']
    assert len(separator_lines) == 2
    assert 'Hello from PDF' in markdown


def test_fallback_convert_with_frontmatter_wires_field_validation_into_quality_gate(monkeypatch, tmp_path):
    # B4 integration: field_validation.validate_document() is built and
    # tested standalone, but was not called from anywhere -- this proves the
    # fallback path actually runs it and surfaces the result through
    # evaluate_document_quality rather than silently dropping it.
    source = tmp_path / 'sample.pdf'
    source.write_bytes(b'%PDF-1.4 test')

    class FakePage:
        def extract_text(self):
            return 'IBAN: DE89370400450533013100'  # deliberately wrong checksum

    class FakeReader:
        def __init__(self, _path):
            self.pages = [FakePage()]

    monkeypatch.setattr(paddle_service, 'PdfReader', FakeReader)
    _markdown, details = paddle_service._fallback_convert_with_frontmatter(
        source, '.pdf', 'ppocrv6_tiny', paddle_service._PADDLE_PROFILES['ppocrv6_tiny'],
        None, 'test fallback reason', {'selected_device': 'cpu'},
    )
    quality_gate = details['quality_gate']
    assert any('Pruefziffer' in issue for issue in quality_gate['issues'])
    assert quality_gate['signals']['field_validation']['iban_invalid'] == 1


def test_eml_conversion_does_not_double_separator(tmp_path, monkeypatch):
    from email.mime.text import MIMEText

    msg = MIMEText('Plain body for separator check.', 'plain')
    eml_file = tmp_path / 'sep_check.eml'
    eml_file.write_bytes(msg.as_bytes())

    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny', 'timeout_seconds': 30,
    })

    markdown, _ = paddle_service.convert_to_markdown_with_details(str(eml_file), profile_id='ppocrv6_tiny')
    separator_lines = [line for line in markdown.splitlines() if line == '---']
    assert len(separator_lines) == 2


# --- .md / .xml uploads bypass OCR --------------------------------------------

def _no_paddle(monkeypatch):
    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny', 'timeout_seconds': 30,
    })
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: False)


def test_markdown_upload_is_passed_through_with_its_own_frontmatter_stripped(tmp_path, monkeypatch):
    _no_paddle(monkeypatch)
    md_file = tmp_path / 'notes.md'
    md_file.write_bytes('\ufeff---\ntitle: Eigene Notiz\n---\n\n# Kündigung\n\nDrei Monate zum Quartalsende.\n'.encode('utf-8'))

    markdown, details = paddle_service.convert_to_markdown_with_details(str(md_file), profile_id='ppocrv6_tiny')

    assert markdown.startswith('---\n')
    assert 'engine: text-md' in markdown
    assert 'source: notes.md' in markdown
    # Exactly one frontmatter block: ours. The upload's own was stripped.
    assert [line for line in markdown.splitlines() if line == '---'] == ['---', '---']
    assert 'title: Eigene Notiz' not in markdown
    assert '# Kündigung\n\nDrei Monate zum Quartalsende.' in markdown
    assert details['engine'] == 'text-md'
    assert details['page_count'] == 1
    assert details['used_fallback'] is False


def _uploaded_markdown_frontmatter(tmp_path, block: str) -> dict:
    md_file = tmp_path / 'notes.md'
    md_file.write_text(f'---\n{block}\n---\n\n# Tarif\n', encoding='utf-8')
    markdown, _ = paddle_service.convert_to_markdown_with_details(str(md_file), profile_id='ppocrv6_tiny')
    assert markdown.endswith('---\n\n# Tarif')
    return yaml.safe_load(markdown.split('---\n')[1])


def test_markdown_upload_keeps_what_its_author_says_about_the_content(tmp_path, monkeypatch):
    """Dropped, an expired or unfinished document would be found like any other."""
    _no_paddle(monkeypatch)
    plain = _uploaded_markdown_frontmatter(tmp_path, 'x: 1')
    kept = {
        'valid_from': '2025-01-01', 'valid_until': '2025-12-31', 'valid_to': '2025-12-31T12:00:00+01:00',
        'document_status': 'In Bearbeitung', 'answer_hint': 'Ja: "drei" Monate', 'document_type': 'tarif', 'language': 'de',
    }
    data = _uploaded_markdown_frontmatter(tmp_path, '\n'.join([
        'valid_from: 2025-01-01', "valid_until: '2025-12-31'", 'valid_to: 2025-12-31T12:00:00+01:00',
        'document_status: In Bearbeitung', """answer_hint: 'Ja: "drei" Monate'""", 'document_type: tarif', 'language: de',
        # What the pipeline writes itself, and what it does not know.
        'source: x', 'job_id: x', 'collection: hr', 'uploaded_by: boss', 'title: x', 'classification: public', 'tags: [x]',
    ]))
    assert {key: value for key, value in data.items() if key in kept} == kept
    assert {key: value for key, value in data.items() if key not in (*kept, 'processed_at')} == {
        key: value for key, value in plain.items() if key != 'processed_at'
    }


@pytest.mark.parametrize('block', [
    'document_status:', 'document_status: ~', 'document_status: ""', 'document_status: [a]', 'document_status: {a: b}',
    'a: &a [x]\ndocument_status: *a', '<<: {document_status: x}', '[document_status]', '[a]: b', 'Nur Text', '', 'document_status: "x',
    'a: ' + '[' * 5000,
])
def test_markdown_upload_with_unusable_frontmatter_is_still_converted(tmp_path, monkeypatch, block):
    _no_paddle(monkeypatch)
    assert 'document_status' not in _uploaded_markdown_frontmatter(tmp_path, block)


def test_xml_upload_is_rendered_as_an_outline(tmp_path, monkeypatch):
    _no_paddle(monkeypatch)
    xml_file = tmp_path / 'vertrag.xml'
    xml_file.write_text(
        '<?xml version="1.0"?>\n<!-- kommentar -->\n'
        '<vertrag xmlns="urn:x" id="V-1">\n'
        '  <titel>Arbeitsvertrag</titel>\n'
        '  <klauseln>\n'
        '    <klausel nr="7">Kündigungsfrist:\n   drei Monate</klausel>\n'
        '    <klausel nr="8"><text>Probezeit</text><dauer>6 Monate</dauer></klausel>\n'
        '  </klauseln>\n'
        '</vertrag>\n',
        encoding='utf-8',
    )

    markdown, details = paddle_service.convert_to_markdown_with_details(str(xml_file), profile_id='ppocrv6_tiny')

    assert 'engine: text-xml' in markdown
    body = markdown.split('---\n', 2)[2]
    assert '# vertrag (id=V-1)' in body  # namespace stripped, attributes kept
    assert '## titel\n\nArbeitsvertrag' in body
    assert '## klauseln' in body
    assert '- **klausel (nr=7)**: Kündigungsfrist: drei Monate' in body  # whitespace collapsed
    assert '- **klausel (nr=8)**\n  - **text**: Probezeit\n  - **dauer**: 6 Monate' in body
    assert 'kommentar' not in body
    assert details['engine'] == 'text-xml'


def test_xml_content_export_renders_embedded_html_as_articles(tmp_path, monkeypatch):
    _no_paddle(monkeypatch)
    table = (
        '<table><tr><td style="background-color:#cccccc"><strong><strong>Akupunktur</strong></strong></td>'
        '<td style="background-color:#cccccc">Leistung</td><td style="background-color:#cccccc">Hinweise</td></tr>'
        '<tr><td style="background-color:#cccccc">Tarif A</td><td><ul><li>erstatten&nbsp;&nbsp;&nbsp;</li></ul></td>'
        '<td rowspan="2"><ul><li>GOÄ 269</li></ul></td></tr>'
        '<tr><td style="background-color:#cccccc">Tarif B</td><td>keine Erstattung</td></tr></table>'
    )
    xml_file = tmp_path / 'export.xml'
    xml_file.write_text(
        '<?xml version="1.0"?>\n<export>\n'
        '<node id="f0" title="Behandlungen">\n'
        f'  <node id="n1" title="Akupunktur"><text id="a1b2c3d4e5f6" title="Akupunktur"><![CDATA[{table}]]></text>'
        '<author>Team KV</author></node>\n'
        f'  <node id="n2" title="Nadeltherapie"><text id="a1b2c3d4e5f6" title="Akupunktur"><![CDATA[{table}]]></text></node>\n'
        '  <node id="n3" title="Laser"><text id="b1" title="Laserakupunktur"><![CDATA['
        '<p>wie <a href="#!/view/x9/text/_id/a1b2c3d4e5f6">s. hier</a>, <a href="#">Anhang</a></p>'
        '<table><tr><td><x-foldout foldout-header="Vertrag\u200b">'
        '<table><tr><td style="background-color:#cccccc">Beginn</td><td><ul><li>12/2025</li></ul></td></tr></table>'
        '</x-foldout></td></tr></table>'
        ']]></text></node>\n'
        '</node>\n</export>\n',
        encoding='utf-8',
    )

    markdown, details = paddle_service.convert_to_markdown_with_details(str(xml_file), profile_id='ppocrv6_tiny')

    body = markdown.split('---\n', 2)[2]
    assert details['engine'] == 'text-xml'
    assert '# Behandlungen\n\n## Akupunktur\n\n**Stichworte:** Nadeltherapie\n\n- **author**: Team KV' in body
    assert body.count('## Akupunktur') == 1  # exported twice, rendered once
    # Header row -> repeated column labels; rowspan cell repeated per record.
    assert (
        '**Tarif A**\n- **Leistung:**\n  - erstatten\n- **Hinweise:**\n  - GOÄ 269\n\n'
        '**Tarif B**\n- **Leistung:** keine Erstattung\n- **Hinweise:**\n  - GOÄ 269'
    ) in body
    # Internal link resolved to the target title, attachment link unwrapped,
    # one-column layout table and foldout unwrapped into a section.
    assert '## Laserakupunktur\n\n**Stichworte:** Laser\n\nwie s. hier → Akupunktur, Anhang\n\n### Vertrag\n\n**Beginn**\n- 12/2025' in body
    for noise in ('<td', '&nbsp;', '\xa0', '\u200b', 'a1b2c3d4e5f6', '#!/', '****', 'id='):
        assert noise not in body


def test_vtt_upload_is_rendered_as_a_meeting_transcript(tmp_path, monkeypatch):
    _no_paddle(monkeypatch)
    vtt_file = tmp_path / 'upload-uuid.vtt'
    vtt_file.write_text(
        'WEBVTT\n\n'
        '00:00:00.000 --> 00:00:02.000\n<v Max>Recording has started.</v>\n\n'
        '00:00:02.000 --> 00:00:04.000\n<v Max>Wir beginnen.</v>\n\n'
        '00:00:04.000 --> 00:00:06.000\n<v Anna>Einverstanden.</v>\n',
        encoding='utf-8',
    )

    markdown, details = paddle_service.convert_to_markdown_with_details(
        str(vtt_file), profile_id='ppocrv6_tiny', metadata={'original_filename': 'Jour fixe 2026-10-20.vtt'}
    )

    assert 'engine: text-vtt' in markdown
    body = markdown.split('---\n', 2)[2]
    assert body.lstrip('\n').startswith('# Jour fixe 2026-10-20\n')
    assert '**Teilnehmende:** Max, Anna' in body
    assert 'Recording has started' not in body
    assert '**Max** [00:00:02]: Wir beginnen.' in body
    assert '**Anna** [00:00:04]: Einverstanden.' in body
    assert details['engine'] == 'text-vtt'
    assert details['page_count'] == 1


def test_docx_upload_is_read_natively_without_ocr(tmp_path, monkeypatch):
    # PaddleX accepts only PDF and images: a .docx through OCR always failed
    # ("PP-StructureV3 produced no results"), even with PaddleOCR installed.
    import zipfile

    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)
    monkeypatch.setattr(
        paddle_service, '_paddleocr_to_structure',
        lambda *_args: pytest.fail('a .docx must not go through OCR'),
    )
    docx = tmp_path / 'upload-uuid.docx'
    w = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    with zipfile.ZipFile(docx, 'w') as archive:
        archive.writestr('word/document.xml', (
            f'<w:document xmlns:w="{w}"><w:body>'
            '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Reisekosten</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>Gilt ab 2026.</w:t></w:r></w:p>'
            '</w:body></w:document>'
        ))
        archive.writestr('word/styles.xml', (
            f'<w:styles xmlns:w="{w}"><w:style w:type="paragraph" w:styleId="Heading1">'
            '<w:name w:val="heading 1"/></w:style></w:styles>'
        ))

    markdown, details = paddle_service.convert_to_markdown_with_details(str(docx), profile_id='ppocrv6_tiny')

    assert 'engine: docx-native' in markdown
    assert markdown.split('---\n', 2)[2].strip() == '# Reisekosten\n\nGilt ab 2026.'
    assert details['engine'] == 'docx-native'
    assert details['page_count'] == 1


def _minimal_docx(path, paragraphs: list[str]) -> None:
    import zipfile
    from xml.sax.saxutils import escape

    w = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    body = ''.join(f'<w:p><w:r><w:t>{escape(text)}</w:t></w:r></w:p>' for text in paragraphs)
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('word/document.xml', f'<w:document xmlns:w="{w}"><w:body>{body}</w:body></w:document>')


def test_long_native_prose_is_not_graded_down_by_ocr_noise_heuristics(tmp_path, monkeypatch):
    # The repeated-token share grows with length: a 5k-word Word document
    # was graded C (review required, never auto-released) although nothing
    # was recognised -- the text is the author's own.
    _no_paddle(monkeypatch)
    sentence = 'Die Reisekosten werden nach der Richtlinie der Abteilung erstattet, sofern der Antrag vorliegt.'
    docx = tmp_path / 'long.docx'
    _minimal_docx(docx, [f'{n}. {sentence}' for n in range(400)])

    markdown, details = paddle_service.convert_to_markdown_with_details(str(docx), profile_id='ppocrv6_tiny')

    assert evaluate_document_quality(markdown)['grade'] == 'C'  # what the OCR heuristics alone say
    assert details['quality_gate']['grade'] == 'A'
    assert details['quality_gate']['signals']['native_text'] is True


def test_attachment_page_markers_do_not_leak_into_the_mail(tmp_path, monkeypatch):
    import zipfile
    from email.mime.application import MIMEApplication
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    _no_paddle(monkeypatch)
    p = 'http://schemas.openxmlformats.org/presentationml/2006/main'
    a = 'http://schemas.openxmlformats.org/drawingml/2006/main'
    r = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    deck = tmp_path / 'deck.pptx'
    with zipfile.ZipFile(deck, 'w') as archive:
        archive.writestr('ppt/presentation.xml', (
            f'<p:presentation xmlns:p="{p}" xmlns:r="{r}"><p:sldIdLst>'
            '<p:sldId id="256" r:id="rId1"/><p:sldId id="257" r:id="rId2"/></p:sldIdLst></p:presentation>'
        ))
        archive.writestr('ppt/_rels/presentation.xml.rels', (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{r}/slide" Target="slides/slide1.xml"/>'
            f'<Relationship Id="rId2" Type="{r}/slide" Target="slides/slide2.xml"/></Relationships>'
        ))
        for number in (1, 2):
            archive.writestr(f'ppt/slides/slide{number}.xml', (
                f'<p:sld xmlns:p="{p}" xmlns:a="{a}"><p:cSld><p:spTree><p:sp><p:nvSpPr><p:nvPr/></p:nvSpPr>'
                f'<p:txBody><a:p><a:r><a:t>Folieninhalt {number}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
            ))
    contract = tmp_path / 'vertrag.docx'
    _minimal_docx(contract, ['Vertragstext'])
    msg = MIMEMultipart()
    msg['Subject'] = 'Unterlagen'
    msg.attach(MIMEText('Anbei die Folien und der Vertrag.', 'plain'))
    for path, subtype in ((deck, 'vnd.openxmlformats-officedocument.presentationml.presentation'),
                          (contract, 'vnd.openxmlformats-officedocument.wordprocessingml.document')):
        part = MIMEApplication(path.read_bytes(), _subtype=subtype)
        part.add_header('Content-Disposition', 'attachment', filename=path.name)
        msg.attach(part)
    eml = tmp_path / 'mail.eml'
    eml.write_bytes(msg.as_bytes())

    markdown, details = paddle_service.convert_to_markdown_with_details(str(eml), profile_id='ppocrv6_tiny')

    assert 'Folieninhalt 1' in markdown and 'Folieninhalt 2' in markdown and 'Vertragstext' in markdown
    assert '<!-- page:' not in markdown
    assert details['page_count'] == 3  # two slides plus the contract


def test_vtt_upload_applies_transcript_instructions_through_the_refiner(tmp_path, monkeypatch):
    from app.services import transcript_refine

    _no_paddle(monkeypatch)
    vtt_file = tmp_path / 'upload-uuid.vtt'
    vtt_file.write_text('WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n<v Max Mustermann>Wir beginnen.</v>\n', encoding='utf-8')
    refinement = transcript_refine.TranscriptRefinement(
        instructions='Kürze Max Mustermann zu Max', base_url='https://llm.example.com', model='m', api_key='',
        timeout_seconds=10.0, temperature=None, provider_name='Zentral',
    )
    seen: dict[str, object] = {}

    def fake_refine(body: str, passed):
        seen['body'] = body
        seen['refinement'] = passed
        return body.replace('Max Mustermann', 'Max')

    monkeypatch.setattr(transcript_refine, 'refine_transcript', fake_refine)

    markdown, details = paddle_service.convert_to_markdown_with_details(
        str(vtt_file), profile_id='ppocrv6_tiny', transcript_refinement=refinement
    )

    assert seen['refinement'] is refinement
    assert '**Max Mustermann** [00:00:00]: Wir beginnen.' in seen['body']  # refiner sees the rendered transcript
    assert '**Max** [00:00:00]: Wir beginnen.' in markdown
    assert 'Mustermann' not in markdown.split('---\n', 2)[2]
    assert details['transcript_instructions_applied'] is True

    # Instructions never touch other text uploads.
    md_file = tmp_path / 'notes.md'
    md_file.write_text('# Max Mustermann\n', encoding='utf-8')
    seen.clear()
    markdown, details = paddle_service.convert_to_markdown_with_details(
        str(md_file), profile_id='ppocrv6_tiny', transcript_refinement=refinement
    )
    assert not seen
    assert '# Max Mustermann' in markdown
    assert 'transcript_instructions_applied' not in details


def test_malformed_xml_upload_fails_loudly(tmp_path, monkeypatch):
    _no_paddle(monkeypatch)
    xml_file = tmp_path / 'broken.xml'
    xml_file.write_text('<a><b></a>', encoding='utf-8')

    with pytest.raises(RuntimeError, match=r'Failed to convert \.xml file'):
        paddle_service.convert_to_markdown_with_details(str(xml_file), profile_id='ppocrv6_tiny')


# --- FEATURE: B1 wiring -- normalize_form_latex is called label-independently -

def test_convert_structure_to_markdown_applies_form_latex_normalization():
    markdown, _ = paddle_service._convert_structure_to_markdown(
        [{'parsing_res_list': [
            {
                'block_label': 'text',
                'block_content': r'Nachname: $ \underline{\text{Mueller}} $',
                'block_id': 1,
                'block_order': 1,
            },
        ]}],
    )
    assert 'Nachname: Mueller' in markdown
    assert '\\underline' not in markdown


def test_convert_structure_to_markdown_leaves_real_math_untouched():
    markdown, _ = paddle_service._convert_structure_to_markdown(
        [{'parsing_res_list': [
            {'block_label': 'text', 'block_content': r'$E = mc^2$', 'block_id': 1, 'block_order': 1},
        ]}],
    )
    assert r'$E = mc^2$' in markdown


# --- FEATURE: A3 -- checkbox glyphs unified end-to-end ------------------------

def test_convert_structure_to_markdown_unifies_checkbox_glyphs():
    markdown, _ = paddle_service._convert_structure_to_markdown(
        [{'parsing_res_list': [
            {'block_label': 'text', 'block_content': '☒ ja  ☐ nein', 'block_id': 1, 'block_order': 1},
        ]}],
    )
    assert '[x] ja [ ] nein' in markdown
    assert '☒' not in markdown and '☐' not in markdown


# --- FEATURE: B2 -- repeated header/footer/number boilerplate deduplication --
#
# Measured: 80x footer address, 47+6x "Seite X von Y", 42x "> Versicherungsnummer"
# repeated across pages -- ~18.4% of all non-empty lines. header/footer/number
# blocks measure block_order=None and sort to the end of each page (see the
# sort key in _convert_structure_to_markdown), which is why they show up as
# scattered blockquotes there; dedup tracks the pattern globally across the
# whole document regardless of that per-page position.

def test_convert_structure_to_markdown_deduplicates_repeated_footer_across_pages():
    markdown, stats = paddle_service._convert_structure_to_markdown(
        [
            {'parsing_res_list': [
                {'block_label': 'text', 'block_content': 'Page one body', 'block_id': 1, 'block_order': 1},
                {'block_label': 'footer', 'block_content': 'Musterstrasse 1, 12345 Musterstadt', 'block_id': 2, 'block_order': None},
            ]},
            {'parsing_res_list': [
                {'block_label': 'text', 'block_content': 'Page two body', 'block_id': 1, 'block_order': 1},
                {'block_label': 'footer', 'block_content': 'Musterstrasse 1, 12345 Musterstadt', 'block_id': 2, 'block_order': None},
            ]},
        ],
    )
    assert markdown.count('Musterstrasse 1, 12345 Musterstadt') == 1
    assert 'Page one body' in markdown
    assert 'Page two body' in markdown
    # The suppressed repeat does not count as a rendered block either.
    assert stats['block_count'] == 3


def test_convert_structure_to_markdown_deduplicates_page_numbers_via_digit_folding():
    """'Seite 2 von 6' and 'Seite 3 von 6' must compare equal for dedup
    purposes -- the digit-run-to-'#' normalization is what makes that work.
    """
    markdown, _ = paddle_service._convert_structure_to_markdown(
        [
            {'parsing_res_list': [
                {'block_label': 'number', 'block_content': 'Seite 2 von 6', 'block_id': 1, 'block_order': None},
            ]},
            {'parsing_res_list': [
                {'block_label': 'number', 'block_content': 'Seite 3 von 6', 'block_id': 1, 'block_order': None},
            ]},
        ],
    )
    assert 'Seite 2 von 6' in markdown
    assert 'Seite 3 von 6' not in markdown


def test_convert_structure_to_markdown_boilerplate_appearing_once_is_kept():
    """Nothing is deduplicated that only occurs once."""
    markdown, _ = paddle_service._convert_structure_to_markdown(
        [{'parsing_res_list': [
            {'block_label': 'footer', 'block_content': 'Only ever appears once', 'block_id': 1, 'block_order': None},
        ]}],
    )
    assert 'Only ever appears once' in markdown


def test_convert_structure_to_markdown_text_blocks_with_same_numbers_are_not_deduplicated():
    """Digit-folding must NOT apply to 'text'-labelled blocks -- collapsing
    it there would falsely treat two distinct field values (or one value
    genuinely repeated across pages, e.g. a total carried forward) as
    boilerplate and silently drop it.
    """
    markdown, stats = paddle_service._convert_structure_to_markdown(
        [
            {'parsing_res_list': [
                {'block_label': 'text', 'block_content': 'Betrag: 100 EUR', 'block_id': 1, 'block_order': 1},
            ]},
            {'parsing_res_list': [
                {'block_label': 'text', 'block_content': 'Betrag: 100 EUR', 'block_id': 1, 'block_order': 1},
            ]},
        ],
    )
    assert markdown.count('Betrag: 100 EUR') == 2
    assert stats['block_count'] == 2


def test_convert_structure_to_markdown_boilerplate_dedup_can_be_disabled(monkeypatch):
    """The module-level switch (no config system needed) restores the
    repeat-every-page behavior wholesale."""
    monkeypatch.setattr(paddle_service, '_DEDUPLICATE_REPEATED_BOILERPLATE', False)
    markdown, _ = paddle_service._convert_structure_to_markdown(
        [
            {'parsing_res_list': [
                {'block_label': 'footer', 'block_content': 'Repeat me', 'block_id': 1, 'block_order': None},
            ]},
            {'parsing_res_list': [
                {'block_label': 'footer', 'block_content': 'Repeat me', 'block_id': 1, 'block_order': None},
            ]},
        ],
    )
    assert markdown.count('Repeat me') == 2


def test_evaluate_document_quality_prefers_clean_high_confidence_documents():
    quality = evaluate_document_quality(
        '# Title\n\nClean document with table content.',
        page_structures=[
            {
                'parsing_res_list': [
                    {'block_label': 'paragraph_title', 'block_content': 'Title', 'block_order': 1},
                    {'block_label': 'table', 'block_content': '| A | B |', 'block_order': 2},
                ]
            }
        ],
        raw_outputs=[{'json': {'res': {'dt_scores': [0.98, 0.97], 'rec_score': 0.99}}}],
        block_stats={'page_count': 1, 'block_count': 2, 'block_labels': {'paragraph_title': 1, 'table': 1}},
    )

    assert quality['grade'] == 'A'
    assert quality['recommendation'] == 'allow'
    assert quality['score'] >= 0.9


def test_evaluate_document_quality_penalizes_noise():
    quality = evaluate_document_quality('@@@ @@ @@@\n@@@ @@ @@@\n@@@ @@ @@@')

    assert quality['grade'] == 'C'
    assert quality['recommendation'] == 'block'


# --- FEATURE: VL connection benchmarking (vl_override) ------------------------
#
# _openai_vision_to_structure requires `import pypdfium2` to succeed as an
# availability check even on the non-PDF (image) path exercised below, which
# never actually calls into it -- pypdfium2 isn't installed in this test
# environment, so a bare, empty stand-in module is injected into
# sys.modules for the duration of each test (the real `import pypdfium2`
# statement resolves from sys.modules first, before touching the loader).

def _install_fake_pypdfium2(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, 'pypdfium2', types.ModuleType('pypdfium2'))


def test_openai_vision_env_based_path_unaffected_when_vl_override_is_none(monkeypatch, tmp_path):
    _install_fake_pypdfium2(monkeypatch)
    source = tmp_path / 'sample.png'
    source.write_bytes(b'\x89PNG\r\n\x1a\nfakepng')

    calls = []

    def fake_call(*, api_base, bearer_token, model_name, system_prompt, image_b64, page_num, connection_label):
        calls.append({
            'api_base': api_base,
            'bearer_token': bearer_token,
            'model_name': model_name,
            'system_prompt': system_prompt,
            'page_num': page_num,
            'connection_label': connection_label,
        })
        return 'extracted markdown'

    monkeypatch.setattr(paddle_service, '_call_vision_chat_api', fake_call)
    monkeypatch.setattr(paddle_service.settings, 'openai_api_base_url', 'https://api.example.com')
    monkeypatch.setattr(paddle_service.settings, 'openai_api_bearer_token', 'env-token')

    page_structures, meta = paddle_service._openai_vision_to_structure(
        source, {'vision_model': 'gpt-4o-mini'}, vl_override=None
    )

    assert len(calls) == 1
    # Byte-identical to the pre-override behavior: env settings and the
    # profile's vision_model/default prompt flow through untouched.
    assert calls[0]['api_base'] == 'https://api.example.com'
    assert calls[0]['bearer_token'] == 'env-token'
    assert calls[0]['model_name'] == 'gpt-4o-mini'
    assert 'precise document OCR' in calls[0]['system_prompt']
    # No VlConnection on the env-based path -- generic, non-secret label.
    assert calls[0]['connection_label'] == 'OpenAI vision (env-configured)'
    assert meta['vision_model'] == 'gpt-4o-mini'
    assert meta['api_base'] == 'https://api.example.com'
    assert page_structures[0]['parsing_res_list'][0]['block_content'] == 'extracted markdown'


def test_openai_vision_vl_override_takes_priority_over_env(monkeypatch, tmp_path):
    _install_fake_pypdfium2(monkeypatch)
    source = tmp_path / 'sample.png'
    source.write_bytes(b'\x89PNG\r\n\x1a\nfakepng')

    calls = []

    def fake_call(*, api_base, bearer_token, model_name, system_prompt, image_b64, page_num, connection_label):
        calls.append({
            'api_base': api_base, 'bearer_token': bearer_token,
            'model_name': model_name, 'system_prompt': system_prompt,
            'connection_label': connection_label,
        })
        return 'override markdown'

    monkeypatch.setattr(paddle_service, '_call_vision_chat_api', fake_call)
    # Env is configured too, but the override must win on every field.
    monkeypatch.setattr(paddle_service.settings, 'openai_api_base_url', 'https://env.example.com')
    monkeypatch.setattr(paddle_service.settings, 'openai_api_bearer_token', 'env-token')

    override = {
        'base_url': 'https://vl-connection.internal:8080/',
        'api_key': 'connection-key',
        'model': 'qwen-vl',
        'system_prompt': 'Custom system prompt for this connection.',
        'name': 'My Internal VL Connection',
    }

    page_structures, meta = paddle_service._openai_vision_to_structure(
        source, {'vision_model': 'gpt-4o'}, vl_override=override
    )

    assert len(calls) == 1
    assert calls[0]['api_base'] == 'https://vl-connection.internal:8080'
    assert calls[0]['bearer_token'] == 'connection-key'
    assert calls[0]['model_name'] == 'qwen-vl'
    assert calls[0]['system_prompt'] == 'Custom system prompt for this connection.'
    # The connection's name, never its base_url, is what error messages show.
    assert calls[0]['connection_label'] == 'My Internal VL Connection'
    assert meta['vision_model'] == 'qwen-vl'
    assert meta['api_base'] == 'https://vl-connection.internal:8080'
    assert page_structures[0]['parsing_res_list'][0]['block_content'] == 'override markdown'


def test_call_vision_chat_api_unreachable_omits_api_base_uses_connection_label(monkeypatch, caplog):
    """The admin-configured base_url (may point at an internal/VPC-only
    host) must never appear in the RuntimeError raised here -- it lands
    verbatim in job.error_message, processing_info.execution.fallback_reason,
    and the benchmark report/export, all readable by any teammate who can
    see the job/run, not just admins. It is kept out of the worker log
    stream too (which feeds the admin Logs tab); the connection label is
    the operator-facing identifier, the URL lives in the VL connections tab."""
    secret_host = 'https://vl-internal.example.corp:9443'

    # SafeFetchError messages embed the URL that was being fetched -- exactly
    # what must not escape into the raised message or the log stream.
    _fake_safe_fetch(
        monkeypatch,
        raises=paddle_service.safe_fetch_module.SafeFetchError(
            f'connection refused fetching {secret_host!r}'
        ),
    )

    with caplog.at_level('WARNING'):
        with pytest.raises(RuntimeError) as exc_info:
            paddle_service._call_vision_chat_api(
                api_base=secret_host,
                bearer_token='secret-token',
                model_name='m',
                system_prompt='p',
                image_b64='aGk=',
                page_num=1,
                connection_label='Prod VL Connection',
            )

    message = str(exc_info.value)
    assert message == 'VL endpoint "Prod VL Connection" unreachable for page 1'
    assert secret_host not in message

    # The URL stays out of the log stream as well; the label identifies the connection.
    assert not any(secret_host in record.getMessage() for record in caplog.records)
    assert any('Prod VL Connection' in record.getMessage() for record in caplog.records)


def test_call_vision_chat_api_http_error_omits_api_base_uses_connection_label(monkeypatch, caplog):
    secret_host = 'https://vl-internal.example.corp:9443'

    _fake_safe_fetch(monkeypatch, status=500, body=b'boom')

    with caplog.at_level('WARNING'):
        with pytest.raises(RuntimeError) as exc_info:
            paddle_service._call_vision_chat_api(
                api_base=secret_host,
                bearer_token='secret-token',
                model_name='m',
                system_prompt='p',
                image_b64='aGk=',
                page_num=3,
                connection_label='Prod VL Connection',
            )

    message = str(exc_info.value)
    assert message == 'VL endpoint "Prod VL Connection" returned HTTP 500 for page 3'
    # The response body stays in the server-side log only.
    assert 'boom' not in message
    assert any('boom' in record.getMessage() for record in caplog.records)
    assert secret_host not in message
    assert not any(secret_host in record.getMessage() for record in caplog.records)
    assert any('Prod VL Connection' in record.getMessage() for record in caplog.records)


def test_openai_vision_to_structure_propagates_connection_label_not_base_url(monkeypatch, tmp_path):
    """End-to-end wiring check (real `_call_vision_chat_api`, not mocked):
    a VlConnection's base_url must not survive into the RuntimeError that
    `_openai_vision_to_structure` lets propagate -- that message is what
    ultimately becomes job.error_message / fallback_reason and the
    benchmark report/export."""
    _install_fake_pypdfium2(monkeypatch)
    source = tmp_path / 'sample.png'
    source.write_bytes(b'\x89PNG\r\n\x1a\nfakepng')

    secret_host = 'https://vl-internal.example.corp:9443'

    # Stub safe_fetch rather than relying on the host failing to resolve --
    # otherwise this asserts nothing on a network where it does.
    _fake_safe_fetch(
        monkeypatch,
        raises=paddle_service.safe_fetch_module.SafeFetchError(f'connection refused fetching {secret_host!r}'),
    )

    override = {
        'base_url': secret_host,
        'api_key': 'k',
        'model': 'm',
        'system_prompt': '',
        'name': 'Prod VL Connection',
    }

    with pytest.raises(RuntimeError) as exc_info:
        paddle_service._openai_vision_to_structure(source, {'vision_model': 'gpt-4o'}, vl_override=override)

    message = str(exc_info.value)
    assert secret_host not in message
    assert 'Prod VL Connection' in message


def test_openai_vision_missing_config_still_raises_with_override_absent(monkeypatch, tmp_path):
    _install_fake_pypdfium2(monkeypatch)
    source = tmp_path / 'sample.png'
    source.write_bytes(b'\x89PNG\r\n\x1a\nfakepng')

    monkeypatch.setattr(paddle_service.settings, 'openai_api_base_url', '')
    monkeypatch.setattr(paddle_service.settings, 'openai_api_bearer_token', '')

    with pytest.raises(RuntimeError, match='OPENAI_API_BASE_URL'):
        paddle_service._openai_vision_to_structure(source, {}, vl_override=None)


def test_convert_to_markdown_forwards_vl_override_only_for_openai_vision(monkeypatch, tmp_path):
    source = tmp_path / 'sample.pdf'
    source.write_bytes(b'%PDF-1.4 test')

    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny', 'timeout_seconds': 30,
    })
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)

    seen_overrides = []

    def fake_openai_vision(source_arg, profile_arg, *, vl_override=None):
        seen_overrides.append(vl_override)
        return (
            [{'parsing_res_list': [
                {'block_label': 'llm_markdown', 'block_content': 'vl text', 'block_order': 0, 'block_id': 0}
            ]}],
            {'raw_outputs': [], 'pdf_chunking': {'enabled': False, 'chunk_page_size': 1}, 'vision_model': 'x', 'api_base': 'y'},
        )

    monkeypatch.setattr(paddle_service, '_openai_vision_to_structure', fake_openai_vision)

    override = {'base_url': 'https://x', 'api_key': 'k', 'model': 'm', 'system_prompt': ''}
    markdown, details = paddle_service.convert_to_markdown_with_details(
        str(source), profile_id='openai_vision', vl_override=override
    )
    assert seen_overrides == [override]
    assert 'vl text' in markdown


def test_convert_to_markdown_ignores_vl_override_for_non_vl_profile(monkeypatch, tmp_path):
    source = tmp_path / 'sample.pdf'
    source.write_bytes(b'%PDF-1.4 test')

    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny', 'timeout_seconds': 30,
    })
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)

    def fake_ppstructure(_source, _profile_id, _profile, _capability):
        return (
            [{'parsing_res_list': [
                {'block_label': 'text', 'block_content': 'ocr text', 'block_order': 0, 'block_id': 0}
            ]}],
            {'raw_outputs': [], 'pdf_chunking': None},
        )

    # A vl_override accidentally forwarded into the ppstructurev3 path would
    # raise TypeError here (it takes no such kwarg) -- this call succeeding
    # is the proof it was never passed through.
    monkeypatch.setattr(paddle_service, '_paddleocr_to_structure', fake_ppstructure)

    override = {'base_url': 'https://x', 'api_key': 'k', 'model': 'm', 'system_prompt': ''}
    markdown, details = paddle_service.convert_to_markdown_with_details(
        str(source), profile_id='ppocrv6_tiny', vl_override=override
    )
    assert 'ocr text' in markdown
    assert details['engine'] == 'paddleocr'


# --- FEATURE: VL connection admin /test probe (test_vl_connection) ------------
#
# The VL calls go through app.services.safe_fetch (SSRF protection, DNS-pinning,
# per-hop redirect checks), so these tests stub safe_fetch rather than urlopen.

def _fake_safe_fetch(monkeypatch, *, status=200, body=b'{"choices": []}', captured=None, raises=None):
    """Replace safe_fetch with a stub; record what it was called with."""
    def fake(url, *, method='GET', headers=None, body=None, timeout=5.0, max_redirects=5,
             max_bytes=2 * 1024 * 1024, allowed_private_hosts=None, **kwargs):
        if captured is not None:
            captured['url'] = url
            captured['method'] = method
            captured['timeout'] = timeout
            captured['auth'] = (headers or {}).get('Authorization')
            captured['allowed_private_hosts'] = allowed_private_hosts
        if raises is not None:
            raise raises
        return paddle_service.safe_fetch_module.SafeFetchResponse(
            status_code=status, headers={}, body=_fake_body, final_url=url
        )
    global _fake_body
    _fake_body = body
    monkeypatch.setattr(paddle_service.safe_fetch_module, 'safe_fetch', fake)


_fake_body = b''


def test_test_vl_connection_success(monkeypatch):
    captured = {}

    _fake_safe_fetch(monkeypatch, captured=captured)

    result = paddle_service.test_vl_connection(
        'https://vl.example.com/', 'model-x', 'key-x', 'custom prompt', timeout_seconds=5
    )
    assert result == {'ok': True, 'detail': 'Connected', 'latency_ms': result['latency_ms']}
    assert isinstance(result['latency_ms'], int)
    assert result['latency_ms'] >= 0
    assert captured['url'] == 'https://vl.example.com/v1/chat/completions'
    assert captured['timeout'] == 5
    assert captured['auth'] == 'Bearer key-x'


def test_test_vl_connection_http_error(monkeypatch):
    _fake_safe_fetch(monkeypatch, status=401, body=b'bad key')

    result = paddle_service.test_vl_connection('https://vl.example.com', 'model-x', 'bad-key', '')
    assert result['ok'] is False
    assert 'HTTP 401' in result['detail']
    # The remote body must NOT be echoed back: this endpoint would otherwise
    # be a convenient way to fingerprint internal services from the outside.
    assert 'bad key' not in result['detail']
    assert isinstance(result['latency_ms'], int)


def test_test_vl_connection_url_error(monkeypatch):
    secret_host = 'https://unreachable.example.corp:9443'
    _fake_safe_fetch(
        monkeypatch,
        raises=paddle_service.safe_fetch_module.SafeFetchError(f'blocked private address for {secret_host!r}'),
    )

    result = paddle_service.test_vl_connection(secret_host, 'model-x', 'key', '')
    assert result['ok'] is False
    assert result['detail'] == 'Endpoint unreachable or not permitted'
    assert secret_host not in result['detail']
    assert isinstance(result['latency_ms'], int)


def test_test_vl_connection_uses_safe_fetch_with_private_allowlist(monkeypatch):
    """The outbound probe must run through safe_fetch and hand it the
    configured private-host allowlist -- that is what keeps DNS-rebinding
    protection and the cloud-metadata block in force while still allowing a
    self-hosted vLLM/Ollama endpoint on the internal network."""
    captured = {}
    monkeypatch.setattr(paddle_service.settings, 'vl_private_host_allowlist', ['vl.internal:8000'])
    _fake_safe_fetch(monkeypatch, captured=captured)

    paddle_service.test_vl_connection('http://vl.internal:8000', 'model-x', 'key-x', '', timeout_seconds=7)

    assert captured['url'] == 'http://vl.internal:8000/v1/chat/completions'
    assert captured['method'] == 'POST'
    assert captured['timeout'] == 7
    assert captured['allowed_private_hosts'] == frozenset({'vl.internal:8000'})


# --- FEATURE: .eml (RFC-822 email) upload support ----------------------------

def test_eml_plain_text_body_no_attachments(tmp_path, monkeypatch):
    """Test .eml conversion with plain text body and no attachments."""
    from email.mime.text import MIMEText

    msg = MIMEText('This is the email body text.', 'plain')
    msg['Subject'] = 'Test Email'
    msg['From'] = 'sender@example.com'
    msg['To'] = 'recipient@example.com'

    eml_file = tmp_path / 'test.eml'
    eml_file.write_bytes(msg.as_bytes())

    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny',
        'timeout_seconds': 30,
    })

    markdown, details = paddle_service.convert_to_markdown_with_details(str(eml_file), profile_id='ppocrv6_tiny')

    # Check frontmatter
    assert markdown.startswith('---\n')
    assert 'engine: mail-eml' in markdown
    assert 'source: test.eml' in markdown
    assert 'profile_id: ppocrv6_tiny' in markdown

    # Check body is present
    assert 'This is the email body text.' in markdown
    assert details['engine'] == 'mail-eml'
    assert details['used_fallback'] is False
    assert details['page_count'] >= 1
    assert details['quality_gate']['grade'] in {'A', 'B', 'C'}


def test_eml_conversion_preserves_envelope_fields(tmp_path, monkeypatch):
    """Regression: the parsed envelope (From/To/Subject/Date) was extracted
    but never written into the markdown, silently dropping it for a
    directly-uploaded .eml (unlike the mail-ingestion inbox path)."""
    from email.mime.text import MIMEText

    msg = MIMEText('Body text.', 'plain')
    msg['Subject'] = 'Quarterly Report'
    msg['From'] = 'sender@example.com'
    msg['To'] = 'recipient@example.com'
    msg['Date'] = 'Mon, 1 Sep 2026 10:00:00 +0000'

    eml_file = tmp_path / 'envelope.eml'
    eml_file.write_bytes(msg.as_bytes())

    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny', 'timeout_seconds': 30,
    })

    markdown, _ = paddle_service.convert_to_markdown_with_details(str(eml_file), profile_id='ppocrv6_tiny')

    assert 'sender@example.com' in markdown
    assert 'recipient@example.com' in markdown
    assert 'Quarterly Report' in markdown
    assert '2026-09-01' in markdown


def test_eml_html_body(tmp_path, monkeypatch):
    """Test .eml conversion with HTML body."""
    from email.mime.text import MIMEText

    html_content = '<html><body><h1>Hello</h1><p>This is HTML email.</p></body></html>'
    msg = MIMEText(html_content, 'html')
    msg['Subject'] = 'HTML Email'
    msg['From'] = 'sender@example.com'

    eml_file = tmp_path / 'html_test.eml'
    eml_file.write_bytes(msg.as_bytes())

    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny',
        'timeout_seconds': 30,
    })

    markdown, details = paddle_service.convert_to_markdown_with_details(str(eml_file), profile_id='ppocrv6_tiny')

    # HTML should be converted to markdown
    assert 'Hello' in markdown
    assert 'This is HTML email.' in markdown
    assert details['engine'] == 'mail-eml'


def test_eml_with_supported_attachment(tmp_path, monkeypatch):
    """Test .eml with a supported attachment (PNG image).

    This test verifies that:
    1. Email body is preserved
    2. Supported attachments are recognized and processed
    3. Page count reflects attachment pages
    """
    from email.mime.text import MIMEText
    from email.mime.image import MIMEImage
    from email.mime.multipart import MIMEMultipart

    msg = MIMEMultipart()
    msg['Subject'] = 'Email with Attachment'
    msg['From'] = 'sender@example.com'
    msg['To'] = 'recipient@example.com'

    # Add text body
    text_part = MIMEText('Email with an image attachment.', 'plain')
    msg.attach(text_part)

    # Add a fake PNG image (minimal PNG header)
    fake_png = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde'
    img_part = MIMEImage(fake_png, _subtype='png')
    img_part.add_header('Content-Disposition', 'attachment', filename='test.png')
    msg.attach(img_part)

    eml_file = tmp_path / 'with_attachment.eml'
    eml_file.write_bytes(msg.as_bytes())

    # Mock the attachment conversion so we can verify the flow without needing actual OCR
    # We need to be careful: we only mock the internal call to convert_to_markdown_with_details
    # that _eml_to_markdown makes for attachments, not the top-level call itself
    original_convert = paddle_service.convert_to_markdown_with_details

    def selective_mock_convert(input_path, profile_id=None, metadata=None, vl_override=None):
        # If this is being called on a .png file (the attachment), mock it
        if str(input_path).endswith('.png'):
            return '# Converted PNG\n\nSome text extracted from image.', {
                'engine': 'paddleocr',
                'used_fallback': False,
                'page_count': 1,
                'quality_gate': {'grade': 'A', 'recommendation': 'allow'},
                'profile_id': profile_id or 'ppocrv6_tiny',
            }
        # Otherwise use the real function (for the .eml file itself)
        return original_convert(input_path, profile_id, metadata, vl_override)

    monkeypatch.setattr(paddle_service, 'convert_to_markdown_with_details', selective_mock_convert)
    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny',
        'timeout_seconds': 30,
    })

    markdown, details = paddle_service.convert_to_markdown_with_details(str(eml_file), profile_id='ppocrv6_tiny')

    # Check email body and attachment section are present
    assert 'Email with an image attachment.' in markdown
    assert '## Attachment: test.png' in markdown
    assert 'Converted PNG' in markdown
    assert details['engine'] == 'mail-eml'
    assert details['page_count'] >= 1


def test_eml_with_unsupported_attachment(tmp_path, monkeypatch):
    """Test .eml with unsupported attachment (.xyz) marked as skipped."""
    from email.mime.text import MIMEText
    from email.mime.base import MIMEBase
    from email.mime.multipart import MIMEMultipart
    from email import encoders

    msg = MIMEMultipart()
    msg['Subject'] = 'Email with Unsupported Attachment'
    msg['From'] = 'sender@example.com'

    # Add text body
    text_part = MIMEText('Email body with unsupported file.', 'plain')
    msg.attach(text_part)

    # Add an unsupported file type
    unsupported_part = MIMEBase('application', 'x-xyz')
    unsupported_part.set_payload(b'unsupported binary data')
    encoders.encode_base64(unsupported_part)
    unsupported_part.add_header('Content-Disposition', 'attachment', filename='document.xyz')
    msg.attach(unsupported_part)

    eml_file = tmp_path / 'with_unsupported.eml'
    eml_file.write_bytes(msg.as_bytes())

    # No need to mock if we're not calling convert_to_markdown_with_details recursively
    # but for consistency, we can keep the monkeypatch calls
    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny',
        'timeout_seconds': 30,
    })

    markdown, details = paddle_service.convert_to_markdown_with_details(str(eml_file), profile_id='ppocrv6_tiny')

    # Check email body is present
    assert 'Email body with unsupported file.' in markdown
    # Check unsupported attachment is noted as skipped
    assert 'skipped:' in markdown.lower()
    assert 'document.xyz' in markdown
    assert 'unsupported_type' in markdown
    assert details['engine'] == 'mail-eml'


def test_eml_conversion_includes_standard_frontmatter(tmp_path, monkeypatch):
    """Test that .eml produces markdown with all standard frontmatter keys."""
    from email.mime.text import MIMEText

    msg = MIMEText('Test body', 'plain')
    msg['Subject'] = 'Frontmatter Test'
    msg['From'] = 'test@example.com'

    eml_file = tmp_path / 'frontmatter_test.eml'
    eml_file.write_bytes(msg.as_bytes())

    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny',
        'timeout_seconds': 30,
    })

    metadata = {
        'job_id': 'test-job-123',
        'document_version': 1,
        'content_sha256': 'abc123def456',
        'profile_id': 'ppocrv6_tiny',
        'engine': 'mail-eml',
    }

    markdown, _ = paddle_service.convert_to_markdown_with_details(
        str(eml_file), profile_id='ppocrv6_tiny', metadata=metadata
    )

    # Parse frontmatter
    assert markdown.startswith('---\n')
    parts = markdown.split('---\n', 2)
    assert len(parts) >= 3
    frontmatter = parts[1]

    # Check standard keys
    assert 'source: frontmatter_test.eml' in frontmatter
    assert 'engine: mail-eml' in frontmatter
    assert 'pages:' in frontmatter
    assert 'profile_id: ppocrv6_tiny' in frontmatter
    assert 'job_id: test-job-123' in frontmatter
    assert 'document_version: 1' in frontmatter
    assert 'content_sha256: abc123def456' in frontmatter
    assert 'processed_at:' in frontmatter


# --- Stray CJK characters from the multilingual PP-OCRv6 / VL models ---------

def test_strip_stray_cjk_removes_ideographs_from_latin_text():
    markdown = (
        '---\ntitle: 报告.pdf\n---\n'
        '# Rechnung 丁\n\nDer Betrag：  120 EUR 的 wird fällig。\n  - Punkt eins\n'
    )
    cleaned, removed = paddle_service._strip_stray_cjk(markdown)
    assert removed == 2
    assert cleaned == (
        '---\ntitle: 报告.pdf\n---\n'  # frontmatter untouched
        '# Rechnung\n\nDer Betrag: 120 EUR wird fällig.\n  - Punkt eins\n'
    )


def test_strip_stray_cjk_keeps_documents_that_are_really_chinese():
    markdown = '# 年度报告\n\n本公司二零二五年的收入增长了百分之十。Revenue grew 10%.\n'
    cleaned, removed = paddle_service._strip_stray_cjk(markdown)
    assert (cleaned, removed) == (markdown, 0)


def test_strip_stray_cjk_is_a_noop_for_clean_text():
    markdown = '---\ntitle: a\n---\n# Überschrift\n\nNormaler Text mit Umlauten: äöüß.\n'
    assert paddle_service._strip_stray_cjk(markdown) == (markdown, 0)


# --- Parser/container budgets ------------------------------------------

def _paddle_settings(monkeypatch):
    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {
        'default_profile': 'ppocrv6_tiny', 'timeout_seconds': 30,
    })


def _mail_with_attachments(body: str, attachments: list[tuple[str, bytes]]) -> bytes:
    from email.mime.application import MIMEApplication
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    msg = MIMEMultipart()
    msg['Subject'] = body
    msg['From'] = 'sender@example.com'
    msg.attach(MIMEText(body, 'plain'))
    for filename, content in attachments:
        part = MIMEApplication(content, 'octet-stream')
        part.add_header('Content-Disposition', 'attachment', filename=filename)
        msg.attach(part)
    return msg.as_bytes()


def test_eml_nested_mail_attachments_stop_at_the_nesting_limit(tmp_path, monkeypatch):
    """An .eml attached to an .eml is converted recursively; 30
    levels (the evidence used 200 from a 1 MiB file) must stop after the
    uploaded mail plus _EML_MAX_NESTED_MAILS nested ones."""
    _paddle_settings(monkeypatch)
    raw = _mail_with_attachments('Body of mail 30', [])
    for level in range(29, -1, -1):
        raw = _mail_with_attachments(f'Body of mail {level}', [(f'level{level + 1}.eml', raw)])
    source = tmp_path / 'nested.eml'
    source.write_bytes(raw)

    markdown, _ = paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')

    assert paddle_service._EML_MAX_NESTED_MAILS == 2
    for level in range(3):
        assert f'Body of mail {level}' in markdown
    assert 'Body of mail 3' not in markdown
    assert '(skipped: level3.eml — nested_too_deep)' in markdown
    # The budget belongs to one outermost conversion only.
    assert paddle_service._eml_budget.get() is None


def test_eml_attachment_count_and_total_bytes_are_budgeted(tmp_path, monkeypatch):
    _paddle_settings(monkeypatch)
    many = [(f'note-{index}.md', f'Note number {index}'.encode()) for index in range(paddle_service._EML_MAX_ATTACHMENTS + 3)]
    source = tmp_path / 'many.eml'
    source.write_bytes(_mail_with_attachments('Many notes', many))
    markdown, _ = paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')
    assert markdown.count('## Attachment: note-') == paddle_service._EML_MAX_ATTACHMENTS
    assert markdown.count('too_many_attachments') == 3

    # Total decoded attachment bytes across the whole mail: one upload's limit.
    monkeypatch.setattr(paddle_service.settings, 'max_upload_bytes', 1000)
    source = tmp_path / 'big.eml'
    source.write_bytes(_mail_with_attachments('Two notes', [('a.md', b'a' * 600), ('b.md', b'b' * 600)]))
    markdown, _ = paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')
    assert '## Attachment: a.md' in markdown
    assert '(skipped: b.md — attachment_budget_exceeded)' in markdown


def _write_xlsx(path: Path, sheet_xml: bytes, *, compression=None) -> None:
    import zipfile

    with zipfile.ZipFile(path, 'w', compression=compression or zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        archive.writestr('xl/worksheets/sheet1.xml', sheet_xml)


_SHEET_NS = b'http://schemas.openxmlformats.org/spreadsheetml/2006/main'


def test_xlsx_budget_passes_a_normal_sheet(tmp_path):
    rows = b''.join(
        b'<row r="%d"><c r="A%d" t="s"><v>0</v></c><c r="B%d"><v>%d</v></c></row>' % (i, i, i, i) for i in range(1, 2001)
    )
    path = tmp_path / 'ok.xlsx'
    _write_xlsx(path, b'<worksheet xmlns="' + _SHEET_NS + b'"><sheetData>' + rows + b'</sheetData></worksheet>')
    paddle_service._check_spreadsheet_budget(path)  # 2000 x 2 cells: no error


def test_xlsx_decompression_bomb_is_rejected_before_pandas(tmp_path):
    """20 MiB of sheet XML deflates to a few KiB (ratio ~1000);
    rejected from the zip directory alone -- pandas (absent in this venv,
    so reaching it would raise ModuleNotFoundError) is never imported."""
    padding = b' ' * (20 * 1024 * 1024)
    path = tmp_path / 'bomb.xlsx'
    _write_xlsx(path, b'<worksheet xmlns="' + _SHEET_NS + b'"><sheetData>' + padding + b'</sheetData></worksheet>')
    assert path.stat().st_size < 200 * 1024
    with pytest.raises(RuntimeError, match='too large'):
        paddle_service._fallback_spreadsheet_to_markdown(path)


def test_xlsx_sparse_grid_bomb_is_rejected(tmp_path):
    """A few hundred bytes: one cell in the last column and one in the last
    row make pandas build 1048576 x 16384 padded cells."""
    sheet = (
        b'<worksheet xmlns="' + _SHEET_NS + b'"><sheetData>'
        b'<row r="1"><c r="XFD1"><v>1</v></c></row>'
        b'<row r="1048576"><c r="A1048576"><v>1</v></c></row>'
        b'</sheetData></worksheet>'
    )
    path = tmp_path / 'sparse.xlsx'
    _write_xlsx(path, sheet)
    with pytest.raises(RuntimeError, match='too large'):
        paddle_service._fallback_spreadsheet_to_markdown(path)


def test_xls_grid_is_budgeted(tmp_path, monkeypatch):
    import xlrd

    class FakeSheet:
        nrows, ncols = 65536, 256

    class FakeBook:
        nsheets = 3
        released = False

        def sheet_by_index(self, index):
            return FakeSheet()

        def unload_sheet(self, index):
            pass

        def release_resources(self):
            FakeBook.released = True

    opened = {}

    def fake_open_workbook(path, **kwargs):
        opened.update(kwargs)
        return FakeBook()

    monkeypatch.setattr(xlrd, 'open_workbook', fake_open_workbook)
    path = tmp_path / 'wide.xls'
    path.write_bytes(b'not used')
    with pytest.raises(RuntimeError, match='too large'):
        paddle_service._fallback_spreadsheet_to_markdown(path)
    # Real cells only while checking; the book is always released.
    assert opened == {'on_demand': True, 'ragged_rows': True} and FakeBook.released is True


def _blank_pdf(path: Path, pages: int) -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=72, height=72)
    with path.open('wb') as handle:
        writer.write(handle)


def test_openai_vision_refuses_pdfs_over_the_page_limit_before_any_call(monkeypatch, tmp_path):
    """Every page is a paid vision call; 1001 tiny pages stop
    before the first render (convert_to_markdown_with_details then falls
    back to plain text extraction for the PDF)."""
    _install_fake_pypdfium2(monkeypatch)
    source = tmp_path / 'many.pdf'
    _blank_pdf(source, paddle_service._MAX_PDF_PAGES + 1)
    calls = []
    monkeypatch.setattr(paddle_service, '_call_vision_chat_api', lambda **kwargs: calls.append(kwargs) or 'x')
    monkeypatch.setattr(paddle_service, '_page_to_base64_png', lambda *args: calls.append(args) or 'x')
    monkeypatch.setattr(paddle_service.settings, 'openai_api_base_url', 'https://api.example.com')
    monkeypatch.setattr(paddle_service.settings, 'openai_api_bearer_token', 'env-token')
    with pytest.raises(RuntimeError, match='limited to 1000 pages'):
        paddle_service._openai_vision_to_structure(source, {}, vl_override=None)
    assert calls == []


def test_paddlevl_refuses_pdfs_over_the_page_limit_before_loading_the_model(monkeypatch, tmp_path):
    fake = types.ModuleType('paddleocr')

    class PaddleOCRVL:
        def __init__(self, **kwargs):
            raise AssertionError('model must not load for an over-limit PDF')

    fake.PaddleOCRVL = PaddleOCRVL
    monkeypatch.setitem(sys.modules, 'paddleocr', fake)
    source = tmp_path / 'many.pdf'
    _blank_pdf(source, paddle_service._MAX_PDF_PAGES + 1)
    with pytest.raises(RuntimeError, match='limited to 1000 pages'):
        paddle_service._paddlevl_to_structure(source, {'selected_device': 'cpu'})


def test_openai_vision_opens_the_pdf_once_and_caps_render_pixels(monkeypatch, tmp_path):
    events = []

    class FakeBitmap:
        def to_pil(self):
            image = types.SimpleNamespace()
            image.save = lambda buf, format: buf.write(b'png')
            return image

        def close(self):
            events.append('bitmap.close')

    class FakePage:
        def __init__(self, size):
            self.size = size

        def get_size(self):
            return self.size

        def render(self, scale):
            events.append(('render', scale))
            return FakeBitmap()

        def close(self):
            events.append('page.close')

    class FakeDocument:
        def __init__(self, path):
            events.append('open')
            # A normal A4 page and a 14400pt page (28800^2 px at scale 2).
            self.pages = [FakePage((595.0, 842.0)), FakePage((14400.0, 14400.0))]

        def __getitem__(self, index):
            return self.pages[index]

        def close(self):
            events.append('doc.close')

    fake = types.ModuleType('pypdfium2')
    fake.PdfDocument = FakeDocument
    monkeypatch.setitem(sys.modules, 'pypdfium2', fake)
    monkeypatch.setattr(paddle_service, '_call_vision_chat_api', lambda **kwargs: 'page text')
    monkeypatch.setattr(paddle_service.settings, 'openai_api_base_url', 'https://api.example.com')
    monkeypatch.setattr(paddle_service.settings, 'openai_api_bearer_token', 'env-token')
    source = tmp_path / 'two.pdf'
    _blank_pdf(source, 2)

    page_structures, _ = paddle_service._openai_vision_to_structure(source, {}, vl_override=None)

    assert len(page_structures) == 2
    assert events.count('open') == 1 and events[-1] == 'doc.close'
    assert events.count('page.close') == 2 and events.count('bitmap.close') == 2
    scales = [event[1] for event in events if isinstance(event, tuple)]
    assert scales[0] == 2.0
    assert 14400.0 * 14400.0 * scales[1] ** 2 <= paddle_service._MAX_RENDER_PIXELS * 1.0001


def test_image_over_the_pixel_limit_fails_before_ocr(monkeypatch, tmp_path):
    """Pillow's decompression-bomb bound (MAX_IMAGE_PIXELS) is enforced on
    the header before any pipeline decodes the image. Pillow is a worker
    dependency only, so a stand-in module provides the header size here."""
    pil = types.ModuleType('PIL')
    image_module = types.ModuleType('PIL.Image')

    class DecompressionBombError(Exception):
        pass

    class FakeImage:
        width, height = 20_000, 20_000

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    image_module.DecompressionBombError = DecompressionBombError
    image_module.MAX_IMAGE_PIXELS = 89_478_485
    image_module.open = lambda path: FakeImage()
    pil.Image = image_module
    monkeypatch.setitem(sys.modules, 'PIL', pil)
    monkeypatch.setitem(sys.modules, 'PIL.Image', image_module)
    _paddle_settings(monkeypatch)
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)

    def no_ocr(*args, **kwargs):
        raise AssertionError('OCR must not run on an oversized image')

    monkeypatch.setattr(paddle_service, '_paddleocr_to_structure', no_ocr)
    source = tmp_path / 'huge.png'
    source.write_bytes(b'\x89PNG\r\n\x1a\nfake')
    with pytest.raises(RuntimeError, match='too large to process'):
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')

    FakeImage.width, FakeImage.height = 2_000, 3_000  # a normal scan passes
    monkeypatch.setattr(paddle_service, '_paddleocr_to_structure', lambda *args: (
        [{'parsing_res_list': [{'block_label': 'text', 'block_content': 'scan text', 'block_order': 0, 'block_id': 0}]}],
        {'raw_outputs': [], 'pdf_chunking': None},
    ))
    markdown, _ = paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')
    assert 'scan text' in markdown


# --- Soft time limit never ends in the pypdf/spreadsheet fallback ------------
#
# Celery raises SoftTimeLimitExceeded (an Exception subclass) inside the
# conversion. The broad except blocks around the conversion used to turn it
# into pypdf text (FINISHED with degraded output), a skipped attachment or a
# RuntimeError; it must reach process_job unchanged instead.


def _ocr_raises(monkeypatch, exc: Exception) -> list:
    _paddle_settings(monkeypatch)
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)

    def boom(*args, **kwargs):
        raise exc

    monkeypatch.setattr(paddle_service, '_paddleocr_to_structure', boom)
    monkeypatch.setattr(paddle_service, '_check_spreadsheet_budget', lambda _source: None)
    fallbacks: list = []
    monkeypatch.setattr(
        paddle_service, '_fallback_convert_with_frontmatter',
        lambda *args, **kwargs: fallbacks.append(args) or ('# fallback', {'used_fallback': True}),
    )
    return fallbacks


@pytest.mark.parametrize('suffix', ['.pdf', '.xlsx'])
def test_soft_time_limit_on_pdf_is_not_turned_into_pypdf_fallback(monkeypatch, tmp_path, suffix):
    from celery.exceptions import SoftTimeLimitExceeded

    source = tmp_path / f'long{suffix}'
    source.write_bytes(b'%PDF-1.4 placeholder')
    fallbacks = _ocr_raises(monkeypatch, SoftTimeLimitExceeded())

    with pytest.raises(SoftTimeLimitExceeded):
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')

    assert fallbacks == []


def _soft_limit_for_pdf_attachments(monkeypatch):
    """Attachment PDFs hit the soft limit; .eml files convert for real."""
    from celery.exceptions import SoftTimeLimitExceeded

    original_convert = paddle_service.convert_to_markdown_with_details

    def convert(input_path, profile_id=None, metadata=None, vl_override=None, **kwargs):
        if str(input_path).endswith('.pdf'):
            raise SoftTimeLimitExceeded()
        return original_convert(input_path, profile_id, metadata, vl_override, **kwargs)

    monkeypatch.setattr(paddle_service, 'convert_to_markdown_with_details', convert)
    _paddle_settings(monkeypatch)


def test_eml_attachment_conversion_does_not_swallow_soft_time_limit(monkeypatch, tmp_path):
    from celery.exceptions import SoftTimeLimitExceeded

    source = tmp_path / 'mail.eml'
    source.write_bytes(_mail_with_attachments('Mail with a long PDF', [('scan.pdf', b'%PDF-1.4 x')]))
    _soft_limit_for_pdf_attachments(monkeypatch)

    with pytest.raises(SoftTimeLimitExceeded):
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')
    assert paddle_service._eml_budget.get() is None


def test_nested_eml_does_not_swallow_soft_time_limit(monkeypatch, tmp_path):
    from celery.exceptions import SoftTimeLimitExceeded

    inner = _mail_with_attachments('Inner mail', [('scan.pdf', b'%PDF-1.4 x')])
    source = tmp_path / 'outer.eml'
    source.write_bytes(_mail_with_attachments('Outer mail', [('inner.eml', inner)]))
    _soft_limit_for_pdf_attachments(monkeypatch)

    # Not wrapped into 'Failed to convert .eml file' by the inner mail's
    # conversion and then skipped by the outer one.
    with pytest.raises(SoftTimeLimitExceeded):
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')
    assert paddle_service._eml_budget.get() is None


def test_text_document_conversion_does_not_wrap_soft_time_limit(monkeypatch, tmp_path):
    from celery.exceptions import SoftTimeLimitExceeded

    source = tmp_path / 'notes.md'
    source.write_text('# Notes\n', encoding='utf-8')
    _paddle_settings(monkeypatch)

    def slow(*args, **kwargs):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(paddle_service, '_text_document_to_markdown', slow)

    with pytest.raises(SoftTimeLimitExceeded):
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')


def test_page_budget_overflow_still_falls_back_to_pypdf(monkeypatch, tmp_path):
    """The deliberate fallback for documents over the OCR page budget stays."""
    source = tmp_path / 'huge.pdf'
    source.write_bytes(b'%PDF-1.4 placeholder')
    _paddle_settings(monkeypatch)
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)

    def over_budget(*args, **kwargs):
        paddle_service._check_page_budget(paddle_service._MAX_PDF_PAGES + 1)

    monkeypatch.setattr(paddle_service, '_paddleocr_to_structure', over_budget)
    monkeypatch.setattr(paddle_service, '_fallback_pdf_to_markdown', lambda _source: 'pypdf text')
    monkeypatch.setattr(paddle_service, '_pdf_page_count', lambda _source: 1001)

    markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')

    assert 'pypdf text' in markdown
    assert details['engine'] == 'pypdf-fallback'
    assert details['used_fallback'] is True
    assert 'OCR is limited to' in details['fallback_reason']


def test_paddle_failure_fallback_logs_warning(monkeypatch, tmp_path, caplog):
    """Every remaining fallback leaves a WARNING naming profile and reason in
    the worker log (and so in the admin Logs tab)."""
    import logging

    source = tmp_path / 'broken.pdf'
    source.write_bytes(b'%PDF-1.4 placeholder')
    _paddle_settings(monkeypatch)
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)

    def broken(*args, **kwargs):
        raise RuntimeError('PP-StructureV3 produced no results')

    monkeypatch.setattr(paddle_service, '_paddleocr_to_structure', broken)
    monkeypatch.setattr(paddle_service, '_fallback_pdf_to_markdown', lambda _source: 'pypdf text')
    monkeypatch.setattr(paddle_service, '_pdf_page_count', lambda _source: 1)

    with caplog.at_level(logging.WARNING, logger=paddle_service.logger.name):
        _markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')

    assert details['fallback_reason'] == 'PP-StructureV3 produced no results'
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and r.name == paddle_service.logger.name]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert 'pypdf-fallback' in message
    assert 'ppocrv6_tiny' in message
    assert 'PP-StructureV3 produced no results' in message


@pytest.mark.parametrize('failing_parse', [1, 2], ids=['outer-mail', 'nested-mail'])
def test_soft_time_limit_while_parsing_a_mail_is_not_wrapped_or_skipped(monkeypatch, tmp_path, failing_parse):
    """mail_ingest (Celery-free) wraps any parser error in MailParseError; a
    soft limit that fires mid-parse must still leave the conversion as
    SoftTimeLimitExceeded, not 'Failed to convert .eml file' or a skipped
    nested mail."""
    from celery.exceptions import SoftTimeLimitExceeded
    from app.services import mail_ingest

    inner = _mail_with_attachments('Inner mail', [])
    source = tmp_path / 'outer.eml'
    source.write_bytes(_mail_with_attachments('Outer mail', [('inner.eml', inner)]))
    _paddle_settings(monkeypatch)

    real_parser = mail_ingest.BytesParser
    calls = {'n': 0}

    class SlowParser:
        def __init__(self, *args, **kwargs):
            self._parser = real_parser(*args, **kwargs)

        def parsebytes(self, raw):
            calls['n'] += 1
            if calls['n'] == failing_parse:
                raise SoftTimeLimitExceeded()
            return self._parser.parsebytes(raw)

    monkeypatch.setattr(mail_ingest, 'BytesParser', SlowParser)

    with pytest.raises(SoftTimeLimitExceeded):
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')
    assert paddle_service._eml_budget.get() is None


# --- VL page errors: bounded retries, then FAILED (PDF) with progress -------


def _vl_responses(monkeypatch, responses, *, captured=None):
    """safe_fetch stub serving `responses` in order (the last one repeats).
    An entry is (status, headers) or an exception instance to raise."""
    served = {'n': 0}

    def fake(url, **kwargs):
        if captured is not None:
            captured.append(kwargs)
        entry = responses[min(served['n'], len(responses) - 1)]
        served['n'] += 1
        if isinstance(entry, BaseException):
            raise entry
        status, headers = entry
        body = b'{"choices": [{"message": {"content": "page text"}}]}' if status < 400 else b'busy'
        return paddle_service.safe_fetch_module.SafeFetchResponse(
            status_code=status, headers=headers, body=body, final_url=url,
        )

    monkeypatch.setattr(paddle_service.safe_fetch_module, 'safe_fetch', fake)
    return served


def _record_sleeps(monkeypatch) -> list:
    sleeps: list = []
    monkeypatch.setattr(paddle_service, '_sleep', sleeps.append)
    return sleeps


def _call_page(page_num: int = 2) -> str:
    return paddle_service._call_vision_chat_api(
        api_base='https://vl.example.com', bearer_token='t', model_name='m', system_prompt='p',
        image_b64='aGk=', page_num=page_num, connection_label='Prod VL',
    )


def test_call_vision_chat_api_retries_429_honouring_retry_after(monkeypatch):
    captured: list = []
    served = _vl_responses(monkeypatch, [(429, {'retry-after': '7'}), (200, {})], captured=captured)
    sleeps = _record_sleeps(monkeypatch)

    assert _call_page() == 'page text'

    assert served['n'] == 2
    assert sleeps == [7.0]
    # The whole call is bounded, not only each socket operation.
    assert all(kwargs.get('total_timeout') == 120 for kwargs in captured)


def test_call_vision_chat_api_gives_up_after_two_retries_on_503(monkeypatch):
    served = _vl_responses(monkeypatch, [(503, {})])
    sleeps = _record_sleeps(monkeypatch)

    with pytest.raises(paddle_service.VlExtractionError) as exc_info:
        _call_page(page_num=2)

    assert isinstance(exc_info.value, RuntimeError)
    assert str(exc_info.value) == 'VL endpoint "Prod VL" returned HTTP 503 for page 2'
    assert served['n'] == 3
    assert sleeps == [5.0, 10.0]


def test_call_vision_chat_api_does_not_retry_401_and_caps_retry_after(monkeypatch):
    served = _vl_responses(monkeypatch, [(401, {})])
    sleeps = _record_sleeps(monkeypatch)
    with pytest.raises(paddle_service.VlExtractionError, match='returned HTTP 401 for page 2'):
        _call_page()
    assert served['n'] == 1
    assert sleeps == []

    # 500 is a server bug, not a busy endpoint: no retry either.
    served = _vl_responses(monkeypatch, [(500, {})])
    with pytest.raises(paddle_service.VlExtractionError, match='returned HTTP 500 for page 2'):
        _call_page()
    assert served['n'] == 1
    assert sleeps == []

    _vl_responses(monkeypatch, [(429, {'Retry-After': '3600'}), (200, {})])
    sleeps = _record_sleeps(monkeypatch)
    assert _call_page() == 'page text'
    assert sleeps == [paddle_service._VL_RETRY_MAX_DELAY_SECONDS]


def test_call_vision_chat_api_retries_network_errors_twice_and_timeouts_once(monkeypatch):
    SafeFetchError = paddle_service.safe_fetch_module.SafeFetchError

    served = _vl_responses(monkeypatch, [SafeFetchError('request failed', transient=True)])
    sleeps = _record_sleeps(monkeypatch)
    with pytest.raises(paddle_service.VlExtractionError, match='unreachable for page 2'):
        _call_page()
    assert served['n'] == 3
    assert sleeps == [5.0, 10.0]

    # A page that timed out may already be billed: one more try only.
    served = _vl_responses(monkeypatch, [SafeFetchError('request timed out', transient=True, timed_out=True)])
    with pytest.raises(paddle_service.VlExtractionError, match='timed out for page 2'):
        _call_page()
    assert served['n'] == 2

    # Policy rejections (blocked target, size cap) never succeed on retry.
    served = _vl_responses(monkeypatch, [SafeFetchError('blocked private address')])
    with pytest.raises(paddle_service.VlExtractionError, match='unreachable for page 2'):
        _call_page()
    assert served['n'] == 1


def test_retry_after_parses_seconds_and_http_dates_and_falls_back_to_default():
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    retry_after = paddle_service._retry_after_seconds
    assert retry_after({'Retry-After': '12'}, default=5.0) == 12.0
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=20), usegmt=True)
    assert 15.0 <= retry_after({'retry-after': future}, default=5.0) <= 20.0
    past = format_datetime(datetime.now(timezone.utc) - timedelta(seconds=20), usegmt=True)
    assert retry_after({'Retry-After': past}, default=5.0) == 0.0
    assert retry_after({'Retry-After': 'soon'}, default=5.0) == 5.0
    assert retry_after({'Retry-After': '-3'}, default=5.0) == 5.0
    # http.client decodes headers as Latin-1; '\xb2'.isdigit() is True.
    assert retry_after({'Retry-After': '\xb2'}, default=5.0) == 5.0
    assert retry_after({}, default=5.0) == 5.0


def _vl_pdf_conversion(monkeypatch, tmp_path, pages: int) -> tuple[Path, list]:
    """A real `pages`-page PDF through the openai_vision profile, with page
    rendering stubbed and the pypdf/spreadsheet fallback recorded."""
    _install_fake_pypdfium2(monkeypatch)

    class FakeDocument:
        def __init__(self, path):
            pass

        def close(self):
            pass

    sys.modules['pypdfium2'].PdfDocument = FakeDocument
    monkeypatch.setattr(paddle_service, '_page_to_base64_png', lambda *args: 'aGk=')
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)
    monkeypatch.setattr(paddle_service.settings, 'openai_api_base_url', 'https://api.example.com')
    monkeypatch.setattr(paddle_service.settings, 'openai_api_bearer_token', 'env-token')
    _paddle_settings(monkeypatch)
    fallbacks: list = []
    monkeypatch.setattr(
        paddle_service, '_fallback_convert_with_frontmatter',
        lambda *args, **kwargs: fallbacks.append(args) or ('# fallback', {'used_fallback': True}),
    )
    source = tmp_path / 'scan.pdf'
    _blank_pdf(source, pages)
    return source, fallbacks


def test_vl_page_error_on_pdf_fails_instead_of_pypdf_fallback(monkeypatch, tmp_path):
    source, fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=3)
    # Page 1 succeeds, page 2 answers 503 on every try.
    _vl_responses(monkeypatch, [(200, {}), (503, {})])
    sleeps = _record_sleeps(monkeypatch)

    with pytest.raises(paddle_service.VlExtractionError) as exc_info:
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision')

    assert fallbacks == []
    assert len(sleeps) == 2
    progress = exc_info.value.progress
    assert {k: progress[k] for k in ('vl_pages_done', 'vl_pages_total', 'vl_failed_page')} == {
        'vl_pages_done': 1, 'vl_pages_total': 3, 'vl_failed_page': 2,
    }
    assert progress['vl_timing']['pages'] == 1
    assert 'for page 2' in str(exc_info.value)


def test_soft_time_limit_in_a_vl_page_records_how_far_the_pdf_got(monkeypatch, tmp_path):
    from celery.exceptions import SoftTimeLimitExceeded

    source, fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=3)
    _vl_responses(monkeypatch, [(200, {}), (200, {}), SoftTimeLimitExceeded()])
    _record_sleeps(monkeypatch)

    with pytest.raises(SoftTimeLimitExceeded) as exc_info:
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision')

    assert fallbacks == []
    progress = exc_info.value.progress
    assert {k: progress[k] for k in ('vl_pages_done', 'vl_pages_total', 'vl_failed_page')} == {
        'vl_pages_done': 2, 'vl_pages_total': 3, 'vl_failed_page': 3,
    }
    assert progress['vl_timing']['pages'] == 2


def test_vl_single_429_on_a_pdf_is_bridged_without_fallback(monkeypatch, tmp_path):
    source, fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=2)
    _vl_responses(monkeypatch, [(200, {}), (429, {'Retry-After': '2'}), (200, {})])
    sleeps = _record_sleeps(monkeypatch)

    markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision')

    assert fallbacks == []
    assert sleeps == [2.0]
    assert details['used_fallback'] is False
    assert markdown.count('page text') == 2


def test_vl_missing_env_configuration_fails_a_pdf_instead_of_fallback(monkeypatch, tmp_path):
    source, fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=1)
    monkeypatch.setattr(paddle_service.settings, 'openai_api_base_url', '')

    with pytest.raises(paddle_service.VlExtractionError, match='OPENAI_API_BASE_URL is not configured'):
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision')
    assert fallbacks == []


def test_vl_profile_xlsx_still_uses_spreadsheet_fallback(monkeypatch, tmp_path):
    """The VL pipeline sends non-PDF files as one image; a spreadsheet then
    fails at the endpoint and keeps its spreadsheet fallback."""
    _source, fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=1)
    sheet = tmp_path / 'table.xlsx'
    sheet.write_bytes(b'PK\x03\x04 not really a workbook')
    _vl_responses(monkeypatch, [(400, {})])
    _record_sleeps(monkeypatch)

    markdown, details = paddle_service.convert_to_markdown_with_details(str(sheet), profile_id='openai_vision')

    assert markdown == '# fallback'
    assert len(fallbacks) == 1


# --- VL time budget: per-page timing and early stop by projection ----------


def _clocked_vl_pages(monkeypatch, seconds_per_page, *, deadlines=None) -> list:
    """Each vision call advances a fake clock by the next value of
    `seconds_per_page` (the last value repeats); returns the call log.
    Rendering a page costs 1 s on the same clock."""
    clock = {'now': 1000.0}
    calls: list = []
    monkeypatch.setattr(paddle_service, '_monotonic', lambda: clock['now'])

    def render(*args):
        clock['now'] += 1.0
        return 'aGk='

    monkeypatch.setattr(paddle_service, '_page_to_base64_png', render)

    def fake_call(**kwargs):
        if deadlines is not None:
            deadlines.append(kwargs.get('deadline'))
        calls.append(kwargs['page_num'])
        clock['now'] += seconds_per_page[min(len(calls), len(seconds_per_page)) - 1]
        return f'page {kwargs["page_num"]}'

    monkeypatch.setattr(paddle_service, '_call_vision_chat_api', fake_call)
    return calls


def test_openai_vision_records_per_page_timing(monkeypatch, tmp_path):
    _install_fake_pypdfium2(monkeypatch)
    source, fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=3)
    calls = _clocked_vl_pages(monkeypatch, [2.0, 5.0, 3.0])

    _markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision')

    assert calls == [1, 2, 3]
    assert fallbacks == []
    # Page time includes rendering (1 s each on the fake clock).
    assert details['vl_timing'] == {'pages': 3, 'seconds_total': 13.0, 'seconds_max': 6.0}


def test_vl_aborts_when_projection_exceeds_time_budget(monkeypatch, tmp_path):
    """100 pages at 21 s each (1 s render + 20 s call) project to 2100 s, over
    80 % of the 1500 s soft limit: stop after the third paid page instead of
    running into the limit."""
    monkeypatch.setattr(paddle_service.settings, 'celery_task_soft_time_limit_seconds', 1500)
    source, fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=100)
    calls = _clocked_vl_pages(monkeypatch, [20.0])

    with pytest.raises(paddle_service.VlExtractionError) as exc_info:
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision')

    assert calls == [1, 2, 3]
    assert fallbacks == []
    exc = exc_info.value
    assert exc.kind == 'vl_time_budget'
    assert 'projected' in str(exc) and '2100 s' in str(exc) and '1200 s' in str(exc)
    assert exc.progress['vl_pages_done'] == 3
    assert exc.progress['vl_pages_total'] == 100
    assert exc.progress['vl_timing'] == {'pages': 3, 'seconds_total': 63.0, 'seconds_max': 21.0}


def test_vl_projection_follows_the_configured_soft_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(paddle_service.settings, 'celery_task_soft_time_limit_seconds', 3000)
    source, _fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=100)
    calls = _clocked_vl_pages(monkeypatch, [20.0])

    _markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision')

    assert len(calls) == 100
    assert details['vl_timing']['pages'] == 100


def test_vl_projection_is_rechecked_when_later_pages_slow_down(monkeypatch, tmp_path):
    """Fast first pages, then an endpoint that starts throttling (retry waits
    count as page time): the projection catches it on a later page."""
    monkeypatch.setattr(paddle_service.settings, 'celery_task_soft_time_limit_seconds', 1500)
    source, _fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=40)
    calls = _clocked_vl_pages(monkeypatch, [5.0] * 10 + [90.0])

    with pytest.raises(paddle_service.VlExtractionError) as exc_info:
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision')

    # Projection = time so far + median of the last 3 pages * pages left
    # (1 s render per page included). After page 11: 151 + 6 * 29 = 325 s;
    # after page 12: 242 + 91 * 28 = 2790 s > 1200 s.
    assert calls == list(range(1, 13))
    assert exc_info.value.progress['vl_pages_done'] == 12


def test_vl_short_pdf_is_never_projected(monkeypatch, tmp_path):
    monkeypatch.setattr(paddle_service.settings, 'celery_task_soft_time_limit_seconds', 1500)
    source, _fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=3)
    calls = _clocked_vl_pages(monkeypatch, [500.0])

    _markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision')

    assert calls == [1, 2, 3]
    assert details['vl_timing']['seconds_total'] == 1503.0


@pytest.mark.parametrize('seconds_per_page', [
    [60.0] + [8.0],                  # cold model: the first page is slow
    [10.0, 90.0] + [10.0],           # one page with Retry-After waits
], ids=['cold-first-page', 'one-retry-outlier'])
def test_vl_one_slow_early_page_does_not_stop_a_healthy_document(monkeypatch, tmp_path, seconds_per_page):
    """The projection uses the median of recent pages, so one outlier among
    the first three does not extrapolate onto the whole document."""
    monkeypatch.setattr(paddle_service.settings, 'celery_task_soft_time_limit_seconds', 1500)
    source, _fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=100 if seconds_per_page[0] == 10.0 else 50)
    calls = _clocked_vl_pages(monkeypatch, seconds_per_page)

    _markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision')

    assert len(calls) == details['vl_timing']['pages']
    assert details['vl_timing']['seconds_total'] < 1200


def test_vl_pdf_pages_get_a_retry_deadline_from_the_soft_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(paddle_service.settings, 'celery_task_soft_time_limit_seconds', 1500)
    source, _fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=2)
    deadlines: list = []
    _clocked_vl_pages(monkeypatch, [1.0], deadlines=deadlines)

    paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision')

    # Fake clock starts at 1000; 95 % of 1500 s.
    assert deadlines == [1000.0 + 1425.0, 1000.0 + 1425.0]


def test_call_vision_chat_api_skips_a_retry_that_cannot_finish_before_the_deadline(monkeypatch):
    clock = {'now': 1000.0}
    monkeypatch.setattr(paddle_service, '_monotonic', lambda: clock['now'])
    served = _vl_responses(monkeypatch, [(503, {})])
    sleeps = _record_sleeps(monkeypatch)

    # 1000 + 5 s wait + 120 s request > 1100: no retry, stop as a budget stop.
    with pytest.raises(paddle_service.VlExtractionError) as exc_info:
        paddle_service._call_vision_chat_api(
            api_base='https://vl.example.com', bearer_token='t', model_name='m', system_prompt='p',
            image_b64='aGk=', page_num=7, connection_label='Prod VL', deadline=1100.0,
        )
    assert exc_info.value.kind == 'vl_time_budget'
    assert 'returned HTTP 503 for page 7' in str(exc_info.value)
    assert served['n'] == 1
    assert sleeps == []

    # Enough time left: the normal retries run.
    served = _vl_responses(monkeypatch, [(503, {}), (200, {})])
    assert paddle_service._call_vision_chat_api(
        api_base='https://vl.example.com', bearer_token='t', model_name='m', system_prompt='p',
        image_b64='aGk=', page_num=7, connection_label='Prod VL', deadline=2000.0,
    ) == 'page text'
    assert served['n'] == 2


def test_openai_vision_records_timing_for_a_single_image(monkeypatch, tmp_path):
    _install_fake_pypdfium2(monkeypatch)
    monkeypatch.setattr(paddle_service.settings, 'openai_api_base_url', 'https://api.example.com')
    monkeypatch.setattr(paddle_service.settings, 'openai_api_bearer_token', 'env-token')
    source = tmp_path / 'scan.png'
    source.write_bytes(b'\x89PNG\r\n\x1a\nfakepng')
    _clocked_vl_pages(monkeypatch, [7.0])

    _structures, meta = paddle_service._openai_vision_to_structure(source, {}, vl_override=None)

    assert meta['vl_timing'] == {'pages': 1, 'seconds_total': 7.0, 'seconds_max': 7.0}


# --- Cooperative cancel when the job's claim is gone ------------------------


def test_openai_vision_stops_between_pages_when_cancelled(monkeypatch, tmp_path):
    import threading

    source, fallbacks = _vl_pdf_conversion(monkeypatch, tmp_path, pages=4)
    cancel = threading.Event()
    calls: list[int] = []

    def fake(url, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            cancel.set()  # the heartbeat found the claim gone during page 2
        return paddle_service.safe_fetch_module.SafeFetchResponse(
            status_code=200, headers={}, body=b'{"choices": [{"message": {"content": "page text"}}]}', final_url=url,
        )

    monkeypatch.setattr(paddle_service.safe_fetch_module, 'safe_fetch', fake)
    with pytest.raises(paddle_service.ConversionCancelled):
        paddle_service.convert_to_markdown_with_details(str(source), profile_id='openai_vision', cancel_event=cancel)
    assert len(calls) == 2  # no VL call after the page in flight
    assert fallbacks == []


def _fake_ppstructure(monkeypatch, on_predict):
    class _Result:
        json = {'res': {'parsing_res_list': []}}
        markdown = {}

    class FakePipeline:
        def __init__(self, **kwargs):
            pass

        def predict(self, path):
            on_predict(path)
            return [_Result()]

    fake = type(sys)('paddleocr')
    fake.PPStructureV3 = FakePipeline
    monkeypatch.setitem(sys.modules, 'paddleocr', fake)
    monkeypatch.setattr(
        paddle_service, '_adaptive_pdf_chunk_page_size',
        lambda **kwargs: (1, {'enabled': True, 'chunk_page_size': 1}),
    )


def test_ppstructure_stops_between_pdf_chunks_when_cancelled(monkeypatch, tmp_path):
    import threading

    source = tmp_path / 'scan.pdf'
    _blank_pdf(source, 3)
    cancel = threading.Event()
    chunks: list[str] = []

    def on_predict(path):
        chunks.append(path)
        cancel.set()

    _fake_ppstructure(monkeypatch, on_predict)
    token = paddle_service._CANCEL_EVENT.set(cancel)
    try:
        with pytest.raises(paddle_service.ConversionCancelled):
            paddle_service._paddleocr_to_structure(
                source, 'ppocrv6_tiny', paddle_service._PADDLE_PROFILES['ppocrv6_tiny'], {},
            )
    finally:
        paddle_service._CANCEL_EVENT.reset(token)
    assert len(chunks) == 1


def test_cancelled_pdf_conversion_does_not_fall_back(monkeypatch, tmp_path):
    import threading

    source = tmp_path / 'scan.pdf'
    source.write_bytes(b'%PDF-1.4 placeholder')
    fallbacks = _ocr_raises(monkeypatch, paddle_service.ConversionCancelled('claim gone'))

    with pytest.raises(paddle_service.ConversionCancelled):
        paddle_service.convert_to_markdown_with_details(
            str(source), profile_id='ppocrv6_tiny', cancel_event=threading.Event(),
        )
    assert fallbacks == []


def test_cancelled_eml_attachment_is_not_skipped(monkeypatch, tmp_path):
    original_convert = paddle_service.convert_to_markdown_with_details

    def convert(input_path, profile_id=None, metadata=None, vl_override=None, **kwargs):
        if str(input_path).endswith('.pdf'):
            raise paddle_service.ConversionCancelled('claim gone')
        return original_convert(input_path, profile_id, metadata, vl_override, **kwargs)

    monkeypatch.setattr(paddle_service, 'convert_to_markdown_with_details', convert)
    _paddle_settings(monkeypatch)
    source = tmp_path / 'mail.eml'
    source.write_bytes(_mail_with_attachments('Mail with a PDF', [('scan.pdf', b'%PDF-1.4 x')]))

    with pytest.raises(paddle_service.ConversionCancelled):
        original_convert(str(source), profile_id='ppocrv6_tiny')


def test_a_set_cancel_event_stops_before_any_work(monkeypatch, tmp_path):
    import threading

    source = tmp_path / 'note.md'
    source.write_text('# Hallo\n')
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(paddle_service.ConversionCancelled):
        paddle_service.convert_to_markdown_with_details(str(source), cancel_event=cancel)


def test_vl_retry_wait_ends_early_when_cancelled(monkeypatch):
    import threading

    cancel = threading.Event()
    cancel.set()
    token = paddle_service._CANCEL_EVENT.set(cancel)
    slept = []
    monkeypatch.setattr(paddle_service, '_sleep', lambda seconds: slept.append(seconds))
    try:
        with pytest.raises(paddle_service.ConversionCancelled):
            paddle_service._retry_wait(30)
    finally:
        paddle_service._CANCEL_EVENT.reset(token)
    assert slept == []


def test_transcript_refinement_stops_between_chunks_when_cancelled(monkeypatch):
    import threading

    from app.services import transcript_refine

    cancel = threading.Event()
    calls: list[int] = []

    def complete(refinement, chunk, index, total):
        calls.append(index)
        cancel.set()
        return chunk

    monkeypatch.setattr(transcript_refine, '_complete', complete)
    monkeypatch.setattr(transcript_refine, 'split_into_chunks', lambda markdown: ['a', 'b', 'c'])
    token = paddle_service._CANCEL_EVENT.set(cancel)
    try:
        with pytest.raises(paddle_service.ConversionCancelled):
            transcript_refine.refine_transcript('text', object())
    finally:
        paddle_service._CANCEL_EVENT.reset(token)
    assert calls == [1]


# --- .eml attachments under a VL connection (review after v0.7.39) -----------


def _eml_with_pdf_attachment(tmp_path):
    from email.mime.application import MIMEApplication
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    msg = MIMEMultipart()
    msg['Subject'] = 'Vertrag'
    msg['From'] = 'sender@example.com'
    msg['To'] = 'recipient@example.com'
    msg.attach(MIMEText('Anbei der Vertrag.', 'plain'))
    pdf = MIMEApplication(b'%PDF-1.4 fake', _subtype='pdf')
    pdf.add_header('Content-Disposition', 'attachment', filename='vertrag.pdf')
    msg.attach(pdf)
    eml = tmp_path / 'mail.eml'
    eml.write_bytes(msg.as_bytes())
    return eml


def test_eml_attachments_use_the_jobs_vl_connection(tmp_path, monkeypatch):
    """A 'vl:<connection>' job sends its mail attachments to the chosen
    connection, never to the endpoint from the environment."""
    eml = _eml_with_pdf_attachment(tmp_path)
    original = paddle_service.convert_to_markdown_with_details
    seen = []

    def _convert(input_path, profile_id=None, metadata=None, vl_override=None, **kwargs):
        if str(input_path).endswith('.pdf'):
            seen.append(vl_override)
            return '# Vertrag\n\nText', {'page_count': 2}
        return original(input_path, profile_id, metadata, vl_override, **kwargs)

    monkeypatch.setattr(paddle_service, 'convert_to_markdown_with_details', _convert)
    override = {'base_url': 'https://internal-vllm.example', 'token': 't', 'model': 'm'}
    markdown, _ = original(str(eml), profile_id='ppocrv6_tiny', vl_override=override)

    assert seen == [override]
    assert 'Vertrag' in markdown


def test_eml_pdf_attachment_vl_failure_fails_the_mail(tmp_path, monkeypatch):
    """Like a PDF uploaded on its own: a VL failure on a PDF
    attachment fails the job instead of dropping the attachment."""
    eml = _eml_with_pdf_attachment(tmp_path)
    original = paddle_service.convert_to_markdown_with_details

    def _convert(input_path, profile_id=None, metadata=None, vl_override=None, **kwargs):
        if str(input_path).endswith('.pdf'):
            raise paddle_service.VlExtractionError('VL endpoint returned HTTP 503', kind='vl_time_budget')
        return original(input_path, profile_id, metadata, vl_override, **kwargs)

    monkeypatch.setattr(paddle_service, 'convert_to_markdown_with_details', _convert)
    with pytest.raises(paddle_service.VlExtractionError, match='Attachment vertrag.pdf: VL endpoint') as raised:
        original(str(eml), profile_id='ppocrv6_tiny')
    assert raised.value.kind == 'vl_time_budget'


def test_eml_image_attachment_vl_failure_is_skipped_as_before(tmp_path, monkeypatch):
    """Only a PDF (or a nested mail) fails the mail: an image attachment the
    VL endpoint rejects (a tiny logo) stays a skipped line."""
    from email.mime.image import MIMEImage
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    msg = MIMEMultipart()
    msg['Subject'] = 'Logo'
    msg.attach(MIMEText('Text der Mail.', 'plain'))
    logo = MIMEImage(b'\x89PNG\r\n\x1a\n' + b'0' * 32, _subtype='png')
    logo.add_header('Content-Disposition', 'attachment', filename='logo.png')
    msg.attach(logo)
    eml = tmp_path / 'logo.eml'
    eml.write_bytes(msg.as_bytes())
    original = paddle_service.convert_to_markdown_with_details

    def _convert(input_path, profile_id=None, metadata=None, vl_override=None, **kwargs):
        if str(input_path).endswith('.png'):
            raise paddle_service.VlExtractionError('VL endpoint returned HTTP 400')
        return original(input_path, profile_id, metadata, vl_override, **kwargs)

    monkeypatch.setattr(paddle_service, 'convert_to_markdown_with_details', _convert)
    markdown, _ = original(str(eml), profile_id='ppocrv6_tiny')
    assert '(skipped: logo.png — conversion error: VL endpoint returned HTTP 400)' in markdown
    assert 'Text der Mail.' in markdown


# --- Pipeline load time per conversion --------------------------------


class _FakeResult:
    def __init__(self):
        self.json = {'res': {'page_index': 0, 'parsing_res_list': [{
            'block_label': 'text', 'block_content': 'Loaded text', 'block_bbox': [0, 0, 10, 10],
            'block_id': 1, 'block_order': 1,
        }]}}
        self.markdown = {'markdown': ''}


class _FakePipeline:
    def predict(self, path, **kwargs):
        return [_FakeResult()]


def test_convert_reports_pipeline_load_meta(monkeypatch, tmp_path):
    """PP-Structure is built per conversion (no per-process
    cache): every load is a miss with its build time. PaddleOCR-VL keeps its
    pipeline per process: the second conversion is a hit. Both reach the
    job's details as pipeline_load."""
    source = tmp_path / 'scan.png'
    source.write_bytes(b'png')

    def slow_build(profile):
        time.sleep(0.05)
        return _FakePipeline()

    monkeypatch.setattr(paddle_service.ppstructure_pipeline, 'build', slow_build)
    _pages, meta = paddle_service._paddleocr_to_structure(source, 'ppocrv6_tiny', {'pipeline': 'ppstructurev3'}, {})
    load = meta['pipeline_load']
    assert (load['pipeline'], load['cache_hit']) == ('ppstructurev3', False)
    assert load['load_seconds'] >= 0.05

    fake = types.ModuleType('paddleocr')
    built = []

    class PaddleOCRVL:
        def __init__(self, **kwargs):
            built.append(kwargs)
            time.sleep(0.05)

        def predict(self, path, **kwargs):
            return [_FakeResult()]

    fake.PaddleOCRVL = PaddleOCRVL
    monkeypatch.setitem(sys.modules, 'paddleocr', fake)
    monkeypatch.setattr(paddle_service, '_PADDLE_VL_PIPELINES', {})
    _pages, cold = paddle_service._paddlevl_to_structure(source, {'selected_device': 'cpu'})
    _pages, warm = paddle_service._paddlevl_to_structure(source, {'selected_device': 'cpu'})
    assert len(built) == 1
    assert (cold['pipeline_load']['pipeline'], cold['pipeline_load']['cache_hit']) == ('paddlevl', False)
    assert cold['pipeline_load']['load_seconds'] >= 0.05
    assert warm['pipeline_load'] == {'pipeline': 'paddlevl', 'cache_hit': True, 'load_seconds': 0.0}

    # convert_to_markdown_with_details hands it on to the job's execution.
    monkeypatch.setattr(paddle_service, 'get_paddle_settings', lambda: {'default_profile': 'ppocrv6_tiny', 'timeout_seconds': 30})
    monkeypatch.setattr(paddle_service, '_paddleocr_available', lambda: True)
    monkeypatch.setattr(paddle_service, '_check_image_budget', lambda source: None)
    _markdown, details = paddle_service.convert_to_markdown_with_details(str(source), profile_id='ppocrv6_tiny')
    assert details['engine'] == 'paddleocr'
    assert details['pipeline_load']['pipeline'] == 'ppstructurev3'
    assert details['pipeline_load']['cache_hit'] is False


def test_oversized_author_frontmatter_is_ignored(tmp_path, monkeypatch):
    source = tmp_path / 'note.md'
    limit = paddle_service._MAX_AUTHOR_FRONTMATTER_CHARS
    head = 'language: de\nnote: '
    source.write_text(f'---\n{head}{"a" * (limit - len(head))}\n---\nText\n', encoding='utf-8')
    assert paddle_service._author_frontmatter(source) == {'language': 'de'}

    source.write_text(f'---\n{head}{"a" * (limit - len(head) + 1)}\n---\nText\n', encoding='utf-8')
    monkeypatch.setattr(paddle_service.yaml, 'compose', lambda *a, **k: pytest.fail('parsed an oversized block'))
    assert paddle_service._author_frontmatter(source) == {}
    markdown, _ = paddle_service.convert_to_markdown_with_details(str(source))
    assert markdown.rstrip().endswith('Text') and 'language: de' not in markdown


def _vl_body(monkeypatch, body) -> None:
    monkeypatch.setattr(
        paddle_service.safe_fetch_module, 'safe_fetch',
        lambda url, **kwargs: paddle_service.safe_fetch_module.SafeFetchResponse(
            status_code=200, headers={}, body=json.dumps(body).encode(), final_url=url,
        ),
    )


@pytest.mark.parametrize('content, expected', [
    ([{'type': 'text', 'text': 'Seite '}, {'type': 'text', 'text': '1\n'}], 'Seite 1'),
    (' Seite 1 ', 'Seite 1'),
    (None, ''),
])
def test_call_vision_chat_api_reads_text_and_text_parts(monkeypatch, content, expected):
    _vl_body(monkeypatch, {'choices': [{'message': {'content': content}}]})
    assert _call_page() == expected


@pytest.mark.parametrize('body', [
    [],
    'text',
    {'choices': []},
    {'choices': {'message': {'content': 'x'}}},
    {'choices': ['x']},
    {'choices': [{}]},
    {'choices': [{'message': 'x'}]},
    {'choices': [{'message': {'content': {'text': 'x'}}}]},
    {'choices': [{'message': {'content': [{'type': 'text', 'text': 'x'}, {'type': 'image_url'}]}}]},
    {'choices': [{'message': {'content': [{'type': 'text', 'text': None}]}}]},
])
def test_call_vision_chat_api_refuses_an_unexpected_response_format(monkeypatch, body):
    _vl_body(monkeypatch, body)
    with pytest.raises(paddle_service.VlExtractionError, match='Prod VL'):
        _call_page()
