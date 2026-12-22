"""On-demand LLM recommendation ("Handlungsempfehlung") for the portal review
page, answered by the LLM of the document's knowledge space
(app/services/llm_access.py), reached through safe_fetch with the
chat-LLM private-host allowlist. The model only sees the quality-gate result
and a capped excerpt of the markdown; it must answer with strict JSON that is
validated here, invalid items are dropped. Errors carry no base_url -- the
caller maps them to a generic API error and the details stay in the log.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import CollectionLlmAccess
from app.services import llm_access
from app.services import safe_fetch as safe_fetch_module
from app.services.chat_provider import chat_completions_url

logger = logging.getLogger(__name__)

_EXCERPT_CHARS = 12_000
_MAX_FINDINGS = 40
_MAX_RECOMMENDATIONS = 6
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_OUTPUT_TOKENS = 1500
_DEFAULT_TEMPERATURE = 0.2
_SEVERITIES = ('info', 'warning', 'critical')
_ACTIONS = ('release', 'edit', 'reprocess', 'skip', 'check')


class AnalysisNotConfigured(Exception):
    """No enabled central chat provider with base_url and model."""


class AnalysisFailed(Exception):
    """Provider unreachable, HTTP error or unusable answer."""


@dataclass(frozen=True)
class AnalysisResult:
    summary: str
    recommendations: list[dict[str, str]]


def analysis_configured(db: Session) -> bool:
    """Whether the feature is offered at all; the document's knowledge space
    decides per call (app/services/llm_access.py)."""
    return llm_access.global_target(db) is not None or db.scalar(
        select(CollectionLlmAccess.collection_id).where(
            CollectionLlmAccess.enabled.is_(True), CollectionLlmAccess.base_url != '', CollectionLlmAccess.model != '',
        ).limit(1)
    ) is not None


def _excerpt(markdown: str) -> str:
    if len(markdown) <= _EXCERPT_CHARS:
        return markdown
    half = _EXCERPT_CHARS // 2
    return f'{markdown[:half]}\n\n[... gekürzt ...]\n\n{markdown[-half:]}'


def _system_prompt(locale: str) -> str:
    language = 'Deutsch' if locale == 'de' else 'English'
    return (
        'You review the conversion quality of a document that was converted to Markdown (OCR/extraction) '
        'and advise the reviewer what to do before releasing it to the knowledge base. '
        'Answer ONLY with strict JSON, no prose and no code fences, in exactly this shape: '
        '{"summary": string, "recommendations": [{"severity": "info"|"warning"|"critical", '
        '"action": "release"|"edit"|"reprocess"|"skip"|"check", "title": string, "detail": string}]}. '
        f'At most {_MAX_RECOMMENDATIONS} recommendations, most important first. '
        'Base them only on the given quality data and excerpt; do not invent content. '
        f'Write summary, titles and details in {language}.'
    )


def _user_prompt(quality: dict[str, Any], findings: list[dict[str, Any]], markdown: str) -> str:
    data = {
        'grade': quality.get('grade'),
        'score': quality.get('score'),
        'recommendation': quality.get('recommendation'),
        'signals': quality.get('signals'),
        'issues': quality.get('issues'),
        'findings': findings[:_MAX_FINDINGS],
        'findings_total': len(findings),
    }
    return (
        f'Quality gate result:\n{json.dumps(data, ensure_ascii=False, default=str)}\n\n'
        f'Markdown (excerpt):\n{_excerpt(markdown)}'
    )


def _strip_fences(content: str) -> str:
    cleaned = content.strip()
    if cleaned.startswith('```'):
        cleaned = cleaned.strip('`').split('\n', 1)[-1].rstrip('`').strip()
    return cleaned


def _parse(content: str) -> AnalysisResult:
    try:
        data = json.loads(_strip_fences(content))
    except ValueError as exc:
        raise AnalysisFailed('answer is not JSON') from exc
    if not isinstance(data, dict) or not isinstance(data.get('summary'), str) or not data['summary'].strip():
        raise AnalysisFailed('answer has no summary')
    recommendations: list[dict[str, str]] = []
    raw = data.get('recommendations')
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        title, detail = item.get('title'), item.get('detail')
        if item.get('severity') not in _SEVERITIES or item.get('action') not in _ACTIONS:
            continue
        if not isinstance(title, str) or not title.strip() or not isinstance(detail, str):
            continue
        recommendations.append(
            {'severity': item['severity'], 'action': item['action'], 'title': title.strip(), 'detail': detail.strip()}
        )
        if len(recommendations) >= _MAX_RECOMMENDATIONS:
            break
    return AnalysisResult(summary=data['summary'].strip(), recommendations=recommendations)


def analyze_document(
    db: Session, *, collection_id: str | None, quality: dict[str, Any], findings: list[dict[str, Any]], markdown: str,
    locale: str,
) -> AnalysisResult:
    """Ask the LLM of the document's knowledge space for a recommendation.
    Raises AnalysisNotConfigured / AnalysisFailed."""
    target = llm_access.target_for(db, collection_id)
    if target is None:
        raise AnalysisNotConfigured
    db.rollback()
    payload: dict[str, object] = {
        'model': target.model,
        'messages': [
            {'role': 'system', 'content': _system_prompt(locale)},
            {'role': 'user', 'content': _user_prompt(quality, findings, markdown)},
        ],
        'max_tokens': _MAX_OUTPUT_TOKENS,
        'temperature': target.temperature if target.temperature is not None else _DEFAULT_TEMPERATURE,
    }
    headers = {'Content-Type': 'application/json'}
    if target.api_key:
        headers['Authorization'] = f'Bearer {target.api_key}'
    try:
        response = safe_fetch_module.safe_fetch(
            chat_completions_url(target.base_url),
            method='POST',
            headers=headers,
            body=json.dumps(payload).encode(),
            timeout=target.timeout_seconds,
            max_bytes=_MAX_RESPONSE_BYTES,
            max_redirects=target.max_redirects,
            allowed_private_hosts=frozenset(settings.chat_llm_private_host_allowlist),
        )
    except safe_fetch_module.SafeFetchError as exc:
        # base_url is admin-configured and may name an internal host: log only.
        logger.warning('chat provider "%s" unreachable for document analysis', target.name)
        raise AnalysisFailed('provider unreachable') from exc
    if response.status_code >= 300:
        logger.warning('chat provider "%s" answered HTTP %s for document analysis', target.name, response.status_code)
        raise AnalysisFailed(f'HTTP {response.status_code}')
    try:
        content = json.loads(response.body)['choices'][0]['message']['content']
        if not isinstance(content, str):
            raise TypeError
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        logger.warning('chat provider "%s" returned a non-OpenAI answer for document analysis', target.name)
        raise AnalysisFailed('unexpected response format') from exc
    try:
        return _parse(content)
    except AnalysisFailed:
        logger.warning('chat provider "%s" returned an unusable analysis', target.name)
        raise
