"""The ContractSentinel broker: contracts, verification results, deployments, specs and can-i-deploy.

Use :func:`open_broker` to get either an in-process :class:`BrokerStore` on a SQLite file or a
:class:`RemoteBroker` for a server started with ``contractsentinel broker serve``. Both have the
same methods and return types.
"""

from __future__ import annotations

from .client import DEFAULT_BROKER_PATH, RemoteBroker, open_broker
from .server import create_broker_app
from .store import (
    BrokerAuthError,
    BrokerConflictError,
    BrokerError,
    BrokerInputError,
    BrokerStore,
    ContractToVerify,
    DeployDecision,
    MatrixRow,
)
from .webhooks import WebhookSender

__all__ = [
    "DEFAULT_BROKER_PATH",
    "BrokerAuthError",
    "BrokerConflictError",
    "BrokerError",
    "BrokerInputError",
    "BrokerStore",
    "ContractToVerify",
    "DeployDecision",
    "MatrixRow",
    "RemoteBroker",
    "WebhookSender",
    "create_broker_app",
    "open_broker",
]
