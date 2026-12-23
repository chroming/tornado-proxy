#!/usr/bin/env python
#
# Simple asynchronous HTTP proxy with tunnelling (CONNECT).
#
# GET/POST proxying based on
# http://groups.google.com/group/python-tornado/msg/7bea08e7a049cf26
#
# Copyright (C) 2012 Senko Rasic <senko.rasic@dobarkod.hr>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.

import asyncio
import logging
import os
import sys
import json
from urllib.parse import urlparse

import tornado.httpserver
import tornado.ioloop
import tornado.iostream
import tornado.web
import tornado.httpclient
import tornado.httputil
import tornado.tcpclient
import tornado.netutil

logger = logging.getLogger('tornado_proxy')

# Only add handler if not already configured (avoid duplicate handlers on reload)
if not logger.handlers:
    _handler = logging.StreamHandler()
    _formatter = logging.Formatter("%(asctime)s|%(name)s|%(levelname)s|%(message)s")
    _handler.setFormatter(_formatter)
    logger.addHandler(_handler)
    logger.setLevel('INFO')

# ---------- Configuration Constants ----------
RELAY_BUFFER_SIZE = 64 * 1024       # 64 KB per read for tunnel relay
HTTP_REQUEST_TIMEOUT = 60            # seconds for outbound HTTP requests
HTTP_CONNECT_TIMEOUT = 30           # seconds for outbound TCP connect
TUNNEL_CONNECT_TIMEOUT = 30         # seconds for CONNECT tunnel TCP connect
TUNNEL_HANDSHAKE_TIMEOUT = 15       # seconds for upstream proxy CONNECT handshake
TUNNEL_IDLE_TIMEOUT = 300           # seconds without traffic in either direction
TUNNEL_WRITE_TIMEOUT = 30           # seconds waiting for a tunnel write
TUNNEL_SLOT_TIMEOUT = 1             # seconds waiting for an available tunnel slot
HTTP_HEADER_TIMEOUT = 30            # seconds waiting for request headers
HTTP_BODY_TIMEOUT = 60              # seconds waiting for an HTTP request body
MAX_HTTP_CLIENTS = 8                # max concurrent outbound HTTP requests
MAX_TUNNELS = 16                    # max concurrent CONNECT tunnels
MAX_REQUEST_BODY_SIZE = 8 * 1024 * 1024
MAX_RESPONSE_BODY_SIZE = 16 * 1024 * 1024
MAX_IO_BUFFER_SIZE = 16 * 1024 * 1024

_REQUEST_HOP_BY_HOP_HEADERS = frozenset((
    'connection', 'keep-alive', 'proxy-authenticate',
    'proxy-authorization', 'proxy-connection', 'te', 'trailer',
    'transfer-encoding', 'upgrade', 'content-length',
))
_BUFFERED_RESPONSE_HEADERS = _REQUEST_HOP_BY_HOP_HEADERS | frozenset((
    'content-encoding',
))
_STREAM_RESPONSE_HOP_BY_HOP_HEADERS = frozenset((
    'connection', 'keep-alive', 'proxy-authenticate',
    'proxy-authorization', 'proxy-connection', 'te', 'trailer',
    'transfer-encoding', 'upgrade',
))
_STREAM_RESPONSE_BLOCKED_HEADERS = (
    _STREAM_RESPONSE_HOP_BY_HOP_HEADERS | frozenset(('content-length',))
)

_http_client = None
_http_client_loop = None
_http_client_uses_proxy = None
_tunnel_client = None
_tunnel_resolver = None
_tunnel_client_loop = None
_tunnel_slots = None
_tunnel_slots_loop = None

# ---------- Hostname Mapping ----------
hostname_mapping = {}

def _load_hostname_mapping():
    """Load hostname mapping from the working directory or package directory."""
    global hostname_mapping
    module_hosts_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hosts.json")
    hosts_paths = [os.path.join(os.getcwd(), "hosts.json"), module_hosts_path]

    for hosts_path in dict.fromkeys(os.path.abspath(path) for path in hosts_paths):
        if not os.path.exists(hosts_path):
            continue
        try:
            with open(hosts_path, encoding="utf-8") as f:
                hostname_mapping = json.load(f)
            logger.info("Loaded hosts mapping from %s: %s", hosts_path, hostname_mapping)
            return
        except (json.JSONDecodeError, OSError) as e:
            logger.error("Failed to load hosts.json: %s", e)
            return

_load_hostname_mapping()

__all__ = ['ProxyHandler', 'run_proxy', 'shutdown_proxy']


class ResponseTooLarge(Exception):
    """Raised when an upstream response exceeds the configured safety limit."""


# ---------- Upstream Proxy Helpers ----------

def get_proxy(url, scheme=None):
    """Return upstream proxy URL from environment, or None."""
    url_parsed = urlparse(url, scheme='http')
    proxy_key = '%s_proxy' % (scheme or url_parsed.scheme)
    return os.environ.get(proxy_key) or os.environ.get(proxy_key.upper())


def parse_proxy(proxy):
    """Parse proxy URL string to (host, port) tuple."""
    proxy_parsed = urlparse(proxy, scheme='http')
    return proxy_parsed.hostname, proxy_parsed.port


def _filter_headers(headers, blocked_headers):
    """Copy headers while removing hop-by-hop headers and Connection tokens."""
    header_items = list(headers.get_all())
    connection_tokens = set()
    for header, value in header_items:
        if header.lower() == 'connection':
            connection_tokens.update(
                token.strip().lower()
                for token in value.split(',')
                if token.strip()
            )

    blocked = set(blocked_headers) | connection_tokens
    filtered = tornado.httputil.HTTPHeaders()
    for header, value in header_items:
        if header.lower() not in blocked:
            filtered.add(header, value)
    return filtered


def _close_tunnel_client():
    """Close the shared CONNECT resolver and TCP client."""
    global _tunnel_client, _tunnel_resolver, _tunnel_client_loop
    if _tunnel_client is not None:
        _tunnel_client.close()
    if _tunnel_resolver is not None:
        _tunnel_resolver.close()
    _tunnel_client = None
    _tunnel_resolver = None
    _tunnel_client_loop = None


def _get_tunnel_client():
    """Return a shared TCP client with hostname mapping for the current loop."""
    global _tunnel_client, _tunnel_resolver, _tunnel_client_loop
    current_loop = tornado.ioloop.IOLoop.current()
    if _tunnel_client is not None and _tunnel_client_loop is current_loop:
        return _tunnel_client

    _close_tunnel_client()
    resolver = tornado.netutil.Resolver()
    _tunnel_resolver = tornado.netutil.OverrideResolver(
        resolver,
        mapping=hostname_mapping,
    )
    _tunnel_client = tornado.tcpclient.TCPClient(resolver=_tunnel_resolver)
    _tunnel_client_loop = current_loop
    return _tunnel_client


def _get_tunnel_slots():
    """Return the CONNECT concurrency limiter for the current loop."""
    global _tunnel_slots, _tunnel_slots_loop
    current_loop = tornado.ioloop.IOLoop.current()
    if _tunnel_slots is None or _tunnel_slots_loop is not current_loop:
        _tunnel_slots = asyncio.Semaphore(MAX_TUNNELS)
        _tunnel_slots_loop = current_loop
    return _tunnel_slots


def _close_proxy_resources():
    """Close shared network clients during shutdown or loop replacement."""
    global _http_client, _http_client_loop, _http_client_uses_proxy
    if _http_client is not None:
        _http_client.close()
    _http_client = None
    _http_client_loop = None
    _http_client_uses_proxy = None
    _close_tunnel_client()


# ---------- HTTP Fetch ----------

def _get_http_client(use_upstream_proxy):
    """Return a reusable HTTP client for the current IOLoop."""
    global _http_client, _http_client_loop, _http_client_uses_proxy

    current_loop = tornado.ioloop.IOLoop.current()
    if (
        _http_client is not None
        and not _http_client._closed
        and _http_client_loop is current_loop
        and _http_client_uses_proxy == use_upstream_proxy
    ):
        return _http_client

    if _http_client is not None:
        _http_client.close()

    if use_upstream_proxy:
        tornado.httpclient.AsyncHTTPClient.configure(
            'tornado.curl_httpclient.CurlAsyncHTTPClient')
        _http_client = tornado.httpclient.AsyncHTTPClient(
            force_instance=True,
            max_clients=MAX_HTTP_CLIENTS,
        )
    else:
        tornado.httpclient.AsyncHTTPClient.configure(None)
        _http_client = tornado.httpclient.AsyncHTTPClient(
            force_instance=True,
            max_clients=MAX_HTTP_CLIENTS,
            max_buffer_size=MAX_IO_BUFFER_SIZE,
            max_body_size=MAX_RESPONSE_BODY_SIZE,
            hostname_mapping=hostname_mapping,
        )

    _http_client_loop = current_loop
    _http_client_uses_proxy = use_upstream_proxy
    return _http_client

async def fetch_request(url, **kwargs):
    """Fetch *url* through an optional upstream proxy, returning the response."""
    proxy = get_proxy(url)
    if proxy:
        logger.debug('Forward request via upstream proxy %s', proxy)
        host, port = parse_proxy(proxy)
        kwargs['proxy_host'] = host
        kwargs['proxy_port'] = port

    # Set sensible timeouts if not already provided by the caller
    kwargs.setdefault('request_timeout', HTTP_REQUEST_TIMEOUT)
    kwargs.setdefault('connect_timeout', HTTP_CONNECT_TIMEOUT)

    client = _get_http_client(proxy is not None)
    response = await client.fetch(url, raise_error=False, **kwargs)
    if response.body is not None and len(response.body) > MAX_RESPONSE_BODY_SIZE:
        raise ResponseTooLarge(
            'upstream response exceeds %d bytes' % MAX_RESPONSE_BODY_SIZE
        )
    return response


# ---------- Tunnel Relay ----------

async def relay_stream(reader, writer, on_activity):
    """Copy data from *reader* iostream to *writer* iostream until EOF or close."""
    try:
        while not reader.closed() and not writer.closed():
            data = await reader.read_bytes(RELAY_BUFFER_SIZE, partial=True)
            if not data:
                break
            if writer.closed():
                break
            # Await write() to apply back-pressure and avoid unbounded memory usage.
            # Tornado 6's IOStream.write() returns Future[None] that resolves on flush.
            await _write_with_timeout(writer, data)
            on_activity()
    except tornado.iostream.StreamClosedError:
        pass
    except asyncio.TimeoutError:
        logger.debug("Tunnel relay write timeout")
    except Exception:
        logger.debug("relay_stream error", exc_info=True)


async def _write_with_timeout(stream, data):
    """Write tunnel data without allowing a blocked peer to stall forever."""
    await asyncio.wait_for(
        stream.write(data),
        timeout=TUNNEL_WRITE_TIMEOUT,
    )


def _safe_close(stream):
    """Close an iostream, ignoring errors if already closed."""
    if stream and not stream.closed():
        try:
            stream.close()
        except Exception:
            pass


# ---------- Proxy Handler ----------

class ProxyHandler(tornado.web.RequestHandler):
    SUPPORTED_METHODS = ("GET", "HEAD", "POST", "DELETE", "PATCH", "PUT", "OPTIONS", "CONNECT")

    def compute_etag(self):
        return None  # disable tornado ETag

    async def prepare(self):
        logger.debug("Prepare %s %s", self.request.method, self.request.uri)

    # ---- CORS / OPTIONS ----
    async def options(self):
        cors = self.get_argument('cors', None)
        if not cors:
            await self.http_proxy()
            return

        self.set_header('Access-Control-Allow-Credentials', 'true')
        self.set_header('Access-Control-Max-Age', '86400')
        req_headers = self.request.headers.get('Access-Control-Request-Headers')
        if req_headers:
            self.set_header('Access-Control-Allow-Headers', req_headers)
        req_method = self.request.headers.get('Access-Control-Request-Method')
        if req_method:
            self.set_header('Access-Control-Allow-Methods', req_method)
        self.set_status(204)
        await self._try_finish()

    # ---- Response Copying ----
    def _copy_response(self, response):
        """Copy an upstream HTTP response back to the client."""
        if response.error and not isinstance(response.error, tornado.httpclient.HTTPError):
            self.set_status(502)
            self.write('Bad Gateway:\n' + str(response.error))
            return

        self.set_status(response.code, response.reason)

        # Clear default Tornado headers, then copy upstream headers
        self._headers = tornado.httputil.HTTPHeaders()
        filtered_headers = _filter_headers(
            response.headers,
            _BUFFERED_RESPONSE_HEADERS,
        )
        for header, value in filtered_headers.get_all():
            self.add_header(header, value)

        if response.body:
            self.set_header('Content-Length', len(response.body))
            self.write(response.body)

    # ---- Finish Helper ----
    async def _try_finish(self):
        """Finish the request, silently ignoring errors if already finished."""
        try:
            if not self._finished:
                await self.finish()
        except Exception:
            logger.debug("_try_finish error", exc_info=True)

    async def _consume_response_stream(self, events):
        """Write streamed upstream headers and body chunks to the client."""
        header_lines = []
        headers_sent = False
        buffered_bytes = 0

        while True:
            event_type, payload = await events.get()
            if event_type == 'header':
                if isinstance(payload, bytes):
                    payload = payload.decode('latin-1')
                header_lines.append(payload)
                if payload not in ('\r\n', '\n', ''):
                    continue

                if not header_lines:
                    continue
                status_parts = header_lines[0].strip().split(None, 2)
                if len(status_parts) < 2 or not status_parts[1].isdigit():
                    raise ValueError('invalid upstream response status line')
                status_code = int(status_parts[1])
                reason = status_parts[2] if len(status_parts) > 2 else ''

                upstream_headers = tornado.httputil.HTTPHeaders()
                for line in header_lines[1:-1]:
                    name, separator, value = line.rstrip('\r\n').partition(':')
                    if separator:
                        upstream_headers.add(name.strip(), value.strip())
                header_lines = []

                if 100 <= status_code < 200:
                    continue

                content_length = upstream_headers.get('Content-Length')
                normalized_content_length = None
                if content_length is not None:
                    try:
                        length_values = [
                            value.strip()
                            for value in content_length.split(',')
                        ]
                        if not length_values or any(
                            value != length_values[0] for value in length_values
                        ):
                            raise ValueError
                        normalized_content_length = int(length_values[0])
                        if not 0 <= normalized_content_length <= MAX_RESPONSE_BODY_SIZE:
                            raise ResponseTooLarge(
                                'upstream response exceeds %d bytes'
                                % MAX_RESPONSE_BODY_SIZE
                            )
                    except ValueError:
                        raise ValueError('invalid upstream Content-Length')

                self.set_status(status_code, reason)
                self._headers = tornado.httputil.HTTPHeaders()
                filtered_headers = _filter_headers(
                    upstream_headers,
                    _STREAM_RESPONSE_BLOCKED_HEADERS,
                )
                for header, value in filtered_headers.get_all():
                    self.add_header(header, value)
                if normalized_content_length is not None:
                    self.set_header('Content-Length', str(normalized_content_length))
                headers_sent = True
                await self.flush()

            elif event_type == 'body':
                if not headers_sent:
                    raise ValueError('upstream body arrived before response headers')
                self.write(payload)
                buffered_bytes += len(payload)
                if buffered_bytes >= RELAY_BUFFER_SIZE:
                    await self.flush()
                    buffered_bytes = 0

            elif event_type == 'end':
                if not headers_sent:
                    raise ValueError('upstream response did not contain headers')
                if buffered_bytes:
                    await self.flush()
                return

    async def _stream_http_response(self, url, method, body, headers):
        """Proxy an HTTP response with a bounded in-process response buffer.

        Tornado's streaming callback is synchronous, so it cannot await a
        downstream flush for every chunk. Coalesce upstream chunks before
        enqueueing them; the total queued body is still bounded by
        MAX_RESPONSE_BODY_SIZE.
        """
        events = asyncio.Queue()
        consumer = asyncio.create_task(self._consume_response_stream(events))
        received_bytes = 0
        stream_error = None
        pending_chunk = bytearray()

        def enqueue(event_type, payload):
            events.put_nowait((event_type, payload))

        def header_callback(line):
            enqueue('header', line)

        def streaming_callback(chunk):
            nonlocal received_bytes, stream_error, pending_chunk
            received_bytes += len(chunk)
            if received_bytes > MAX_RESPONSE_BODY_SIZE:
                stream_error = ResponseTooLarge(
                    'upstream response exceeds %d bytes' % MAX_RESPONSE_BODY_SIZE
                )
                raise stream_error
            pending_chunk.extend(chunk)
            while len(pending_chunk) >= RELAY_BUFFER_SIZE:
                enqueue('body', bytes(pending_chunk[:RELAY_BUFFER_SIZE]))
                del pending_chunk[:RELAY_BUFFER_SIZE]

        fetch_error = None
        try:
            try:
                await fetch_request(
                    url,
                    method=method,
                    body=body,
                    headers=headers,
                    follow_redirects=False,
                    allow_nonstandard_methods=True,
                    decompress_response=False,
                    header_callback=header_callback,
                    streaming_callback=streaming_callback,
                )
            except Exception as e:
                # Give the consumer a chance to report a deterministic response
                # limit error before propagating an upstream connection error.
                fetch_error = e

            if stream_error is not None:
                raise stream_error
            if pending_chunk:
                enqueue('body', bytes(pending_chunk))
            if not consumer.done():
                await events.put(('end', None))
            try:
                await consumer
            except Exception as consumer_error:
                if isinstance(consumer_error, ResponseTooLarge):
                    raise
                if fetch_error is not None:
                    raise fetch_error
                raise
            if fetch_error is not None:
                raise fetch_error
        finally:
            if not consumer.done():
                consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)

    # ---- HTTP Proxy (GET/POST/PUT/DELETE/PATCH/HEAD) ----
    async def http_proxy(self):
        logger.debug('Handle %s request to %s', self.request.method, self.request.uri)
        body = self.request.body or None

        try:
            headers = _filter_headers(
                self.request.headers,
                _REQUEST_HOP_BY_HOP_HEADERS,
            )

            await self._stream_http_response(
                self.request.uri,
                self.request.method,
                body,
                headers,
            )
        except ResponseTooLarge as e:
            self.set_status(502)
            self.write('Bad Gateway:\n' + str(e))
        except tornado.httpclient.HTTPError as e:
            if hasattr(e, 'response') and e.response:
                self._copy_response(e.response)
            else:
                self.set_status(502)
                self.write('Bad Gateway:\n' + str(e))
        except Exception as e:
            logger.warning("http_proxy error for %s: %s", self.request.uri, e, exc_info=True)
            if not self._finished:
                self.set_status(502)
                self.write('Bad Gateway:\n' + str(e))
        finally:
            await self._try_finish()

    # Map all supported HTTP methods to the same handler
    get = http_proxy
    put = http_proxy
    post = http_proxy
    head = http_proxy
    patch = http_proxy
    delete = http_proxy

    # ---- CONNECT Tunnel ----
    async def _start_tunnel(self, client, upstream):
        """Bi-directional relay between *client* and *upstream* streams."""
        logger.debug('CONNECT tunnel established to %s', self.request.uri)
        try:
            await _write_with_timeout(
                client,
                b'HTTP/1.1 200 Connection established\r\n\r\n',
            )

            loop = asyncio.get_running_loop()
            last_activity = loop.time()

            def mark_activity():
                nonlocal last_activity
                last_activity = loop.time()

            tasks = {
                asyncio.create_task(relay_stream(client, upstream, mark_activity)),
                asyncio.create_task(relay_stream(upstream, client, mark_activity)),
            }
            try:
                while True:
                    remaining = TUNNEL_IDLE_TIMEOUT - (loop.time() - last_activity)
                    if remaining <= 0:
                        logger.debug("Tunnel idle timeout")
                        break
                    done, _ = await asyncio.wait(
                        tasks, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                    )
                    if done:
                        break
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except Exception:
            logger.debug("_start_tunnel error", exc_info=True)
        finally:
            _safe_close(client)
            _safe_close(upstream)

    async def _start_proxy_tunnel(self, proxy, client, upstream):
        """CONNECT through an upstream HTTP proxy."""
        uri_bytes = self.request.uri.encode('ascii')
        await _write_with_timeout(upstream, b'CONNECT %s HTTP/1.1\r\n' % uri_bytes)
        await _write_with_timeout(upstream, b'Host: %s\r\n' % uri_bytes)
        await _write_with_timeout(
            upstream,
            b'Proxy-Connection: Keep-Alive\r\n\r\n',
        )

        try:
            data = await asyncio.wait_for(
                upstream.read_until(b'\r\n\r\n'),
                timeout=TUNNEL_HANDSHAKE_TIMEOUT,
            )
        except (asyncio.TimeoutError, tornado.iostream.StreamClosedError) as e:
            logger.warning("Upstream proxy handshake failed: %s", e)
            self.set_status(504)
            self.write('Gateway Timeout: upstream proxy handshake failed')
            return

        if data:
            first_line = data.split(b'\r\n', 1)[0]
            parts = first_line.split(None, 2)
            if len(parts) >= 2 and parts[1] == b'200':
                logger.debug('Connected to upstream proxy %s', proxy)
                await self._start_tunnel(client, upstream)
                return

        self.set_status(502)
        self.write('Bad Gateway: upstream proxy refused CONNECT')

    async def connect(self):
        logger.debug('Start CONNECT to %s', self.request.uri)

        host = None
        port = None
        upstream = None
        slot_acquired = False
        try:
            # Parse host:port from CONNECT request URI
            target = self.request.uri
            if target.startswith('['):
                closing_bracket = target.find(']')
                if (
                    closing_bracket < 0
                    or target[closing_bracket + 1:closing_bracket + 2] != ':'
                ):
                    self.set_status(400)
                    self.write('Bad Request: invalid CONNECT target')
                    return
                host = target[1:closing_bracket]
                port_text = target[closing_bracket + 2:]
            else:
                host, separator, port_text = target.rpartition(':')
                if not separator or not host:
                    self.set_status(400)
                    self.write('Bad Request: invalid CONNECT target')
                    return

            try:
                port = int(port_text)
            except ValueError:
                self.set_status(400)
                self.write('Bad Request: invalid port in CONNECT target')
                return

            if not 1 <= port <= 65535:
                self.set_status(400)
                self.write('Bad Request: invalid port in CONNECT target')
                return

            slots = _get_tunnel_slots()
            try:
                await asyncio.wait_for(
                    slots.acquire(),
                    timeout=TUNNEL_SLOT_TIMEOUT,
                )
            except asyncio.TimeoutError:
                self.set_status(503)
                self.write('Service Unavailable: tunnel limit reached')
                return
            slot_acquired = True

            client = self.request.connection.stream
            tcpclient = _get_tunnel_client()

            proxy = get_proxy(self.request.uri, scheme='https')
            if proxy:
                proxy_host, proxy_port = parse_proxy(proxy)
                upstream = await tcpclient.connect(
                    proxy_host,
                    proxy_port,
                    timeout=TUNNEL_CONNECT_TIMEOUT,
                    max_buffer_size=MAX_IO_BUFFER_SIZE,
                )
                await self._start_proxy_tunnel(proxy, client, upstream)
            else:
                upstream = await tcpclient.connect(
                    host,
                    port,
                    timeout=TUNNEL_CONNECT_TIMEOUT,
                    max_buffer_size=MAX_IO_BUFFER_SIZE,
                )
                await self._start_tunnel(client, upstream)

        except asyncio.TimeoutError:
            logger.warning("CONNECT timeout to %s:%s", host, port)
            if not self._finished:
                self.set_status(504)
                self.write('Gateway Timeout')
        except tornado.iostream.StreamClosedError:
            logger.warning("Upstream CONNECT stream closed for %s:%s", host, port)
            connection = self.request.connection
            if (
                not self._finished
                and connection is not None
                and not connection.stream.closed()
            ):
                self.set_status(502)
                self.write('Bad Gateway: upstream connection closed')
        except Exception as e:
            logger.warning("CONNECT proxy error to %s:%s: %s", host, port, e)
            logger.debug("CONNECT traceback", exc_info=True)
            if not self._finished:
                self.set_status(502)
                self.write('Bad Gateway:\n' + str(e))
        finally:
            if slot_acquired:
                slots.release()
            _safe_close(upstream)
            await self._try_finish()


# ---------- Server Bootstrap ----------

def run_proxy(address="0.0.0.0", port=8888, start_ioloop=True, num_processes=1):
    """
    Run proxy on the specified address and port.

    If *start_ioloop* is True (default), the tornado IOLoop will be started
    immediately.  *num_processes* controls how many worker processes to fork
    (set to 0 to auto-detect based on CPU count).
    """
    # Python 3.14 and worker threads do not implicitly create an event loop.
    # Avoid creating one before forking in multi-process mode.
    if num_processes == 1:
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = None
        if loop is None or loop.is_closed():
            asyncio.set_event_loop(asyncio.new_event_loop())

    app = tornado.web.Application([
        (r'.*', ProxyHandler),
    ])

    server = tornado.httpserver.HTTPServer(
        app,
        idle_connection_timeout=HTTP_HEADER_TIMEOUT,
        body_timeout=HTTP_BODY_TIMEOUT,
        max_body_size=MAX_REQUEST_BODY_SIZE,
        max_buffer_size=MAX_IO_BUFFER_SIZE,
    )
    server.bind(port, address=address)
    server.start(num_processes)

    logger.info("HTTP proxy listening on %s:%d (workers=%s)", address, port, num_processes)

    if start_ioloop:
        ioloop = tornado.ioloop.IOLoop.current()
        try:
            ioloop.start()
        finally:
            server.stop()
            _close_proxy_resources()

    return server


async def shutdown_proxy(server):
    """Stop accepting connections and close proxy resources gracefully."""
    server.stop()
    await server.close_all_connections()
    _close_proxy_resources()


async def _serve(address, port):
    # Pyto runs scripts on worker threads. Bind only once asyncio is running.
    server = run_proxy(address, port, start_ioloop=False)
    try:
        await asyncio.Event().wait()
    finally:
        server.stop()
        _close_proxy_resources()


if __name__ == '__main__':
    address = "0.0.0.0"
    port = 8888

    if len(sys.argv) == 3:
        address = sys.argv[1]
        port = int(sys.argv[2])
    elif len(sys.argv) == 2:
        port = int(sys.argv[1])
    elif len(sys.argv) > 3:
        print("Usage: %s [address] [port]" % sys.argv[0], file=sys.stderr)
        sys.exit(1)

    print("Starting HTTP proxy on %s:%d" % (address, port))
    asyncio.run(_serve(address, port))
