"""Pagination and pruning tests — where the costly failures live.

The mapper tests cover one record at a time. These cover the two behaviours
that operate on the WHOLE collection, where a defect destroys data rather than
mangling one field:

  * fetch_bookmarks() paginating Linkding
  * MeiliClient.drop_missing() deleting what the fetch did not return

The 2026-08-05 review found that a truncated fetch fed straight into
drop_missing: 100 bookmarks read out of 2500 meant 2400 documents deleted, with
a cheerful log line and exit code 0. test_regression_* below pin the guards.

Runs a real HTTP server on a loopback port rather than monkey-patching urllib,
so the code under test takes its normal path.

    cd connectors && python3 -m unittest discover tests -v
"""

import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from linkding_sync import fetch_bookmarks  # noqa: E402
from meili import MeiliClient, MeiliError  # noqa: E402


class FakeServer:
    """A loopback HTTP server whose responses each test scripts."""

    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _respond(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length else b""
                outer.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "body": json.loads(raw) if raw else None,
                })
                status, payload = outer.handler_fn(self.command, self.path,
                                                   outer.requests[-1]["body"])
                body = json.dumps(payload).encode() if payload is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PATCH = _respond

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestLinkdingPagination(unittest.TestCase):
    def test_follows_next_across_pages(self):
        def handler(_method, path, _body):
            if "offset=2" in path:
                return 200, {"count": 4, "next": None,
                             "results": [{"id": 3}, {"id": 4}]}
            return 200, {"count": 4,
                         "next": f"{server.url}/api/bookmarks/?limit=2&offset=2",
                         "results": [{"id": 1}, {"id": 2}]}

        with FakeServer(handler) as server:
            got = fetch_bookmarks(server.url, "tok", page_size=2)
        self.assertEqual([b["id"] for b in got], [1, 2, 3, 4])

    def test_regression_missing_results_key_is_fatal(self):
        """A 200 with no `results` is a broken response, not end-of-pagination.

        Treating it as the end handed a short list to drop_missing, which then
        deleted everything it had not seen. Refusing to continue is the only
        safe reading.
        """
        with (
            FakeServer(lambda *_: (200, {"detail": "proxy error"})) as server,
            self.assertRaises(SystemExit) as ctx,
        ):
            fetch_bookmarks(server.url, "tok")
        self.assertIn("results", str(ctx.exception))

    def test_regression_short_fetch_is_fatal(self):
        """The API reports the total up front; a mismatch means truncation.

        This is the scenario that would have deleted 2400 of 2500 documents.
        """
        def handler(_method, _path, _body):
            # Claims 2500 exist, returns 2 and stops.
            return 200, {"count": 2500, "next": None,
                         "results": [{"id": 1}, {"id": 2}]}

        with (
            FakeServer(handler) as server,
            self.assertRaises(SystemExit) as ctx,
        ):
            fetch_bookmarks(server.url, "tok")
        message = str(ctx.exception)
        self.assertIn("2500", message)
        self.assertIn("partial", message.lower())

    def test_bad_token_names_the_fix(self):
        """An operator should not have to read the source to recover."""
        with (
            FakeServer(lambda *_: (401, {"detail": "no"})) as server,
            self.assertRaises(SystemExit) as ctx,
        ):
            fetch_bookmarks(server.url, "wrong")
        self.assertIn("Settings > Integrations", str(ctx.exception))

    def test_unreachable_host_names_the_host(self):
        # Port 1 is reserved and refuses connections.
        with self.assertRaises(SystemExit) as ctx:
            fetch_bookmarks("http://127.0.0.1:1", "tok")
        self.assertIn("127.0.0.1:1", str(ctx.exception))


class TestDropMissing(unittest.TestCase):
    def _client_over(self, stored_ids, deleted_sink):
        """A fake Meilisearch holding `stored_ids` for source 'linkding'."""
        def handler(_method, path, body):
            if path.endswith("/documents/fetch"):
                offset = body.get("offset", 0)
                limit = body.get("limit", 1000)
                page = stored_ids[offset:offset + limit]
                return 200, {"results": [{"id": i} for i in page],
                             "total": len(stored_ids)}
            if path.endswith("/documents/delete-batch"):
                deleted_sink.extend(body)
                return 202, {"taskUid": 1}
            return 200, {}
        return handler

    def test_deletes_only_what_is_gone(self):
        stored = ["linkding-1", "linkding-2", "linkding-3"]
        deleted = []
        with FakeServer(self._client_over(stored, deleted)) as server:
            client = MeiliClient(server.url, "key")
            removed = client.drop_missing("linkding", {"linkding-1", "linkding-3"})
        self.assertEqual(removed, 1)
        self.assertEqual(deleted, ["linkding-2"])

    def test_deletes_nothing_when_all_present(self):
        stored = ["linkding-1", "linkding-2"]
        deleted = []
        with FakeServer(self._client_over(stored, deleted)) as server:
            client = MeiliClient(server.url, "key")
            removed = client.drop_missing("linkding", set(stored))
        self.assertEqual(removed, 0)
        self.assertEqual(deleted, [])

    def test_paginates_beyond_one_page(self):
        """2500 documents is three fetch pages; none may be skipped."""
        stored = [f"linkding-{i}" for i in range(2500)]
        deleted = []
        with FakeServer(self._client_over(stored, deleted)) as server:
            client = MeiliClient(server.url, "key")
            # Keep only the first 10; the rest must go.
            removed = client.drop_missing("linkding", set(stored[:10]))
        self.assertEqual(removed, 2490)
        self.assertEqual(len(deleted), 2490)

    def test_scoped_to_one_source(self):
        """A connector must never be able to delete another source's documents."""
        with FakeServer(self._client_over([], [])) as server:
            client = MeiliClient(server.url, "key")
            client.drop_missing("linkding", set())
            fetches = [r for r in server.requests
                       if r["path"].endswith("/documents/fetch")]
        self.assertTrue(fetches)
        self.assertEqual(fetches[0]["body"]["filter"], 'source = "linkding"')

    def test_terminates_on_empty_index(self):
        """An empty result set must end the loop, not spin."""
        with FakeServer(self._client_over([], [])) as server:
            client = MeiliClient(server.url, "key")
            self.assertEqual(client.drop_missing("linkding", set()), 0)


class TestMeiliClient(unittest.TestCase):
    def test_push_batches_large_sets(self):
        with FakeServer(lambda *_: (202, {"taskUid": 1})) as server:
            client = MeiliClient(server.url, "key")
            client.push([{"id": f"x-{i}"} for i in range(1200)], batch_size=500)
            posts = [r for r in server.requests if r["path"].endswith("/documents")]
        self.assertEqual([len(p["body"]) for p in posts], [500, 500, 200])

    def test_error_body_is_truncated_and_carries_no_key(self):
        """Error paths must not echo the credential into the logs."""
        with FakeServer(lambda *_: (400, {"message": "x" * 2000})) as server:
            client = MeiliClient(server.url, "secret-key-value")
            with self.assertRaises(MeiliError) as ctx:
                client.push([{"id": "a"}])
        message = str(ctx.exception)
        self.assertNotIn("secret-key-value", message)
        self.assertLess(len(message), 700)

    def test_settings_are_reapplied_on_every_run(self):
        """Editing schema.py must take effect on the next sync, not by hand."""
        with FakeServer(lambda *_: (200, {})) as server:
            client = MeiliClient(server.url, "key")
            client.ensure_index()
            patches = [r for r in server.requests if r["method"] == "PATCH"]
        self.assertEqual(len(patches), 1)
        self.assertIn("filterableAttributes", patches[0]["body"])
        # The interface filters on `source`; without it every filter 400s.
        self.assertIn("source", patches[0]["body"]["filterableAttributes"])


if __name__ == "__main__":
    unittest.main()
