"""Regression tests for secure Phase III.1 coordination adapters."""
import unittest
from dataclasses import replace

from delta_net_async import DeltaOS
from delta_net_phase3_1 import (
    CoordinationSecurityError,
    EnvelopeSigner,
    PhaseIIIController,
    SecureInMemoryTransport,
    context_digest,
)


SECRET = "test-only-secret-with-at-least-32-bytes"


class TestEnvelopeSigner(unittest.TestCase):
    def setUp(self):
        self.signer = EnvelopeSigner(SECRET, max_clock_skew=30)

    def test_sign_and_verify(self):
        envelope = self.signer.sign("node-a", "node-b", {"value": 1}, now=100)
        self.assertTrue(self.signer.verify(envelope, "node-b", now=100))

    def test_replay_is_rejected(self):
        envelope = self.signer.sign("node-a", "node-b", {"value": 1}, now=100)
        self.signer.verify(envelope, "node-b", now=100)
        with self.assertRaisesRegex(CoordinationSecurityError, "Replayed"):
            self.signer.verify(envelope, "node-b", now=100)

    def test_tampering_is_rejected(self):
        envelope = self.signer.sign("node-a", "node-b", {"value": 1}, now=100)
        tampered = replace(envelope, payload={"value": 2})
        with self.assertRaisesRegex(CoordinationSecurityError, "authentication"):
            self.signer.verify(tampered, "node-b", now=100)

    def test_wrong_recipient_is_rejected(self):
        envelope = self.signer.sign("node-a", "node-b", {}, now=100)
        with self.assertRaisesRegex(CoordinationSecurityError, "recipient"):
            self.signer.verify(envelope, "node-c", now=100)

    def test_expired_message_is_rejected(self):
        envelope = self.signer.sign("node-a", "node-b", {}, now=100)
        with self.assertRaisesRegex(CoordinationSecurityError, "timestamp"):
            self.signer.verify(envelope, "node-b", now=200)

    def test_secret_must_be_at_least_32_bytes(self):
        with self.assertRaises(ValueError):
            EnvelopeSigner("too-short")


class TestContextDigest(unittest.TestCase):
    def test_digest_is_order_independent_for_mapping_keys(self):
        self.assertEqual(
            context_digest({"a": 1, "b": 2}),
            context_digest({"b": 2, "a": 1}),
        )


class TestSecureTransport(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.signer = EnvelopeSigner(SECRET)
        self.transport = SecureInMemoryTransport(self.signer)

    async def test_authenticated_delivery(self):
        queue_a = await self.transport.register("node-a")
        queue_b = await self.transport.register("node-b")
        self.assertEqual(await self.transport.publish("node-a", {"hello": "world"}), 1)
        message = await self.transport.receive("node-b", queue_b)
        self.assertEqual(message["from"], "node-a")
        self.assertEqual(message["msg"], {"hello": "world"})
        self.assertEqual(queue_a.qsize(), 0)

    async def test_quarantined_node_cannot_register_or_publish(self):
        await self.transport.quarantine("node-a")
        with self.assertRaises(CoordinationSecurityError):
            await self.transport.register("node-a")
        with self.assertRaises(CoordinationSecurityError):
            await self.transport.publish("node-a", {})

    async def test_invalid_signature_does_not_quarantine_spoofed_source(self):
        queue = await self.transport.register("node-b")
        forged = self.signer.sign("victim-node", "node-b", {"x": 1})
        queue.put_nowait(replace(forged, signature="0" * 64))
        with self.assertRaises(CoordinationSecurityError):
            await self.transport.receive("node-b", queue)
        self.assertFalse(self.transport.is_quarantined("victim-node"))


class TestPhaseIIIController(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = SecureInMemoryTransport(EnvelopeSigner(SECRET))
        self.system = DeltaOS(
            {"risk_tolerance": 0.3},
            {"priority": "preservation", "domains": ["heritage"]},
        )
        self.node = PhaseIIIController("heritage", self.system, self.transport)

    async def test_start_requires_explicit_consent(self):
        with self.assertRaises(PermissionError):
            await self.node.start({})
        self.assertIsNone(self.node.queue)

    async def test_cycle_requires_explicit_consent(self):
        await self.node.start({"consent": True, "risk_tolerance": 0.3})
        with self.assertRaises(PermissionError):
            await self.node.run_cycle({"market_index": 100}, {"consent": False})
        await self.node.stop()

    async def test_cycle_runs_and_stops(self):
        await self.node.start({"consent": True, "risk_tolerance": 0.3})
        record, feedback = await self.node.run_cycle(
            {"market_index": 100.0},
            {"consent": True, "risk_tolerance": 0.3},
        )
        self.assertIn("delta_info", record)
        self.assertIn("success", feedback)
        await self.node.stop()
        with self.assertRaises(RuntimeError):
            await self.node.run_cycle(
                {"market_index": 101.0}, {"consent": True}
            )


if __name__ == "__main__":
    unittest.main()
