"""Universal login broker: one generic login path for every web target."""

from .credentials import CredentialStoreError, StoredSecret, candidate_targets, explain, resolve, resolve_all
from .engine import LoginBroker, open_authenticated

__all__ = [
    "CredentialStoreError",
    "LoginBroker",
    "StoredSecret",
    "candidate_targets",
    "explain",
    "open_authenticated",
    "resolve",
    "resolve_all",
]
