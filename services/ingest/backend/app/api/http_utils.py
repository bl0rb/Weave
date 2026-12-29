"""Small HTTP helpers shared by several routers."""

from urllib.parse import quote

EXPORTS_PER_MINUTE = 5
EXPORT_SPOOL_BYTES = 8 * 1024 * 1024
_EXPORT_CHUNK_BYTES = 1024 * 1024


def _content_disposition(disposition: str, filename: str) -> str:
    """RFC 6266/5987 Content-Disposition: ASCII-safe quoted fallback plus a
    UTF-8 filename* parameter for everything else."""
    fallback = ''.join(ch if 32 <= ord(ch) < 127 and ch not in '"\\' else '_' for ch in filename) or 'download'
    return f'{disposition}; filename="{fallback}"; filename*=UTF-8\'\'{quote(filename, safe="")}'


def stream_spooled_file(file):
    try:
        while chunk := file.read(_EXPORT_CHUNK_BYTES):
            yield chunk
    finally:
        file.close()
