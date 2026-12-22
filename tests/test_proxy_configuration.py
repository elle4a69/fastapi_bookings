"""Defensive configuration and forwarded-request behavior checks."""
import asyncio
from pathlib import Path

from starlette.requests import Request
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.services.sms.verification_challenges import verification_source
from app.core.config import settings


def test_production_compose_uses_same_explicit_proxy_list():
    import yaml
    compose = yaml.safe_load((Path(__file__).resolve().parents[1] / 'docker-compose.prod.yml').read_text())
    web = compose['services']['web']
    command = web['command']
    expected = '${PHONE_VERIFICATION_TRUSTED_PROXIES:-127.0.0.1}'
    assert command[command.index('--forwarded-allow-ips') + 1] == expected
    assert f'PHONE_VERIFICATION_TRUSTED_PROXIES={expected}' in web['environment']


def test_proxy_headers_preserve_https_and_source_only_for_configured_peer(monkeypatch):
    monkeypatch.setattr(settings, 'PHONE_VERIFICATION_TRUSTED_PROXIES', '10.2.3.0/24')
    seen = []

    async def target(scope, receive, send):
        request = Request(scope, receive)
        seen.append((scope['scheme'], scope['client'][0], verification_source(request)))

    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def send(_message):
        pass

    def run(peer):
        scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                 'method': 'GET', 'scheme': 'http', 'path': '/', 'query_string': b'',
                 'root_path': '', 'server': ('test', 80), 'client': (peer, 1234),
                 'headers': [(b'x-forwarded-for', b'198.51.100.9'),
                             (b'x-forwarded-proto', b'https')]}
        asyncio.run(ProxyHeadersMiddleware(target, trusted_hosts='10.2.3.0/24')(scope, receive, send))

    run('10.2.3.4')
    run('203.0.113.7')
    assert seen == [('https', '198.51.100.9', '198.51.100.9'),
                    ('http', '203.0.113.7', '203.0.113.7')]
