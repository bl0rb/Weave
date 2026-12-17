"""What the OpenAPI schema says about the answers of the search routes that are
no result, and about the headers of all of them."""

from pydantic import BaseModel


class ErrorResponse(BaseModel):
    detail: str


def _integer_header(description: str) -> dict:
    return {'description': description, 'schema': {'type': 'integer'}}


_REQUEST_ID = {
    'X-Request-Id': {'description': 'Also in the log of Weave-API', 'schema': {'type': 'string'}},
}
# app/core/ratelimit.py
_BUDGET = {
    'X-RateLimit-Limit': _integer_header('Requests per minute this caller has'),
    'X-RateLimit-Remaining': _integer_header('Requests left in this minute'),
    'X-RateLimit-Reset': _integer_header('Seconds until the full number is available again'),
}
_RETRY_AFTER = {'Retry-After': _integer_header('Seconds, the same value as X-RateLimit-Reset')}


def documented_answers(success: int, errors: dict[int, str]) -> dict[int, dict]:
    """`responses=` of a route behind `enforce_rate_limit`. `errors` are its own
    ones; those every such route can give are added. Not 422: naming it here
    would replace FastAPI's own description of it."""
    errors = {
        401: 'The credential is missing, unknown, expired or disabled',
        403: 'The caller may not use this route, or has no knowledge space at all',
        429: 'The requests of this minute are used up',
        503: 'The caller or their rights could not be checked',
        **errors,
    }
    documented: dict[int, dict] = {success: {'headers': _REQUEST_ID | _BUDGET}}
    for status, description in sorted(errors.items()):
        # A caller nobody knows has no budget.
        headers = _REQUEST_ID if status == 401 else _REQUEST_ID | _BUDGET
        if status == 429:
            headers = headers | _RETRY_AFTER
        documented[status] = {'model': ErrorResponse, 'description': description, 'headers': headers}
    return documented
