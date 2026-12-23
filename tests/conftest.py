"""Every test reads the committed API snapshot, never the network or a leftover cache.

The loader prefers live, then the runtime cache, then the snapshot. A server started on this
machine leaves a cache of the live API in the temp folder, and the suite then read that: green
or red depended on what ran before. Set before any test module imports ``config``.
"""

import os
import tempfile

os.environ.setdefault("JOBMOJITO_OPENAPI_URL", "http://127.0.0.1:1/unreachable")
os.environ["OPENAPI_CACHE_PATH"] = os.path.join(tempfile.mkdtemp(prefix="jobmojito-tests-"), "openapi.json")
