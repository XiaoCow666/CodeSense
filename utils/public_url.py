"""Validation helpers for externally delivered account-security links."""

from urllib.parse import urlsplit


def normalize_public_base_url(value: object, *, require_https: bool = False) -> str:
    base_url = str(value or '').strip().rstrip('/')
    if not base_url:
        return ''

    parsed = urlsplit(base_url)
    allowed_schemes = {'https'} if require_https else {'http', 'https'}
    if (
        parsed.scheme.lower() not in allowed_schemes
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in ('', '/')
    ):
        expected = 'HTTPS 站点根地址' if require_https else 'HTTP(S) 站点根地址'
        raise ValueError(f'APP_BASE_URL 必须是有效的{expected}，且不能包含账号、路径、查询或片段')
    return base_url
