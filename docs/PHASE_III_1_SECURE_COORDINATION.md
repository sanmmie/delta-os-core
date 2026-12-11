# Phase III.1 — Secure Asynchronous Coordination

## Integration model

Phase III.1 is an additive adapter around the established `DeltaOS` engine.
It does not replace `delta_net_async.py` or change the engine's existing
synchronous API. Import `PhaseIIIController` when an application needs the
hardened asynchronous boundary.

## Security controls

- Explicit consent is required as the literal boolean `True` at node start
  and for every cycle. Missing consent is denied.
- Per-node async locking serializes access to mutable DeltaOS cycle history.
- Coordination envelopes use HMAC-SHA256 authentication, recipient binding,
  timestamp freshness checks, and per-process nonce replay detection.
- Quarantined nodes cannot register or publish through the secure in-memory
  transport.
- Context payloads include a SHA-256 digest and are checked before peer context
  is registered.
- Unauthenticated envelope failures do not quarantine the claimed sender;
  the source field is not trusted until message authentication succeeds.

## Configuration

Set `DELTAOS_NODE_SHARED_SECRET` to a randomly generated secret of at least
32 bytes using the deployment secret manager. Never commit the secret or place
it in source control. Every node in a shared HMAC trust group must receive the
same secret. Rotate it through a coordinated deployment.

Example:

```python
from delta_net_async import DeltaOS
from delta_net_phase3_1 import (
    EnvelopeSigner,
    PhaseIIIController,
    SecureInMemoryTransport,
)

transport = SecureInMemoryTransport(EnvelopeSigner(secret_from_secret_manager))
engine = DeltaOS({"risk_tolerance": 0.3}, {"priority": "preservation"})
node = PhaseIIIController("heritage", engine, transport)

await node.start({"consent": True, "risk_tolerance": 0.3})
try:
    record, feedback = await node.run_cycle(
        {"market_index": 100.0},
        {"consent": True, "risk_tolerance": 0.3},
    )
finally:
    await node.stop()
```

## Important deployment boundary

`SecureInMemoryTransport` is an authenticated in-process reference
transport. It is suitable for tests, single-process deployments, and adapter
validation. It is **not** a cross-process or cross-host message broker. A
production multi-host deployment still requires a durable transport (for
example, a broker with TLS, broker-side ACLs, bounded queues, acknowledgements,
retry/dead-letter handling, and persistent replay protection).

The nonce cache in `EnvelopeSigner` is process-local. Do not treat it as
cluster-wide replay protection. For multi-process deployment, move replay
tracking to a shared, atomic store and use per-node credentials or an
asymmetric identity model instead of a single shared secret.

The context digest detects accidental or malicious payload modification only
when paired with the authenticated envelope. It is not encryption. Use TLS
and appropriate data minimization for sensitive context.

## Validation

Run:

```bash
python -m unittest discover -s tests -v
python -m compileall -q delta_net_async.py delta_net_phase3_1.py
```

Phase III.1 is an integration foundation, not a claim of production-ready
distributed consensus, durable delivery, or autonomous execution authority.
