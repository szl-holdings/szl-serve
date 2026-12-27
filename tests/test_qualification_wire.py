"""Real loopback metadata-only HTTP and malformed-evidence regressions."""
from __future__ import annotations

import hashlib
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from szl_serve import qualify as qualifier


class QualificationWire(unittest.TestCase):
    def read(self, mode, body=b'{"observed":true}'):
        hits = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Connection", "close")
                if mode == "truncated":
                    self.send_header("Content-Length", str(len(body) + 10))
                elif mode == "duplicate":
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Content-Length", str(len(body) + 10))
                elif mode == "invalid":
                    self.send_header("Content-Length", "invalid")
                elif mode == "exact":
                    self.send_header("Content-Length", str(len(body)))
                elif mode in ("chunked", "incomplete_chunk", "ambiguous"):
                    self.send_header("Transfer-Encoding", "chunked")
                    if mode == "ambiguous":
                        self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    if mode in ("chunked", "incomplete_chunk", "ambiguous"):
                        self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
                        if mode != "incomplete_chunk":
                            self.wfile.write(b"0\r\n\r\n")
                    else:
                        self.wfile.write(body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    if mode not in ("duplicate", "invalid", "ambiguous"):
                        raise
                self.close_connection = True

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
            thread.start()
            try:
                return qualifier.fetch_json(f"http://127.0.0.1:{server.server_port}/metadata", 2, 65536)
            finally:
                server.shutdown()
                thread.join(2)
                self.assertEqual(hits, ["/metadata"])

    def test_incomplete_or_ambiguous_lengths_do_not_qualify(self):
        for mode in ("truncated", "duplicate", "invalid", "incomplete_chunk", "ambiguous"):
            with self.subTest(mode=mode), self.assertRaises(qualifier.QualificationReadError):
                self.read(mode)

    def test_complete_http_framing_still_qualifies_metadata_only(self):
        for mode in ("exact", "chunked", "close"):
            with self.subTest(mode=mode):
                self.assertEqual(self.read(mode).value, {"observed": True})

    def test_lone_surrogates_and_excessive_nesting_do_not_escape(self):
        for body in (b'{"label":"\\ud800"}', b'{"\\udfff":1}',
                     b'{"nested":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}"):
            with self.subTest(size=len(body)), self.assertRaises(qualifier.QualificationReadError):
                self.read("exact", body)

    def test_qualification_receipt_is_unknown_and_hashable_after_wire_failure(self):
        for mode, body in (("truncated", b'{"ok":true}'),
                           ("exact", br'{"label":"\ud800"}'),
                           ("exact", b'{"nested":' + b"[" * 100 + b"0" + b"]" * 100 + b"}")):
            def read(url, _timeout, _limit):
                if url.endswith("/api/build-info"):
                    return self.read(mode, body)
                return qualifier.Readback({}, url)
            with self.subTest(mode=mode, size=len(body)):
                receipt = qualifier.qualify("http://127.0.0.1", fetcher=read,
                                            observed_at="2026-12-27T00:00:00Z")
                self.assertEqual(receipt["state"], "UNKNOWN")
                self.assertFalse(receipt["serving_ready"])
                self.assertFalse(receipt["scope"]["inference_request"])
                claimed = receipt.pop("receipt_sha256")
                raw = json.dumps(receipt, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
                self.assertEqual(claimed, hashlib.sha256(raw).hexdigest())

    def test_valid_multilingual_json_remains_admissible(self):
        value = {"name": "λ🫀"}
        self.assertEqual(self.read("exact", json.dumps(value).encode()).value, value)

    def test_invalid_limits_are_rejected_before_transport(self):
        for timeout, limit in ((float("nan"), 1024), (True, 1024), (1, True), (1, 1.5)):
            with self.subTest(timeout=timeout, limit=limit), patch.object(qualifier, "_open_url") as opener:
                with self.assertRaises(ValueError):
                    qualifier.fetch_json("http://127.0.0.1:1/metadata", timeout, limit)
                opener.assert_not_called()

    def test_malformed_model_row_cannot_disappear_from_inventory(self):
        expected = qualifier.KHIPU_OPENAI_MODEL_ID
        for extra in (None, "extra", 3, [], {"id": None}):
            with self.subTest(extra=extra):
                payloads = {"build_info": {}, "identity": {}, "inference_contract": {},
                            "models": {"object": "list", "data": [{"id": expected}, extra]}}
                row = next(x for x in qualifier._evaluate(payloads) if x["name"] == "models.ids")
                self.assertEqual(row["state"], "DIVERGENT")


if __name__ == "__main__":
    unittest.main()
