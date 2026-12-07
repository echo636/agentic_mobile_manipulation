"""Attach camera files offloaded by Antigravity to native Gemini tool responses."""
import base64
from contextlib import contextmanager
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import ssl
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener


_OFFLOADED = re.compile(r'\[Resource offloaded to (file://[^\]\r\n]+)\]')
_MEDIA = re.compile(r'brain/[0-9a-fA-F-]{36}/\.system_generated/steps/[0-9]+/media_[0-9]+\.(jpg|jpeg|png|webp)')
_NATIVE_PATH = re.compile(r'/v1(?:beta|alpha)?/models(?:/[\w.:-]+)?')


def attach_camera_images(payload, media_root, cli_home):
    """Attach the latest camera-bearing robot turn. Older photos stay available on demand."""
    prefix = cli_home.as_uri() + '/'
    calls = {}
    latest = []
    for turn in payload.get('contents', ()):
        group = []
        for part in turn.get('parts', ()):
            call = part.get('functionCall', {})
            if call.get('name') == 'call_mcp_tool' and call.get('id'):
                calls[call['id']] = call.get('args', {}).get('ServerName')
            result = part.get('functionResponse', {})
            if result.get('name') != 'call_mcp_tool' or calls.get(result.get('id')) != 'manipulation':
                continue
            output = result.get('response', {}).get('output')
            if not isinstance(output, str):
                continue
            refs = [uri[len(prefix):] for uri in _OFFLOADED.findall(output)
                    if uri.startswith(prefix) and _MEDIA.fullmatch(uri[len(prefix):])]
            native_images = any(p.get('inlineData', {}).get('mimeType', '').startswith('image/')
                                for p in result.get('parts', ()))
            if refs or native_images:
                group.append((result, refs))
        if group:
            latest = group

    audit = []
    for result, refs in latest:
        parts = result.setdefault('parts', [])
        already_attached = {p['inlineData'].get('data') for p in parts if 'inlineData' in p}
        for ref in refs:
            path = (media_root / ref).resolve()
            if not path.is_relative_to(media_root.resolve()):
                raise ValueError('Camera file outside the episode')
            data = path.read_bytes()
            mime = 'image/' + ('jpeg' if path.suffix in ('.jpg', '.jpeg') else path.suffix[1:])
            encoded = base64.b64encode(data).decode('ascii')
            if encoded in already_attached:
                continue
            parts.append({'inlineData': {'mimeType': mime, 'data': encoded}})
            audit.append(hashlib.sha256(data).hexdigest())
    return audit


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


@contextmanager
def camera_endpoint(upstream, key, media_root, cli_home, audit_path):
    """Bind a per-actor loopback endpoint, stream provider responses and keep keys in memory."""
    url = urlsplit(upstream)
    if (url.scheme != 'https' and not (url.scheme == 'http' and url.hostname in ('127.0.0.1', 'localhost', '::1'))) or url.username or url.password or url.query or url.fragment:
        raise ValueError('Invalid Gemini provider base URL')
    token = secrets.token_urlsafe(32)
    tls = ssl.create_default_context()
    system_ca = Path('/etc/ssl/certs/ca-certificates.crt')
    if not tls.cert_store_stats()['x509_ca'] and system_ca.is_file():
        tls.load_verify_locations(cafile=str(system_ca))
    handlers = [_NoRedirect(), HTTPSHandler(context=tls)]
    if url.hostname in ('127.0.0.1', 'localhost', '::1'):
        handlers.append(ProxyHandler({}))
    opener = build_opener(*handlers)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def forward(self):
            target = urlsplit(self.path)
            query = parse_qsl(target.query, keep_blank_values=True)
            supplied = self.headers.get('x-goog-api-key') or dict(query).get('key', '')
            if not hmac.compare_digest(supplied, token):
                return self.send_error(403)
            if not _NATIVE_PATH.fullmatch(target.path):
                return self.send_error(404)
            body = None
            if self.command == 'POST':
                body = self.rfile.read(int(self.headers['Content-Length']))
                if target.path.endswith((':generateContent', ':streamGenerateContent', ':countTokens')):
                    try:
                        payload = json.loads(body)
                        hashes = attach_camera_images(payload, media_root, cli_home)
                        if hashes:
                            body = json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode()
                            with audit_path.open('a') as stream:
                                print(json.dumps({'method': target.path.rsplit(':', 1)[-1], 'image_sha256': hashes}), file=stream)
                    except (ValueError, OSError, UnicodeError):
                        return self.send_error(502, 'Could not attach the episode camera observation')
            path = urlunsplit(('', '', target.path, urlencode([(k, v) for k, v in query if k != 'key']), ''))
            headers = {'Content-Type': 'application/json', 'Accept': self.headers.get('Accept', '*/*'),
                       'Accept-Encoding': 'identity', 'x-goog-api-key': key}
            if user_agent := self.headers.get('User-Agent'):
                headers['User-Agent'] = user_agent
            request = Request(upstream.rstrip('/') + path, data=body, headers=headers, method=self.command)
            try:
                response = opener.open(request, timeout=None)
            except HTTPError as exc:
                response = exc
            except (OSError, URLError):
                return self.send_error(502, 'Gemini provider connection failed')
            with response:
                self.send_response(response.status)
                for field in ('Content-Type', 'Content-Encoding', 'Content-Length', 'Retry-After'):
                    if field in response.headers:
                        self.send_header(field, response.headers[field])
                self.end_headers()
                try:
                    while block := response.read1(65536):
                        self.wfile.write(block)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        do_GET = do_POST = forward

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {'GOOGLE_GEMINI_BASE_URL': f'http://127.0.0.1:{server.server_port}', 'GEMINI_API_KEY': token}
        finally:
            server.shutdown()
            thread.join()
