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
RELAY_BUFFER_SIZE = 128 * 1024      # 128 KB per read for tunnel relay
HTTP_REQUEST_TIMEOUT = 120          # seconds for outbound HTTP requests
HTTP_CONNECT_TIMEOUT = 30           # seconds for outbound TCP connect
TUNNEL_CONNECT_TIMEOUT = 30         # seconds for CONNECT tunnel TCP connect
TUNNEL_HANDSHAKE_TIMEOUT = 15       # seconds for upstream proxy CONNECT handshake
MAX_HTTP_CLIENTS = 64               # max concurrent outbound HTTP requests

_http_client = None
_http_client_loop = None
_http_client_uses_proxy = None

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

__all__ = ['ProxyHandler', 'run_proxy']


# ---------- Upstream Proxy Helpers ----------

def get_proxy(url, scheme=None):
    """Return upstream proxy URL from environment, or None."""
    url_parsed = urlparse(url, scheme='http')
    proxy_key = '%s_proxy' % (scheme or url_parsed.scheme)
    return os.environ.get(proxy_key)


def parse_proxy(proxy):
    """Parse proxy URL string to (host, port) tuple."""
    proxy_parsed = urlparse(proxy, scheme='http')
    return proxy_parsed.hostname, proxy_parsed.port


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
    return await client.fetch(url, raise_error=False, **kwargs)


# ---------- Tunnel Relay ----------

async def relay_stream(reader, writer):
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
            await writer.write(data)
    except tornado.iostream.StreamClosedError:
        pass
    except Exception:
        logger.debug("relay_stream error", exc_info=True)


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
        _hop_by_hop = frozenset((
            'Content-Length', 'Transfer-Encoding', 'Content-Encoding',
            'Connection', 'Keep-Alive', 'Proxy-Authenticate',
            'Proxy-Authorization', 'TE', 'Trailer', 'Upgrade',
        ))
        for header, v in response.headers.get_all():
            if header not in _hop_by_hop:
                self.add_header(header, v)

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

    # ---- HTTP Proxy (GET/POST/PUT/DELETE/PATCH/HEAD) ----
    async def http_proxy(self):
        logger.debug('Handle %s request to %s', self.request.method, self.request.uri)
        body = self.request.body or None

        try:
            # Remove hop-by-hop proxy header
            self.request.headers.pop('Proxy-Connection', None)

            resp = await fetch_request(
                self.request.uri,
                method=self.request.method,
                body=body,
                headers=self.request.headers,
                follow_redirects=False,
                allow_nonstandard_methods=True,
            )
            self._copy_response(resp)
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
            await client.write(b'HTTP/1.1 200 Connection established\r\n\r\n')
            await asyncio.gather(
                relay_stream(client, upstream),
                relay_stream(upstream, client),
            )
        except Exception:
            logger.debug("_start_tunnel error", exc_info=True)
        finally:
            _safe_close(client)
            _safe_close(upstream)

    async def _start_proxy_tunnel(self, proxy, client, upstream):
        """CONNECT through an upstream HTTP proxy."""
        uri_bytes = self.request.uri.encode('ascii')
        await upstream.write(b'CONNECT %s HTTP/1.1\r\n' % uri_bytes)
        await upstream.write(b'Host: %s\r\n' % uri_bytes)
        await upstream.write(b'Proxy-Connection: Keep-Alive\r\n\r\n')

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
        try:
            # Parse host:port from CONNECT request URI
            parts = self.request.uri.rsplit(':', 1)
            if len(parts) != 2:
                self.set_status(400)
                self.write('Bad Request: invalid CONNECT target')
                return
            host = parts[0]
            try:
                port = int(parts[1])
            except ValueError:
                self.set_status(400)
                self.write('Bad Request: invalid port in CONNECT target')
                return

            client = self.request.connection.stream

            resolver = tornado.netutil.Resolver()
            tcpclient = tornado.tcpclient.TCPClient(
                resolver=tornado.netutil.OverrideResolver(resolver, mapping=hostname_mapping)
            )

            proxy = get_proxy(self.request.uri, scheme='https')
            if proxy:
                proxy_host, proxy_port = parse_proxy(proxy)
                upstream = await asyncio.wait_for(
                    tcpclient.connect(proxy_host, proxy_port),
                    timeout=TUNNEL_CONNECT_TIMEOUT,
                )
                await self._start_proxy_tunnel(proxy, client, upstream)
            else:
                upstream = await asyncio.wait_for(
                    tcpclient.connect(host, port),
                    timeout=TUNNEL_CONNECT_TIMEOUT,
                )
                await self._start_tunnel(client, upstream)

        except asyncio.TimeoutError:
            logger.warning("CONNECT timeout to %s:%s", host, port)
            if not self._finished:
                self.set_status(504)
                self.write('Gateway Timeout')
        except tornado.iostream.StreamClosedError:
            logger.debug("Stream closed during CONNECT to %s:%s", host, port)
        except Exception as e:
            logger.warning("CONNECT proxy error to %s:%s: %s", host, port, e)
            logger.debug("CONNECT traceback", exc_info=True)
            if not self._finished:
                self.set_status(502)
                self.write('Bad Gateway:\n' + str(e))
        finally:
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
    app = tornado.web.Application([
        (r'.*', ProxyHandler),
    ])

    server = tornado.httpserver.HTTPServer(app, idle_connection_timeout=300)
    server.bind(port, address=address)
    server.start(num_processes)

    logger.info("HTTP proxy listening on %s:%d (workers=%s)", address, port, num_processes)

    if start_ioloop:
        ioloop = tornado.ioloop.IOLoop.current()
        ioloop.start()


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
    run_proxy(address, port)
