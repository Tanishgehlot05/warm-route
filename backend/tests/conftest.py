import threading

import botocore.client

# moto is not thread-safe; real DynamoDB is. Serialise calls into the mock so
# concurrent tests exercise the transaction conditions, not moto's internals.
_lock = threading.RLock()
_orig = botocore.client.BaseClient._make_api_call


def _locked(self, *a, **kw):
    with _lock:
        return _orig(self, *a, **kw)


botocore.client.BaseClient._make_api_call = _locked
