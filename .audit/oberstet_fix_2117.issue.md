Issue:    crossbario/autobahn-python#2117
Title:    WAMP-Cryptosign2: create the client nonce when connecting
URL:      https://github.com/crossbario/autobahn-python/issues/2117
State:    OPEN at freeze
Author:   @oberstet
Updated:  2026-12-26T12:48:23Z
Comments: 0
Frozen:   2026-12-26T17:02:36Z by `just new-branch`
SHA-256:  95420d925809fc465855379ed9dfe6665b0a6522afff1ef0cf5996eb61f520ae (of everything below the line)

---

The authenticator for WAMP-Cryptosign2 (`AuthCryptoSign2`) creates the client nonce in its constructor. It should do this in `on_connect()`, where it also selects the type of the channel binding, so that both belong to the connection.

- [ ] create the nonce in `on_connect()`
- [ ] test
- [ ] changelog

_Note: This issue was drafted with AI assistance (Claude Code)._


---

## Comments at freeze (0)

