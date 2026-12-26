Issue:    crossbario/autobahn-python#2127
Title:    Release autobahn 26.12.2
URL:      https://github.com/crossbario/autobahn-python/issues/2127
State:    OPEN at freeze
Author:   @oberstet
Updated:  2026-12-26T19:27:30Z
Comments: 0
Frozen:   2026-12-26T20:00:40Z by `just new-branch`
SHA-256:  65c094714fb50eba447eded78ffa43347ada7c34c4b90203bd7d8a49b25d6085 (of everything below the line)

---


## Summary

Cut the stable release **autobahn 26.12.2**, a maintenance release with fixes for the opening handshake of WebSocket and for WAMP-Cryptosign2. crossbar 26.12.2 follows and will require it.

**Precondition:** #2117 has landed, and CI on `master` is green for all workflows, including `wheels` and `wstest`.

## Release content (since 26.12.1)

- WebSocket opening handshake: the size of the HTTP header is limited to 64 KiB (#2115)
- WebSocket opening handshake: C1 control characters in the HTTP header are rejected (#2116)
- WAMP-Cryptosign2: the client nonce is created when connecting (#2117)
- Tooling pins updated (#2118)

## Finalization work (this issue)

- [ ] **Version**: `just prep-release` -> `26.12.2` in `pyproject.toml` and `src/autobahn/_version.py`
- [ ] **Changelog** (`docs/changelog.rst`): check the `26.12.2` section, add the release entry
- [ ] **Release notes** (`docs/release-notes.rst`): add the `26.12.2` section. Correct the severity of GHSA-c6c2-36h5-gwm3 in the notes of 26.12.1: the published advisory says High, not Low

No dependency floor changes.

## Maintainer steps

- [ ] Review and land the branch
- [ ] Tag `v26.12.2` on `master` and push the tag
- [ ] Approve the `pypi` environment gate
- [ ] Verify the release on PyPI in a clean venv, then `just bump-next`

---

_Note: This issue was drafted with AI assistance (Claude Code)._

---

## Comments at freeze (0)

