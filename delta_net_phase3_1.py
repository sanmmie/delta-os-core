"""Phase III.1 secure coordination adapters for DeltaOS Core.

This module is an additive hardening layer. It does not replace the established
DeltaOS engine or change its existing public interfaces.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

from delta_net_async import DeltaOS


class CoordinationSecurityError(RuntimeError):
    """Raised when a node or message fails a coordination security check."""


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def context_digest(context: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(context)).hexdigest()


@dataclass(frozen=True)
class SignedEnvelope:
    version: int
    source: str
    recipient: str
    timestamp: float
    nonce: str
    payload: Dict[str, Any]
    signature: str

    def unsigned_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "source": self.source,
            "recipient": self.recipient,
            "timestamp": self.timestamp,
            "nonce": self.nonce,
            "payload": self.payload,
        }

    def to_dict(self) -> Dict[str, Any]:
        result = self.unsigned_dict()
        result["signature"] = self.signature
        return result


class EnvelopeSigner:
    """HMAC-SHA256 message authentication with freshness and replay checks.

    All participating nodes must receive the same high-entropy secret through
    a secret manager or environment injection. Never commit that secret.
    """

    def __init__(self, secret: str, max_clock_skew: float = 300.0):
        if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
            raise ValueError("DELTAOS_NODE_SHARED_SECRET must contain at least 32 bytes")
        if max_clock_skew <= 0:
            raise ValueError("max_clock_skew must be positive")
        self._key = secret.encode("utf-8")
        self.max_clock_skew = max_clock_skew
        self._seen_nonces: Dict[str, float] = {}

    def sign(self, source: str, recipient: str, payload: Dict[str, Any],
             now: Optional[float] = None) -> SignedEnvelope:
        if not source or not recipient or not isinstance(payload, dict):
            raise ValueError("source, recipient and object payload are required")
        timestamp = time.time() if now is None else float(now)
        body = {
            "version": 1, "source": source, "recipient": recipient,
            "timestamp": timestamp, "nonce": secrets.token_urlsafe(24),
            "payload": payload,
        }
        signature = hmac.new(self._key, canonical_json(body), hashlib.sha256).hexdigest()
        return SignedEnvelope(**body, signature=signature)

    def verify(self, envelope: SignedEnvelope, recipient: str,
               now: Optional[float] = None) -> bool:
        if not isinstance(envelope, SignedEnvelope) or envelope.version != 1:
            raise CoordinationSecurityError("Unsupported or malformed message envelope")
        if envelope.recipient != recipient:
            raise CoordinationSecurityError("Message recipient mismatch")
        current = time.time() if now is None else float(now)
        if abs(current - envelope.timestamp) > self.max_clock_skew:
            raise CoordinationSecurityError("Message timestamp outside accepted clock window")
        body = envelope.unsigned_dict()
        expected = hmac.new(self._key, canonical_json(body), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, envelope.signature):
            raise CoordinationSecurityError("Message authentication failed")
        self._prune_nonces(current)
        replay_key = f"{envelope.source}:{envelope.nonce}"
        if replay_key in self._seen_nonces:
            raise CoordinationSecurityError("Replayed message nonce")
        self._seen_nonces[replay_key] = current
        return True

    def _prune_nonces(self, now: float) -> None:
        expiry = now - self.max_clock_skew
        self._seen_nonces = {
            nonce: seen_at for nonce, seen_at in self._seen_nonces.items()
            if seen_at >= expiry
        }


class SecureInMemoryTransport:
    """Authenticated in-process transport with enforced node quarantine."""

    def __init__(self, signer: EnvelopeSigner):
        self.signer = signer
        self.subscribers: Dict[str, asyncio.Queue] = {}
        self.quarantined = set()
        self._lock = asyncio.Lock()

    async def register(self, node_id: str) -> asyncio.Queue:
        if not node_id:
            raise ValueError("node_id is required")
        async with self._lock:
            if node_id in self.quarantined:
                raise CoordinationSecurityError(f"Node {node_id} is quarantined")
            if node_id in self.subscribers:
                raise ValueError(f"Node {node_id} is already registered")
            queue = asyncio.Queue()
            self.subscribers[node_id] = queue
            return queue

    async def unregister(self, node_id: str) -> None:
        async with self._lock:
            self.subscribers.pop(node_id, None)

    async def publish(self, source_node: str, message: Dict[str, Any]) -> int:
        if source_node in self.quarantined:
            raise CoordinationSecurityError(f"Node {source_node} is quarantined")
        if source_node not in self.subscribers:
            raise CoordinationSecurityError(f"Node {source_node} is not registered")
        if not isinstance(message, dict):
            raise ValueError("message must be an object")
        async with self._lock:
            recipients = [
                (node_id, queue) for node_id, queue in self.subscribers.items()
                if node_id != source_node and node_id not in self.quarantined
            ]
            for node_id, queue in recipients:
                await queue.put(self.signer.sign(source_node, node_id, message))
        return len(recipients)

    async def receive(self, node_id: str, queue: asyncio.Queue,
                      timeout: float = 1.0) -> Optional[Dict[str, Any]]:
        try:
            envelope = await asyncio.wait_for(queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None
        # An unauthenticated envelope's claimed source is attacker-controlled.
        # Do not quarantine that claimed identity: doing so would enable spoofed
        # messages to deny service to legitimate nodes.
        self.signer.verify(envelope, recipient=node_id)
        return {
            "from": envelope.source,
            "msg": envelope.payload,
            "timestamp": envelope.timestamp,
            "nonce": envelope.nonce,
        }

    async def quarantine(self, node_id: str) -> None:
        if not node_id:
            return
        async with self._lock:
            self.quarantined.add(node_id)
            self.subscribers.pop(node_id, None)

    def is_quarantined(self, node_id: str) -> bool:
        return node_id in self.quarantined


class PhaseIIIController:
    """Safe async facade around the existing synchronous DeltaOS cycle engine.

    Consent is deliberately required as the literal boolean True. Per-node
    locking prevents concurrent cycles from racing over mutable cycle history.
    """

    def __init__(self, node_id: str, system: DeltaOS,
                 transport: SecureInMemoryTransport):
        if not node_id:
            raise ValueError("node_id is required")
        self.node_id = node_id
        self.system = system
        self.transport = transport
        self.queue: Optional[asyncio.Queue] = None
        self.running = False
        self._cycle_lock = asyncio.Lock()

    async def start(self, raw_env: Dict[str, Any]) -> None:
        if raw_env.get("consent") is not True and raw_env.get("user_consent") is not True:
            raise PermissionError("Explicit consent=True is required to start this node")
        if self.transport.is_quarantined(self.node_id):
            raise CoordinationSecurityError(f"Node {self.node_id} is quarantined")
        self.queue = await self.transport.register(self.node_id)
        self.system.init_node(self.node_id, raw_env)
        self.running = True

    async def stop(self) -> None:
        self.running = False
        await self.transport.unregister(self.node_id)
        self.queue = None

    async def run_cycle(self, input_data: Dict[str, Any],
                        raw_env: Dict[str, Any]):
        if not self.running or self.queue is None:
            raise RuntimeError("Node must be started before running a cycle")
        if self.transport.is_quarantined(self.node_id):
            raise CoordinationSecurityError(f"Node {self.node_id} is quarantined")
        if raw_env.get("consent") is not True and raw_env.get("user_consent") is not True:
            raise PermissionError("Explicit consent=True is required for every cycle")
        if not isinstance(input_data, dict) or not input_data:
            raise ValueError("input_data must be a non-empty object")
        async with self._cycle_lock:
            record, feedback = await asyncio.to_thread(
                self.system.run_cycle, input_data, raw_env, self.node_id
            )
            context = record["context"]
            message = {
                "context": context,
                "context_digest": context_digest(context),
                "delta": record["delta_info"],
                "cycle_timestamp": record["timestamp"],
            }
            await self.transport.publish(self.node_id, message)
            return record, feedback

    async def listen(self) -> None:
        if self.queue is None:
            raise RuntimeError("Node must be started before listening")
        while self.running:
            try:
                message = await self.transport.receive(self.node_id, self.queue)
            except CoordinationSecurityError:
                # Invalid peer traffic is isolated by the transport.
                continue
            if message is None:
                continue
            peer = message["from"]
            payload = message["msg"]
            context = payload.get("context")
            supplied_digest = payload.get("context_digest")
            if not isinstance(context, dict) or supplied_digest != context_digest(context):
                await self.transport.quarantine(peer)
                continue

            class PeerContext:
                @staticmethod
                def summary():
                    return context

            if not self.transport.is_quarantined(peer):
                self.system.transmission.register_node(peer, PeerContext())


def build_secure_transport_from_env() -> SecureInMemoryTransport:
    secret = os.getenv("DELTAOS_NODE_SHARED_SECRET", "")
    return SecureInMemoryTransport(EnvelopeSigner(secret))
