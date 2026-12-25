"""ContractSentinel: an open-source contract testing kit.

The most used entry points, importable straight from the package::

    from contractsentinel import Contract, MockServer, ProviderVerifier, open_broker
"""

__version__ = "0.2.0"  # defined first: submodules (cli, mcp_server, broker) read it at import time

from .broker import BrokerStore, RemoteBroker, open_broker
from .contract import Contract, ContractError, lint_file, lint_text, load_contracts
from .diff import analyse
from .matchers import MISSING, Mismatch, example_of, match
from .mock_server import MockServer, create_mock_app
from .openapi import check_compatibility, contract_from_openapi, drift_check, load_spec
from .pact import export_pact, import_pact
from .recorder import RecordingProxy, record_from_har
from .verifier import ProviderVerifier, VerificationReport

__all__ = [
    "MISSING",
    "BrokerStore",
    "Contract",
    "ContractError",
    "Mismatch",
    "MockServer",
    "ProviderVerifier",
    "RecordingProxy",
    "RemoteBroker",
    "VerificationReport",
    "__version__",
    "analyse",
    "check_compatibility",
    "contract_from_openapi",
    "create_mock_app",
    "drift_check",
    "example_of",
    "export_pact",
    "import_pact",
    "lint_file",
    "lint_text",
    "load_contracts",
    "load_spec",
    "match",
    "open_broker",
    "record_from_har",
]
