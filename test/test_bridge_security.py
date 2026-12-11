#!/usr/bin/env python3
"""Unit tests for OMC-surface-simulator bridge.py security and bounds."""
import asyncio
import http
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bridge  # noqa: E402


class FakeTransport:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((data, addr))


class BridgeSecurityTests(unittest.TestCase):
    def test_validate_path_accepts_safe_and_rejects_injection(self):
        self.assertEqual(bridge.validate_path('fader'), 'fader')
        self.assertEqual(bridge.validate_path('ch_meter.1-a'), 'ch_meter.1-a')
        for bad in ('', 'a/b', '../etc/passwd', 'fader\n', 'fader\x00', 'a' * 65, 'fader 1', 'fader?x=1', 123):
            with self.assertRaises(ValueError, msg=f'expected rejection for {bad!r}'):
                bridge.validate_path(bad)

    def test_reads_and_values_capped_at_4096(self):
        b = bridge.Bridge()
        b.transport = FakeTransport()
        for idx in range(bridge.MAX_KEYS + 50):
            b.read('fader', idx)
        self.assertEqual(len(b.reads), bridge.MAX_KEYS)
        # FIFO eviction: oldest 50 evicted, newest present
        self.assertNotIn(('fader', 0), b.reads)
        self.assertIn(('fader', bridge.MAX_KEYS + 49), b.reads)

        loop = asyncio.new_event_loop()
        try:
            async def feed():
                for idx in range(bridge.MAX_KEYS + 50):
                    pkt = bridge.osc_message(f'/set/fader/{idx}', 'f', 0.5)
                    b.datagram_received(pkt, ('127.0.0.1', 10032))
                # Injection path and Unicode digit index in OSC datagram are ignored
                bad_pkt = bridge.osc_message('/set/bad$path/1', 'f', 0.5)
                b.datagram_received(bad_pkt, ('127.0.0.1', 10032))
                uni_pkt = bridge.osc_message('/set/fader/²', 'f', 0.5)
                b.datagram_received(uni_pkt, ('127.0.0.1', 10032))

            loop.run_until_complete(feed())
        finally:
            loop.close()

        self.assertEqual(len(b.values), bridge.MAX_KEYS)
        self.assertEqual(len(b.pending), bridge.MAX_KEYS)
        self.assertNotIn(('fader', 0), b.values)
        self.assertIn(('fader', bridge.MAX_KEYS + 49), b.values)
        self.assertEqual(b.pending[0][1], 50)
        self.assertEqual(b.pending[-1][1], bridge.MAX_KEYS + 49)
        self.assertNotIn(('bad$path', 1), b.values)

    def test_origin_allowlist(self):
        self.assertTrue(bridge.is_allowed_origin('http://127.0.0.1', ''))
        self.assertTrue(bridge.is_allowed_origin('http://127.0.0.1:8080', ''))
        self.assertTrue(bridge.is_allowed_origin('http://localhost:3000', ''))
        self.assertTrue(bridge.is_allowed_origin('https://[::1]:8443', ''))
        self.assertFalse(bridge.is_allowed_origin('https://evil.example', ''))
        self.assertFalse(bridge.is_allowed_origin('http://127.0.0.1\n', ''))
        self.assertFalse(bridge.is_allowed_origin('http://127.0.0.1.evil.example', ''))
        self.assertFalse(bridge.is_allowed_origin('http://localhost:99999', ''))
        self.assertTrue(bridge.is_allowed_origin('https://console.lan', 'https://console.lan'))
        self.assertFalse(bridge.is_allowed_origin('http://127.0.0.1', 'https://console.lan'))

    def test_auth_token_check_and_process_request(self):
        self.assertTrue(bridge.check_auth_token({}, '/ws', ''))
        self.assertFalse(bridge.check_auth_token({}, '/ws', 's3cr3t'))
        self.assertFalse(bridge.check_auth_token({'Authorization': 'Bearer wrong'}, '/ws', 's3cr3t'))
        self.assertTrue(bridge.check_auth_token({'Authorization': 'Bearer s3cr3t'}, '/ws', 's3cr3t'))
        self.assertTrue(bridge.check_auth_token({'X-OMC-Bridge-Token': 's3cr3t'}, '/ws', 's3cr3t'))
        self.assertTrue(bridge.check_auth_token({}, '/ws?token=s3cr3t', 's3cr3t'))

        b = bridge.Bridge()
        conn = mock.Mock()
        conn.respond.side_effect = lambda status, body: (status, body)
        req_bad_origin = mock.Mock(headers={'Origin': 'https://evil.example'}, path='/ws')
        self.assertEqual(b.process_request(conn, req_bad_origin)[0], http.HTTPStatus.FORBIDDEN)

        # Duplicate Origin header via websockets Headers.get_all must reject cleanly (403), not 500
        dup_headers = mock.Mock()
        dup_headers.get_all.side_effect = lambda name: ['http://127.0.0.1', 'https://evil.example'] if name == 'Origin' else []
        req_dup = mock.Mock(headers=dup_headers, path='/ws')
        self.assertEqual(b.process_request(conn, req_dup)[0], http.HTTPStatus.FORBIDDEN)

        with mock.patch.object(bridge, 'BRIDGE_TOKEN', 'tok-xyz'):
            req_unauth = mock.Mock(headers={'Origin': 'http://127.0.0.1'}, path='/ws')
            self.assertEqual(b.process_request(conn, req_unauth)[0], http.HTTPStatus.UNAUTHORIZED)
            req_ok = mock.Mock(
                headers={'Origin': 'http://127.0.0.1', 'Authorization': 'Bearer tok-xyz'},
                path='/ws',
            )
            self.assertIsNone(b.process_request(conn, req_ok))


if __name__ == '__main__':
    unittest.main()
