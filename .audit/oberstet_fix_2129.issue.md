Issue:    crossbario/autobahn-python#2129
Title:    Set the version on master back to 26.12.2.dev1
URL:      https://github.com/crossbario/autobahn-python/issues/2129
State:    OPEN at freeze
Author:   @oberstet
Updated:  2026-12-26T22:01:46Z
Comments: 0
Frozen:   2026-12-26T22:02:17Z by `just new-branch`
SHA-256:  f311b152b22613fbf159fcdf68772c91a3ca1dafdb55370360d197f545ae2b04 (of everything below the line)

---


`master` carries the bare version `26.12.2` since #2127, but 26.12.2 has not been released, and whether and when it will be is not decided yet.

Branches should always carry the next development version (`.devN`). A bare release version should only exist for the release itself.

To do:

- `pyproject.toml`: `26.12.2` -> `26.12.2.dev1`
- `src/autobahn/_version.py`: `26.12.2` -> `26.12.2.dev1`

No code or dependency changes.

_Note: This issue was drafted with AI assistance (Claude Code)._

---

## Comments at freeze (0)

