import gzip
import io
import os
import threading
import unittest
import urllib.error
import urllib.request
import zlib

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from engine import http


class _Response:
    """Enough of an HTTPResponse for _read_capped: read1 hands back at most
    `step` bytes per call, the way a slow socket would."""

    def __init__(self, body, headers=None, step=64 * 1024):
        self._buffer = io.BytesIO(body)
        self.headers = headers or {}
        self._step = step

    def read1(self, size):
        return self._buffer.read(min(size, self._step))


class ClientIdentityTest(unittest.TestCase):
    def test_user_agent_carries_no_url(self):
        # feed.xyzfm.space and friends answer 403 to agents that name a URL.
        self.assertNotIn("http", http.USER_AGENT.lower())
        self.assertNotIn("github", http.USER_AGENT.lower())
        self.assertTrue(http.USER_AGENT.startswith("Omarchy-Podcast/"))

    def test_redirect_budget_covers_tracking_chains(self):
        self.assertGreaterEqual(http.MAX_REDIRECTS, 8)


class ReadCappedTest(unittest.TestCase):
    def test_plain_body(self):
        self.assertEqual(http._read_capped(_Response(b"hello"), 100), b"hello")
        self.assertEqual(http._read_capped(_Response(b"x", step=1), 100), b"x")

    def test_gzip_multi_member_all_chunk_sizes(self):
        a, b = b"A" * 6000, b"B" * 6000
        body = gzip.compress(a) + b"\x00\x00" + gzip.compress(b)
        for step in (1, 7, 100, 64 * 1024):
            for headers in ({}, {"Content-Encoding": "gzip"}):
                out = http._read_capped(_Response(body, headers, step=step), 1 << 20)
                self.assertEqual(out, a + b, "step=%d headers=%r" % (step, headers))

    def test_gzip_cap_spans_members(self):
        body = gzip.compress(b"A" * 6000) + gzip.compress(b"B" * 6000)
        with self.assertRaises(http.FetchError) as caught:
            http._read_capped(_Response(body), 7000)
        self.assertEqual(caught.exception.kind, "too-large")

    def test_gzip_trailing_garbage_and_truncation_are_errors(self):
        with self.assertRaises(http.FetchError):
            http._read_capped(_Response(gzip.compress(b"A" * 100) + b"garbage"), 1 << 20)
        with self.assertRaises(http.FetchError):
            http._read_capped(_Response(gzip.compress(b"A" * 6000)[:-10]), 1 << 20)

    def test_deflate(self):
        body = zlib.compress(b"D" * 5000)
        self.assertEqual(http._read_capped(_Response(body, {"Content-Encoding": "deflate"}, step=13), 1 << 20), b"D" * 5000)


class PrivateRedirectTest(unittest.TestCase):
    def test_literal_private_targets_are_refused(self):
        origin = "https://feeds.example.com/show.xml"
        for target in ("http://127.0.0.1:8080/feed", "http://localhost/feed",
                       "http://169.254.169.254/latest/meta-data/",
                       "http://10.0.0.5/feed", "http://192.168.1.5/feed",
                       "http://[::1]/feed", "http://0.0.0.0/feed"):
            self.assertTrue(http._private_redirect(origin, target), target)

    def test_public_targets_still_follow(self):
        self.assertFalse(http._private_redirect("https://feeds.example.com/x", "https://93.184.216.34/y"))
        # A local feed may redirect to another local address (an SSH tunnel,
        # a media server, the test harness).
        self.assertFalse(http._private_redirect("http://127.0.0.1:8080/x", "http://127.0.0.1:9090/y"))

    def test_feed_controlled_redirects_may_not_touch_loopback(self):
        # The user typed the original feed URL; the feed controls the target.
        for target in ("http://127.0.0.1:9090/y", "http://localhost/y", "http://192.168.1.5/y"):
            self.assertTrue(http._private_redirect("http://93.184.216.34/x", target, allow_local=False), target)

    def test_redirect_handler_refuses_a_private_hop(self):
        req = urllib.request.Request("https://feeds.example.com/show.xml")
        with self.assertRaises(http.FetchError) as caught:
            http._Redirects().redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/feed")
        self.assertEqual(caught.exception.kind, "bad-url")

    def test_direct_local_subscription_is_still_accepted(self):
        self.assertEqual(http.check_url("http://127.0.0.1:8080/feed.xml"),
                         "http://127.0.0.1:8080/feed.xml")
        self.assertEqual(http.check_url("https://[::1]:8080/feed.xml"),
                         "https://[::1]:8080/feed.xml")

    def test_feed_controlled_loopback_is_refused(self):
        for url in ("http://127.0.0.1:8080/art.jpg", "http://[::1]:8080/art.jpg"):
            with self.assertRaises(http.FetchError, msg=url) as caught:
                http.check_url(url, allow_local=False)
            self.assertEqual(caught.exception.kind, "bad-url")

    def test_url_is_local_separates_feed_origins(self):
        self.assertTrue(http.url_is_local("http://127.0.0.1:8080/feed.xml"))
        self.assertTrue(http.url_is_local("http://192.168.1.5/feed.xml"))
        self.assertFalse(http.url_is_local("https://93.184.216.34/feed.xml"))

    def test_literal_private_links_are_refused(self):
        for url in ("http://169.254.169.254/latest/meta-data/",
                    "http://10.0.0.5/feed", "http://192.168.1.5/feed",
                    "http://[fd00::1]/feed", "http://0.0.0.0/feed"):
            with self.assertRaises(http.FetchError, msg=url) as caught:
                http.check_url(url)
            self.assertEqual(caught.exception.kind, "bad-url")


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class FirstHopTest(unittest.TestCase):
    """The check the review asked for: feed-controlled first hops, not just
    redirects. A name is resolved and the peer is the address actually
    reached, so DNS rebinding cannot slip past a pre-flight lookup."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_user_typed_loopback_feed_is_allowed(self):
        response = http.fetch("http://127.0.0.1:%d/feed" % self.port)
        self.assertEqual(response.body, b"ok")

    def test_feed_controlled_loopback_literal_is_refused(self):
        with self.assertRaises(http.FetchError) as caught:
            http.fetch("http://127.0.0.1:%d/art.jpg" % self.port, allow_local=False)
        self.assertEqual(caught.exception.kind, "bad-url")

    def test_named_loopback_first_hop_is_resolved_and_refused(self):
        # `localhost` is not a literal private address at check_url(), so
        # this exercises the connection-time resolution rather than the
        # string check.
        with self.assertRaises(http.FetchError) as caught:
            http.fetch("http://localhost:%d/art.jpg" % self.port, allow_local=False)
        self.assertEqual(caught.exception.kind, "bad-url")


class _ProxyHandler(BaseHTTPRequestHandler):
    """Answers anything it is asked for, the way a forward proxy would, and
    remembers that it was asked."""

    def _answer(self):
        self.server.seen.append((self.command, self.path))
        self.send_response(200)
        self.send_header("Content-Length", "7")
        self.end_headers()
        self.wfile.write(b"proxied")

    do_GET = do_HEAD = do_CONNECT = _answer

    def log_message(self, *args):
        pass


class EnvironmentProxyTest(unittest.TestCase):
    """With http_proxy and friends set, urllib would connect to the proxy and
    the destination checks would judge the proxy's address, not the host a
    feed named. No fetch may go through it."""

    def setUp(self):
        self.proxy = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
        self.proxy.seen = []
        self.origin = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        for server in (self.proxy, self.origin):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 5)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        address = "http://127.0.0.1:%d" % self.proxy.server_address[1]
        names = ("http_proxy", "https_proxy", "all_proxy")
        env = {key: address for name in names for key in (name, name.upper())}
        env.update({"no_proxy": "", "NO_PROXY": ""})
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        # The setup itself is real: stock urllib does pick the proxy up.
        self.assertEqual(urllib.request.getproxies().get("http"), address)

    def _resolves_to(self, address):
        def lookup(host, port, *args, **kwargs):
            return [(2, 1, 6, "", (address, port or 0))]
        return mock.patch.object(http.socket, "getaddrinfo", lookup)

    def test_a_name_resolving_to_a_private_address_is_refused(self):
        for scheme in ("http", "https"):
            for address in ("127.0.0.1", "192.168.1.1", "169.254.169.254"):
                url = "%s://feed-controlled.example/art.jpg" % scheme
                for call in (http.fetch, http.open_stream, http.probe_headers):
                    with self.subTest(url=url, address=address, call=call.__name__), \
                            self._resolves_to(address), \
                            self.assertRaises(http.FetchError) as caught:
                        call(url, allow_local=False)
                    self.assertEqual(caught.exception.kind, "bad-url")
        self.assertEqual(self.proxy.seen, [])

    def test_allowed_fetches_connect_directly(self):
        url = "http://127.0.0.1:%d/feed" % self.origin.server_address[1]
        self.assertEqual(http.fetch(url).body, b"ok")
        with http.open_stream(url) as response:
            self.assertEqual(response.read(), b"ok")
        self.assertEqual(self.proxy.seen, [])

    def test_no_opener_carries_a_proxy_handler(self):
        for opener in (http._opener(), http._build_opener(http._NoRedirect())):
            for handler in opener.handlers:
                self.assertFalse(getattr(handler, "proxies", None))


class _RaisingOpener:
    def __init__(self, error):
        self.error = error

    def open(self, *args, **kwargs):
        raise self.error


class HttpErrorCloseTest(unittest.TestCase):
    def setUp(self):
        self.original = http._opener

    def tearDown(self):
        http._opener = self.original

    def test_fetch_closes_the_error_response(self):
        body = io.BytesIO(b"error body")
        error = urllib.error.HTTPError("http://x/feed", 500, "boom", {}, body)
        http._opener = lambda: _RaisingOpener(error)
        with self.assertRaises(http.FetchError):
            http.fetch("http://x/feed")
        self.assertTrue(body.closed)

    def test_not_modified_closes_the_error_response(self):
        body = io.BytesIO(b"")
        error = urllib.error.HTTPError("http://x/feed", 304, "Not Modified", {}, body)
        http._opener = lambda: _RaisingOpener(error)
        with self.assertRaises(http.NotModified):
            http.fetch("http://x/feed")
        self.assertTrue(body.closed)

    def test_probe_headers_closes_after_a_redirect(self):
        body = io.BytesIO(b"")
        error = urllib.error.HTTPError("http://x/model", 302, "Found", {"Location": "http://y/model"}, body)
        original = http.urllib.request.build_opener
        http.urllib.request.build_opener = lambda *args, **kwargs: _RaisingOpener(error)
        try:
            headers = http.probe_headers("http://x/model")
        finally:
            http.urllib.request.build_opener = original
        self.assertEqual(headers["Location"], "http://y/model")
        self.assertTrue(body.closed)


if __name__ == "__main__":
    unittest.main()
