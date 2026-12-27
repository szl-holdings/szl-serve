"""Real loopback metadata-only HTTP and malformed-evidence regressions."""
from __future__ import annotations

import hashlib
import json
import threading
import time
import random
import socketserver
import socket
import ssl
import os
import tempfile
import subprocess
import shutil
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

from szl_serve import qualify as qualifier


class QualificationWire(unittest.TestCase):
    def read(self, mode, body=b'{"observed":true}', *, timeout=2, limit=65536):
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
                elif mode in ("duplicate", "duplicate_equal"):
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Content-Length", str(len(body) if mode == "duplicate_equal" else len(body) + 10))
                elif mode in ("invalid", "comma_length"):
                    self.send_header("Content-Length", "invalid" if mode == "invalid" else f"{len(body)}, {len(body)}")
                elif mode in ("exact", "stalled"):
                    self.send_header("Content-Length", str(len(body)))
                elif mode in ("chunked", "incomplete_chunk", "ambiguous", "missing_terminal_crlf", "partial_trailer", "bad_chunk_delimiter"):
                    self.send_header("Transfer-Encoding", "chunked")
                    if mode == "ambiguous":
                        self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    if mode in ("chunked", "incomplete_chunk", "ambiguous", "missing_terminal_crlf", "partial_trailer", "bad_chunk_delimiter"):
                        self.wfile.write(f"{len(body):x}\r\n".encode() + body + (b"XX" if mode == "bad_chunk_delimiter" else b"\r\n"))
                        if mode == "missing_terminal_crlf":
                            self.wfile.write(b"0\r\n")
                        elif mode == "partial_trailer":
                            self.wfile.write(b"0\r\nX-Trailer: partial")
                        elif mode != "incomplete_chunk":
                            self.wfile.write(b"0\r\n\r\n")
                    else:
                        if mode == "stalled":
                            time.sleep(0.25)
                        self.wfile.write(body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass  # A rejected client may close before reading the body.
                self.close_connection = True

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
            thread.start()
            try:
                return qualifier.fetch_json(f"http://127.0.0.1:{server.server_port}/metadata", timeout, limit)
            finally:
                server.shutdown()
                thread.join(2)
                self.assertEqual(hits, ["/metadata"])

    def test_incomplete_or_ambiguous_lengths_do_not_qualify(self):
        for mode in ("truncated", "duplicate", "duplicate_equal", "invalid", "comma_length", "incomplete_chunk", "ambiguous"):
            with self.subTest(mode=mode), self.assertRaises(qualifier.QualificationReadError):
                self.read(mode)

    def test_complete_http_framing_still_qualifies_metadata_only(self):
        for mode in ("exact", "chunked"):
            with self.subTest(mode=mode):
                self.assertEqual(self.read(mode).value, {"observed": True})

    def test_malformed_chunk_terminators_do_not_qualify(self):
        for mode in ("missing_terminal_crlf", "partial_trailer", "bad_chunk_delimiter"):
            with self.subTest(mode=mode), self.assertRaises(qualifier.QualificationReadError):
                self.read(mode)

    def test_close_delimited_still_rejected(self):
        with self.assertRaisesRegex(qualifier.QualificationReadError, "MISSING_RESPONSE_LENGTH"):
            self.read("close")

    def test_declared_length_over_budget_and_stalled_body_fail_closed(self):
        with self.assertRaisesRegex(qualifier.QualificationReadError, "RESPONSE_TOO_LARGE"):
            self.read("exact", limit=8)
        with self.assertRaisesRegex(qualifier.QualificationReadError, "TRANSPORT_"):
            self.read("stalled", timeout=0.05)

    def test_lone_surrogates_and_excessive_nesting_do_not_escape(self):
        for body in (b'{"label":"\\ud800"}', b'{"\\udfff":1}',
                     b'{"nested":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}"):
            with self.subTest(size=len(body)), self.assertRaises(qualifier.QualificationReadError):
                self.read("exact", body)

    def test_qualification_receipt_is_unknown_and_hashable_after_wire_failure(self):
        for mode, body in (("truncated", b'{"ok":true}'),
                           ("missing_terminal_crlf", b'{"ok":true}'),
                           ("partial_trailer", b'{"ok":true}'),
                           ("bad_chunk_delimiter", b'{"ok":true}'),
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


class StrictRawWire(unittest.TestCase):
    def raw(self, body, *, headers=b"Transfer-Encoding: chunked\r\n",
            status=b"HTTP/1.1 200 OK", limit=65536, timeout=2,
            fragments=False, delay=0, tls=None, scheme="http", host="127.0.0.1"):
        wire = status + b"\r\nContent-Type: application/json\r\n" + headers + b"Connection: close\r\n\r\n" + body
        hits = []
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline(8192)
                while self.rfile.readline(8192) not in (b"\r\n", b""):
                    pass
                hits.append(line)
                try:
                    pos, rng = 0, random.Random(7)
                    while pos < len(wire):
                        n = rng.randint(1, 7) if fragments else len(wire)
                        self.request.sendall(wire[pos:pos+n])
                        pos += n
                        if delay:
                            time.sleep(delay)
                except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                    # Rejected framing or cancellation closes the synthetic client before all test bytes are sent.
                    pass

        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
            server.daemon_threads = True
            if tls:
                # The context is exclusively a synthetic server fixture.
                tls.minimum_version = ssl.TLSVersion.TLSv1_2
                server.socket = tls.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
            thread.start()
            try:
                return qualifier.fetch_json(f"{scheme}://{host}:{server.server_address[1]}/metadata", timeout, limit)
            finally:
                server.shutdown()
                thread.join(2)
                self.assertFalse(thread.is_alive())
                self.assertLessEqual(len(hits), 1)

    def test_legitimate_fragmented_chunked_and_mixed_case(self):
        value = self.raw(b'5\r\n{"ok"\r\n6\r\n:true}\r\n00\r\n\r\n',
                         headers=b"Transfer-Encoding: ChUnKeD\r\n", fragments=True)
        self.assertEqual(value.value, {"ok": True})

    def test_invalid_framing_variants(self):
        for raw in (b"1\r\n{XX0\r\n\r\n", b"1\n{\r\n0\r\n\r\n",
                    b"0\r\n", b"0\r\nX: partial", b"+1\r\n{\r\n0\r\n\r\n",
                    b" 1\r\n{\r\n0\r\n\r\n", b"1;x=y\r\n{\r\n0\r\n\r\n",
                    b"1\r\n{\r\n0\r\nX: y\r\n\r\n", b"1"*40 + b"\r\n",
                    b"FFFFFFFFFFFFFFFFFFFFFFFF\r\n"):
            with self.subTest(raw=raw), self.assertRaises(qualifier.QualificationReadError):
                self.raw(raw)

    def test_header_and_chunk_budgets(self):
        tests = ((b"0\r\n\r\n", b"Transfer-Encoding: chunked\r\nTrailer: X\r\n"),
                 (b"0\r\n\r\n", b"Transfer-Encoding: chunked\r\nContent-Length: 0\r\n"),
                 (b"0\r\n\r\n", b"Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n"),
                 (b"0\r\n\r\n", b"Transfer-Encoding: gzip, chunked\r\n"),
                 (b"0\r\n\r\n", b"Transfer-Encoding: chunked\r\nX: "+b"a"*8192+b"\r\n"),
                 (b"0\r\n\r\n", b"Transfer-Encoding: chunked\r\n"+b"X: value\r\n"*101),
                 (b"0\r\n\r\n", b"Transfer-Encoding: chunked\r\n"+(b"X: "+b"a"*8000+b"\r\n")*9),
                 (b"1\r\nx\r\n"*(qualifier.MAX_CHUNKS+1)+b"0\r\n\r\n", b"Transfer-Encoding: chunked\r\n"))
        for body, headers in tests:
            with self.subTest(size=len(body)+len(headers)), self.assertRaises(qualifier.QualificationReadError):
                self.raw(body,headers=headers)
        with self.assertRaisesRegex(qualifier.QualificationReadError,"RESPONSE_TOO_LARGE"):
            self.raw(b"100\r\n",limit=32)

    def test_encoding_and_trailer_headers_are_not_ignored(self):
        for headers in (b"Content-Length: 2\r\nContent-Encoding: gzip\r\n",
                        b"Content-Length: 2\r\nContent-Encoding: identity\r\nContent-Encoding: identity\r\n",
                        b"Content-Length: 2\r\nTrailer: X\r\n"):
            with self.subTest(headers=headers), self.assertRaises(qualifier.QualificationReadError):
                self.raw(b"{}",headers=headers)

    def test_slow_fragmented_response_has_postconnect_deadline(self):
        started=time.monotonic()
        with self.assertRaisesRegex(qualifier.QualificationReadError,"TRANSPORT_"):
            self.raw(b'2\r\n{}\r\n0\r\n\r\n',fragments=True,delay=0.015,timeout=0.12)
        self.assertLess(time.monotonic()-started, 1.5)

    def test_redirect_never_followed(self):
        with self.assertRaisesRegex(qualifier.QualificationReadError,"REDIRECT_UNSUPPORTED"):
            self.raw(b"",status=b"HTTP/1.1 302 Found",
                     headers=b"Content-Length: 0\r\nLocation: /other\r\n")

    def test_credentials_and_control_url_rejected_before_connect(self):
        for url in ("http://name:pw@127.0.0.1/metadata", "http://127.0.0.1/a\r\nInjected:x", "http://127.0.0.1:0/metadata"):
            with self.subTest(url=url), patch.object(qualifier.socket,"getaddrinfo") as connect:
                with self.assertRaises(qualifier.QualificationReadError):
                    qualifier.fetch_json(url,1,1024)
                connect.assert_not_called()

    def test_tls_floor_preserves_stricter_context_and_trust(self):
        # Model a returned context with either an unspecified floor or a
        # stronger policy. No old protocol is enabled in an actual SSLContext.
        for minimum, expected in ((ssl.TLSVersion.MINIMUM_SUPPORTED, ssl.TLSVersion.TLSv1_2),
                                  (ssl.TLSVersion.TLSv1_3, ssl.TLSVersion.TLSv1_3)):
            with self.subTest(minimum=minimum):
                context = MagicMock()
                context.minimum_version = minimum
                context.verify_mode = ssl.CERT_REQUIRED
                context.check_hostname = True
                context.wrap_socket.side_effect = OSError("synthetic handshake stop")
                raw_socket = MagicMock()
                with patch.object(qualifier.ssl, "create_default_context", return_value=context), \
                     patch.object(qualifier, "_connect_with_budget", return_value=raw_socket):
                    with self.assertRaises(OSError):
                        with qualifier._open_url(qualifier.Request("https://example.invalid/metadata"),
                                                 qualifier._ReadOperation(time.monotonic()+1)):
                            self.fail("no response expected")
                self.assertEqual(context.minimum_version, expected)
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
                self.assertTrue(context.check_hostname)
                context.wrap_socket.assert_called_once_with(raw_socket, server_hostname="example.invalid",
                                                           do_handshake_on_connect=False)
                raw_socket.sendall.assert_not_called()
        context = MagicMock()
        context.minimum_version = ssl.TLSVersion.MAXIMUM_SUPPORTED
        raw_socket = MagicMock()
        with patch.object(qualifier.ssl, "create_default_context", return_value=context), \
             patch.object(qualifier, "_connect_with_budget", return_value=raw_socket):
            with self.assertRaisesRegex(qualifier.QualificationReadError, "UNSUPPORTED_TLS_MINIMUM_POLICY"):
                with qualifier._open_url(qualifier.Request("https://example.invalid/metadata"),
                                         qualifier._ReadOperation(time.monotonic()+1)):
                    self.fail("unsupported policy must not reach transport")
        context.wrap_socket.assert_not_called()
        raw_socket.sendall.assert_not_called()

    @unittest.skipUnless(shutil.which("openssl"),"openssl required for synthetic certificate")
    def test_tls_certificate_validation_and_trusted_chunked(self):
        with tempfile.TemporaryDirectory() as d:
            cert=os.path.join(d,"cert.pem"); key=os.path.join(d,"key.pem")
            subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes",
                            "-keyout",key,"-out",cert,"-days","1","-subj","/CN=127.0.0.1",
                            "-addext","subjectAltName=IP:127.0.0.1"],check=True,
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            server=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.minimum_version = ssl.TLSVersion.TLSv1_2
            server.load_cert_chain(cert,key)
            with self.assertRaisesRegex(qualifier.QualificationReadError,"TRANSPORT_SSLCERTVERIFICATIONERROR"):
                self.raw(b'2\r\n{}\r\n0\r\n\r\n',tls=server,scheme="https")
            with patch.dict(os.environ,{"SSL_CERT_FILE":cert}):
                self.assertEqual(self.raw(b'2\r\n{}\r\n0\r\n\r\n',tls=server,scheme="https").value,{})
                with self.assertRaisesRegex(qualifier.QualificationReadError,"TRANSPORT_SSLCERTVERIFICATIONERROR"):
                    self.raw(b'2\r\n{}\r\n0\r\n\r\n',tls=server,scheme="https",host="localhost")


class CallerDeadline(unittest.TestCase):
    def test_dns_timeout_holds_slot_and_no_late_get_or_connect(self):
        blocked = threading.Event()
        entered = threading.Event()
        # Use exactly one available slot to deterministically exercise no queue.
        sem = threading.BoundedSemaphore(1)
        def dns(*args, **kwargs):
            entered.set()
            blocked.wait(3)
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 1))]
        with patch.object(qualifier, "_ACTIVE_READS", sem), \
             patch.object(qualifier.socket,"getaddrinfo",side_effect=dns) as resolver, \
             patch.object(qualifier.socket,"socket") as sock:
            try:
                start=time.monotonic()
                with self.assertRaisesRegex(qualifier.QualificationReadError,"TRANSPORT_DEADLINE_EXCEEDED"):
                    qualifier.fetch_json("http://127.0.0.1:1/metadata",0.08,1024)
                self.assertTrue(entered.is_set())
                self.assertLess(time.monotonic()-start,1.5)
                with self.assertRaisesRegex(qualifier.QualificationReadError,"TRANSPORT_CAPACITY_EXHAUSTED"):
                    qualifier.fetch_json("http://127.0.0.1:1/metadata",1,1024)
                self.assertEqual(resolver.call_count,1)
                sock.assert_not_called()
            finally:
                blocked.set()
                # Admission must be restored only after DNS returns and worker finishes.
                self.assertTrue(sem.acquire(timeout=2))
                sem.release()
            sock.assert_not_called()

    def test_default_four_slot_admission_remains_held_by_blocked_dns(self):
        # Actual configured capacity; use the real module semaphore.
        entered = threading.Event()
        unblock = threading.Event()
        lock = threading.Lock()
        calls = 0
        results = []
        def dns(*args, **kwargs):
            nonlocal calls
            with lock:
                calls += 1
                if calls == qualifier.MAX_ACTIVE_READS:
                    entered.set()
            unblock.wait(3)
            return []
        def caller():
            try:
                qualifier.fetch_json("http://127.0.0.1:1/metadata",0.25,1024)
            except qualifier.QualificationReadError as exc:
                with lock:
                    results.append(str(exc))
        with patch.object(qualifier.socket,"getaddrinfo",side_effect=dns):
            threads=[threading.Thread(target=caller) for _ in range(qualifier.MAX_ACTIVE_READS)]
            try:
                for thread in threads:thread.start()
                self.assertTrue(entered.wait(2))
                with self.assertRaisesRegex(qualifier.QualificationReadError,"TRANSPORT_CAPACITY_EXHAUSTED"):
                    qualifier.fetch_json("http://127.0.0.1:1/metadata",0.25,1024)
                for thread in threads:thread.join(2)
                self.assertEqual(results,["TRANSPORT_DEADLINE_EXCEEDED"]*qualifier.MAX_ACTIVE_READS)
                self.assertEqual(calls,qualifier.MAX_ACTIVE_READS)
                with self.assertRaisesRegex(qualifier.QualificationReadError,"TRANSPORT_CAPACITY_EXHAUSTED"):
                    qualifier.fetch_json("http://127.0.0.1:1/metadata",0.25,1024)
            finally:
                unblock.set()
                acquired=0
                try:
                    for _ in range(qualifier.MAX_ACTIVE_READS):
                        if qualifier._ACTIVE_READS.acquire(timeout=2):acquired+=1
                    self.assertEqual(acquired,qualifier.MAX_ACTIVE_READS)
                finally:
                    for _ in range(acquired): qualifier._ACTIVE_READS.release()

    def test_blocked_connect_shutdown_and_no_late_get(self):
        sem = threading.BoundedSemaphore(1)
        entered = threading.Event()
        unblock = threading.Event()
        class FakeSocket:
            def __init__(self):
                self.shutdown_called = threading.Event()
                self.send_count=0
                self.closed=threading.Event()
            def settimeout(self,_): pass
            def connect(self,_):
                entered.set()
                unblock.wait(3)
            def shutdown(self,_): self.shutdown_called.set()
            def sendall(self,_): self.send_count+=1
            def close(self): self.closed.set()
        fake=FakeSocket()
        address=[(socket.AF_INET,socket.SOCK_STREAM,0,"",("127.0.0.1",1))]
        with patch.object(qualifier,"_ACTIVE_READS",sem), \
             patch.object(qualifier.socket,"getaddrinfo",return_value=address), \
             patch.object(qualifier.socket,"socket",return_value=fake):
            try:
                with self.assertRaisesRegex(qualifier.QualificationReadError,"TRANSPORT_DEADLINE_EXCEEDED"):
                    qualifier.fetch_json("http://127.0.0.1:1/metadata",0.08,1024)
                self.assertTrue(entered.is_set())
                self.assertTrue(fake.shutdown_called.is_set())
                self.assertFalse(sem.acquire(blocking=False))
            finally:
                unblock.set()
                self.assertTrue(sem.acquire(timeout=2))
                sem.release()
            self.assertTrue(fake.closed.is_set())
            self.assertEqual(fake.send_count,0)

    def test_connect_address_fallback_shares_deadline(self):
        sem=threading.BoundedSemaphore(1)
        deadlines=[]
        class FailedSocket:
            def settimeout(self,t): deadlines.append(t)
            def connect(self,_): time.sleep(0.025);raise OSError("synthetic refused")
            def close(self): pass
            def shutdown(self,_): pass
        address=[(socket.AF_INET,socket.SOCK_STREAM,0,"",("127.0.0.1",1))]*5
        with patch.object(qualifier,"_ACTIVE_READS",sem), \
             patch.object(qualifier.socket,"getaddrinfo",return_value=address), \
             patch.object(qualifier.socket,"socket",side_effect=lambda *_:FailedSocket()):
            with self.assertRaisesRegex(qualifier.QualificationReadError,"TRANSPORT_DEADLINE_EXCEEDED"):
                qualifier.fetch_json("http://127.0.0.1:1/metadata",0.08,1024)
            self.assertTrue(sem.acquire(timeout=2)); sem.release()
        self.assertGreaterEqual(len(deadlines),2)
        self.assertTrue(all(0 < b < a <= 0.08 for a,b in zip(deadlines,deadlines[1:])))
        self.assertLess(len(deadlines),5)

    def test_stalled_tls_handshake_no_application_get(self):
        # Plain loopback accepts ClientHello but never completes TLS.
        seen=[]
        class Stall(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(1)
                try:
                    seen.append(self.request.recv(8192))
                    time.sleep(0.2)
                    data=self.request.recv(8192)
                    seen.append(data)
                except OSError:
                    # The deadline cancels the synthetic connection while this peer is waiting for bytes.
                    pass
        with socketserver.ThreadingTCPServer(("127.0.0.1",0),Stall) as server:
            server.daemon_threads=True
            thread=threading.Thread(target=lambda:server.serve_forever(poll_interval=0.01),daemon=True)
            thread.start()
            try:
                with self.assertRaisesRegex(qualifier.QualificationReadError,"TRANSPORT_DEADLINE_EXCEEDED"):
                    qualifier.fetch_json(f"https://127.0.0.1:{server.server_address[1]}/metadata",0.1,1024)
                time.sleep(0.25)
            finally:
                server.shutdown();thread.join(2)
            self.assertTrue(seen)
            self.assertNotIn(b"GET /metadata",b"".join(seen))

    def test_expired_result_cannot_turn_receipt_observed(self):
        release=threading.Event()
        sem=threading.BoundedSemaphore(1)
        def late(*args):
            release.wait(2)
            return qualifier.Readback({"observed":True},"http://127.0.0.1/metadata")
        with patch.object(qualifier,"_ACTIVE_READS",sem), patch.object(qualifier,"_fetch_json",side_effect=late):
            try:
                receipt=qualifier.qualify("http://127.0.0.1",timeout_seconds=0.05)
                self.assertEqual(receipt["state"],"UNKNOWN")
                self.assertFalse(receipt["serving_ready"])
                self.assertEqual(receipt["reads"][0]["error"],"TRANSPORT_DEADLINE_EXCEEDED")
                self.assertTrue(all(row["state"]=="UNKNOWN" for row in receipt["reads"]))
            finally:
                release.set()
                self.assertTrue(sem.acquire(timeout=2));sem.release()


if __name__ == "__main__":
    unittest.main()
