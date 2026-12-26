###############################################################################
#
# The MIT License (MIT)
#
# Copyright (c) typedef int GmbH
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
#
###############################################################################

import binascii
import hashlib
import os
import struct
import unittest
from unittest.mock import Mock

import txaio

if os.environ.get("USE_TWISTED", False):
    txaio.use_twisted()
else:
    txaio.use_asyncio()

from autobahn.wamp.cryptosign import HAS_CRYPTOSIGN

if HAS_CRYPTOSIGN:
    from nacl import signing

    from autobahn.wamp import types
    from autobahn.wamp.auth import (
        AuthCryptoSign2,
        AuthCryptoSign2Proxy,
        create_authenticator,
    )
    from autobahn.wamp.cryptosign import (
        CRYPTOSIGN2_LABEL_CLIENT,
        CRYPTOSIGN2_LABEL_ROUTER,
        _cryptosign2_field,
        cryptosign2_build_transcript,
        cryptosign2_digest,
        cryptosign2_sign,
        cryptosign2_verify,
    )


def _valid_transcript_kwargs(**overrides):
    """A fully-populated, valid set of transcript keyword arguments."""
    kwargs = dict(
        channel_binding="tls-exporter",
        channel_id=os.urandom(32),
        pubkey_router=os.urandom(32),
        pubkey_client=os.urandom(32),
        nonce_router=os.urandom(32),
        nonce_client=os.urandom(32),
        realm="com.example.realm1",
        authid="client1",
        authrole="frontend",
    )
    kwargs.update(overrides)
    return kwargs


@unittest.skipUnless(HAS_CRYPTOSIGN, "cryptosign (NaCl) not available")
class TestCryptosign2Encoding(unittest.TestCase):
    def test_field_encoding_length_prefix(self):
        # str -> uint16_be(len utf8) || utf8
        self.assertEqual(_cryptosign2_field("abc"), struct.pack("!H", 3) + b"abc")
        # bytes -> uint16_be(len) || bytes
        self.assertEqual(
            _cryptosign2_field(b"\x00\x01"), struct.pack("!H", 2) + b"\x00\x01"
        )
        # None -> zero-length field
        self.assertEqual(_cryptosign2_field(None), struct.pack("!H", 0))
        # the length prefix counts UTF-8 BYTES, not characters
        s = "éé"  # two chars, 4 UTF-8 bytes
        self.assertEqual(_cryptosign2_field(s), struct.pack("!H", 4) + s.encode("utf8"))

    def test_field_too_long_rejected(self):
        with self.assertRaises(ValueError):
            _cryptosign2_field(b"x" * 65536)

    def test_transcript_deterministic(self):
        kwargs = _valid_transcript_kwargs()
        t1 = cryptosign2_build_transcript(CRYPTOSIGN2_LABEL_CLIENT, **kwargs)
        t2 = cryptosign2_build_transcript(CRYPTOSIGN2_LABEL_CLIENT, **kwargs)
        self.assertEqual(t1, t2)

    def test_transcript_injective_vs_delimiter_ambiguity(self):
        # the exact case a dotted/delimiter scheme gets wrong: splitting the same
        # concatenation at a different field boundary must yield a DIFFERENT transcript
        base = _valid_transcript_kwargs()
        t_a = cryptosign2_build_transcript(
            CRYPTOSIGN2_LABEL_CLIENT, **dict(base, realm="com.example", authid="realm1")
        )
        t_b = cryptosign2_build_transcript(
            CRYPTOSIGN2_LABEL_CLIENT,
            **dict(base, realm="com.example.realm1", authid=""),
        )
        self.assertNotEqual(t_a, t_b)

    def test_label_is_field_zero(self):
        # the transcript must begin with the length-prefixed label (domain separation
        # is structural, not a bare prepended prefix)
        kwargs = _valid_transcript_kwargs()
        t = cryptosign2_build_transcript(CRYPTOSIGN2_LABEL_CLIENT, **kwargs)
        label = CRYPTOSIGN2_LABEL_CLIENT.encode("utf8")
        self.assertEqual(t[:2], struct.pack("!H", len(label)))
        self.assertEqual(t[2 : 2 + len(label)], label)

    def test_fixed_field_sizes_validated(self):
        for bad in ("pubkey_router", "pubkey_client", "nonce_router", "nonce_client"):
            with self.assertRaises(ValueError):
                cryptosign2_build_transcript(
                    CRYPTOSIGN2_LABEL_CLIENT,
                    **_valid_transcript_kwargs(**{bad: os.urandom(31)}),
                )
        with self.assertRaises(ValueError):
            cryptosign2_build_transcript(
                CRYPTOSIGN2_LABEL_CLIENT,
                **_valid_transcript_kwargs(channel_id=os.urandom(16)),
            )


@unittest.skipUnless(HAS_CRYPTOSIGN, "cryptosign (NaCl) not available")
class TestCryptosign2ChannelBinding(unittest.TestCase):
    def test_coupling_both_present_ok(self):
        cryptosign2_build_transcript(
            CRYPTOSIGN2_LABEL_CLIENT,
            **_valid_transcript_kwargs(
                channel_binding="tls-unique", channel_id=os.urandom(32)
            ),
        )

    def test_coupling_both_absent_ok(self):
        cryptosign2_build_transcript(
            CRYPTOSIGN2_LABEL_CLIENT,
            **_valid_transcript_kwargs(channel_binding=None, channel_id=None),
        )

    def test_coupling_half_null_rejected(self):
        # type present, id absent
        with self.assertRaises(ValueError):
            cryptosign2_build_transcript(
                CRYPTOSIGN2_LABEL_CLIENT,
                **_valid_transcript_kwargs(
                    channel_binding="tls-exporter", channel_id=None
                ),
            )
        # id present, type absent
        with self.assertRaises(ValueError):
            cryptosign2_build_transcript(
                CRYPTOSIGN2_LABEL_CLIENT,
                **_valid_transcript_kwargs(
                    channel_binding=None, channel_id=os.urandom(32)
                ),
            )

    def test_binding_type_is_bound(self):
        # same channel_id, different TYPE string -> different transcript (a type
        # reinterpretation / downgrade must have a cryptographic footprint)
        cid = os.urandom(32)
        base = _valid_transcript_kwargs(channel_id=cid)
        t_exp = cryptosign2_build_transcript(
            CRYPTOSIGN2_LABEL_CLIENT, **dict(base, channel_binding="tls-exporter")
        )
        t_uniq = cryptosign2_build_transcript(
            CRYPTOSIGN2_LABEL_CLIENT, **dict(base, channel_binding="tls-unique")
        )
        self.assertNotEqual(t_exp, t_uniq)


@unittest.skipUnless(HAS_CRYPTOSIGN, "cryptosign (NaCl) not available")
class TestCryptosign2SignVerify(unittest.TestCase):
    def setUp(self):
        self.sk = signing.SigningKey.generate()
        self.vk = self.sk.verify_key
        self.kwargs = _valid_transcript_kwargs(
            pubkey_client=self.vk.encode(), pubkey_router=os.urandom(32)
        )

    def test_sign_returns_detached_64(self):
        sig = cryptosign2_sign(self.sk, CRYPTOSIGN2_LABEL_CLIENT, **self.kwargs)
        self.assertIsInstance(sig, bytes)
        self.assertEqual(len(sig), 64)

    def test_sign_equals_plain_ed25519_over_sha256(self):
        # pin the construction: plain Ed25519 over SHA256(T), NOT Ed25519ph
        t = cryptosign2_build_transcript(CRYPTOSIGN2_LABEL_CLIENT, **self.kwargs)
        digest = hashlib.sha256(t).digest()
        self.assertEqual(
            cryptosign2_sign(self.sk, CRYPTOSIGN2_LABEL_CLIENT, **self.kwargs),
            self.sk.sign(digest).signature,
        )
        self.assertEqual(
            cryptosign2_digest(CRYPTOSIGN2_LABEL_CLIENT, **self.kwargs), digest
        )

    def test_roundtrip_ok(self):
        sig = cryptosign2_sign(self.sk, CRYPTOSIGN2_LABEL_CLIENT, **self.kwargs)
        self.assertTrue(
            cryptosign2_verify(self.vk, sig, CRYPTOSIGN2_LABEL_CLIENT, **self.kwargs)
        )

    def test_tampered_field_fails(self):
        sig = cryptosign2_sign(self.sk, CRYPTOSIGN2_LABEL_CLIENT, **self.kwargs)
        tampered = dict(self.kwargs, nonce_router=os.urandom(32))
        self.assertFalse(
            cryptosign2_verify(self.vk, sig, CRYPTOSIGN2_LABEL_CLIENT, **tampered)
        )

    def test_reflection_rejected(self):
        # a signature made under the CLIENT label must NOT verify under the ROUTER
        # label over the same fields (domain separation defeats reflection)
        sig = cryptosign2_sign(self.sk, CRYPTOSIGN2_LABEL_CLIENT, **self.kwargs)
        self.assertFalse(
            cryptosign2_verify(self.vk, sig, CRYPTOSIGN2_LABEL_ROUTER, **self.kwargs)
        )

    def test_wrong_signature_length_false(self):
        self.assertFalse(
            cryptosign2_verify(
                self.vk, b"\x00" * 63, CRYPTOSIGN2_LABEL_CLIENT, **self.kwargs
            )
        )

    def test_wrong_key_fails(self):
        sig = cryptosign2_sign(self.sk, CRYPTOSIGN2_LABEL_CLIENT, **self.kwargs)
        other = signing.SigningKey.generate().verify_key
        self.assertFalse(
            cryptosign2_verify(other, sig, CRYPTOSIGN2_LABEL_CLIENT, **self.kwargs)
        )

    def test_client_nonce_distinguishes(self):
        # mandatory client nonce (D5): a different n_c yields a different digest, so a
        # router proof harvested with a chosen n_c cannot be replayed to a victim whose
        # fresh n_c differs
        d1 = cryptosign2_digest(CRYPTOSIGN2_LABEL_ROUTER, **self.kwargs)
        d2 = cryptosign2_digest(
            CRYPTOSIGN2_LABEL_ROUTER, **dict(self.kwargs, nonce_client=os.urandom(32))
        )
        self.assertNotEqual(d1, d2)


@unittest.skipUnless(HAS_CRYPTOSIGN, "cryptosign (NaCl) not available")
class TestAuthCryptoSign2(unittest.TestCase):
    """
    End-to-end tests for the client-side ``AuthCryptoSign2`` authenticator against
    a simulated router: the router produces its proof over the router-labeled
    transcript, the client verifies it and returns its own signature, and the
    router verifies that over the client-labeled transcript.
    """

    def setUp(self):
        self.client_sk = signing.SigningKey.generate()
        self.privkey_hex = binascii.b2a_hex(self.client_sk.encode()).decode("ascii")
        self.pk_client = self.client_sk.verify_key.encode()

        self.router_sk = signing.SigningKey.generate()
        self.pk_router = self.router_sk.verify_key.encode()

        # fake TLS channel id used for tls-exporter channel binding
        self.channel_id = os.urandom(32)
        self.transport_details = types.TransportDetails(
            channel_id={"tls-exporter": self.channel_id}
        )
        self._nonce_router = None

    def _session(self):
        session = Mock()
        session._transport.transport_details = self.transport_details
        return session

    def _transcript(self, authenticator, channel_binding, channel_id):
        # the transcript BOTH parties compute (requested-identity binds unused/None)
        return dict(
            channel_binding=channel_binding,
            channel_id=channel_id,
            pubkey_router=self.pk_router,
            pubkey_client=self.pk_client,
            nonce_router=self._nonce_router,
            nonce_client=binascii.a2b_hex(authenticator.authextra["nonce"]),
            authmethod="cryptosign2",
        )

    def _challenge(
        self,
        authenticator,
        channel_binding="tls-exporter",
        method="cryptosign2",
        tamper=False,
        router_label=CRYPTOSIGN2_LABEL_ROUTER,
    ):
        channel_id = self.channel_id if channel_binding else None
        self._nonce_router = os.urandom(32)
        transcript = self._transcript(authenticator, channel_binding, channel_id)
        sig_r = cryptosign2_sign(self.router_sk, router_label, **transcript)
        if tamper:
            sig_r = bytes([sig_r[0] ^ 0x01]) + sig_r[1:]
        extra = dict(
            nonce=binascii.b2a_hex(self._nonce_router).decode("ascii"),
            pubkey=binascii.b2a_hex(self.pk_router).decode("ascii"),
            signature=binascii.b2a_hex(sig_r).decode("ascii"),
        )
        if channel_binding:
            extra["channel_binding"] = channel_binding
        return types.Challenge(method, extra)

    def _await(self, future):
        # drive the signing future to completion on either backend and return its
        # result (asyncio schedules done-callbacks via call_soon, so a bare
        # add_callbacks would not have run yet when read synchronously)
        import asyncio

        if isinstance(future, asyncio.Future):
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
            return loop.run_until_complete(future)
        # a Twisted Deferred fires synchronously
        box = {}
        txaio.add_callbacks(
            future,
            lambda r: box.__setitem__("result", r),
            lambda e: box.__setitem__("error", e),
        )
        if "error" in box:
            raise box["error"]
        return box["result"]

    def test_authextra_has_mandatory_nonce_and_pubkey(self):
        auth = create_authenticator("cryptosign2", privkey=self.privkey_hex)
        extra = auth.authextra
        self.assertIn("pubkey", extra)
        self.assertIn("nonce", extra)
        # n_c is a 32-byte random value, hex-encoded = 64 hex chars
        self.assertEqual(len(binascii.a2b_hex(extra["nonce"])), 32)

    def test_create_authenticator_returns_cryptosign2(self):
        self.assertIsInstance(
            create_authenticator("cryptosign2", privkey=self.privkey_hex),
            AuthCryptoSign2,
        )
        self.assertIsInstance(
            create_authenticator("cryptosign2-proxy", privkey=self.privkey_hex),
            AuthCryptoSign2Proxy,
        )

    def test_privkey_required(self):
        self.assertRaises(ValueError, create_authenticator, "cryptosign2")

    def test_pubkey_mismatch_rejected(self):
        other = binascii.b2a_hex(signing.SigningKey.generate().verify_key.encode())
        self.assertRaises(
            ValueError,
            create_authenticator,
            "cryptosign2",
            privkey=self.privkey_hex,
            authextra={"pubkey": other.decode("ascii")},
        )

    def test_valid_handshake_with_binding(self):
        auth = create_authenticator(
            "cryptosign2",
            authid="client1",
            authextra={"channel_binding": "tls-exporter"},
            privkey=self.privkey_hex,
        )
        challenge = self._challenge(auth, channel_binding="tls-exporter")
        sig_c = binascii.a2b_hex(
            self._await(auth.on_challenge(self._session(), challenge))
        )
        self.assertEqual(len(sig_c), 64)
        # the router verifies the client signature over the CLIENT-labeled transcript
        transcript = self._transcript(auth, "tls-exporter", self.channel_id)
        self.assertTrue(
            cryptosign2_verify(
                self.client_sk.verify_key,
                sig_c,
                CRYPTOSIGN2_LABEL_CLIENT,
                **transcript,
            )
        )

    def test_valid_handshake_without_binding(self):
        auth = create_authenticator("cryptosign2", privkey=self.privkey_hex)
        challenge = self._challenge(auth, channel_binding=None)
        sig_c = binascii.a2b_hex(
            self._await(auth.on_challenge(self._session(), challenge))
        )
        transcript = self._transcript(auth, None, None)
        self.assertTrue(
            cryptosign2_verify(
                self.client_sk.verify_key,
                sig_c,
                CRYPTOSIGN2_LABEL_CLIENT,
                **transcript,
            )
        )

    def test_tampered_router_proof_aborts(self):
        auth = create_authenticator(
            "cryptosign2",
            authextra={"channel_binding": "tls-exporter"},
            privkey=self.privkey_hex,
        )
        challenge = self._challenge(auth, tamper=True)
        self.assertRaises(RuntimeError, auth.on_challenge, self._session(), challenge)

    def test_reflected_router_proof_aborts(self):
        # a router proof made under the CLIENT label must not satisfy the client's
        # ROUTER-label verification (domain separation / reflection resistance)
        auth = create_authenticator(
            "cryptosign2",
            authextra={"channel_binding": "tls-exporter"},
            privkey=self.privkey_hex,
        )
        challenge = self._challenge(auth, router_label=CRYPTOSIGN2_LABEL_CLIENT)
        self.assertRaises(RuntimeError, auth.on_challenge, self._session(), challenge)

    def test_trustroot_pin_match(self):
        auth = create_authenticator(
            "cryptosign2",
            authextra={"channel_binding": "tls-exporter"},
            privkey=self.privkey_hex,
            trustroot=binascii.b2a_hex(self.pk_router).decode("ascii"),
        )
        challenge = self._challenge(auth)
        sig_c = binascii.a2b_hex(
            self._await(auth.on_challenge(self._session(), challenge))
        )
        self.assertEqual(len(sig_c), 64)

    def test_trustroot_pin_mismatch_aborts(self):
        other = binascii.b2a_hex(
            signing.SigningKey.generate().verify_key.encode()
        ).decode("ascii")
        auth = create_authenticator(
            "cryptosign2",
            authextra={"channel_binding": "tls-exporter"},
            privkey=self.privkey_hex,
            trustroot=other,
        )
        challenge = self._challenge(auth)
        self.assertRaises(RuntimeError, auth.on_challenge, self._session(), challenge)

    def test_fresh_nonce_for_each_connection(self):
        # an authenticator which is used again after a reconnect must not accept the
        # CHALLENGE of an earlier connection
        auth = create_authenticator("cryptosign2", privkey=self.privkey_hex)
        auth.on_connect(self._session())
        nonce = auth.authextra["nonce"]
        challenge = self._challenge(auth, channel_binding=None)
        self._await(auth.on_challenge(self._session(), challenge))

        auth.on_connect(self._session())
        self.assertNotEqual(auth.authextra["nonce"], nonce)
        self.assertRaises(RuntimeError, auth.on_challenge, self._session(), challenge)

    def test_channel_binding_type_mismatch_aborts(self):
        # client requested tls-exporter, router confirms none -> downgrade seam -> ABORT
        auth = create_authenticator(
            "cryptosign2",
            authextra={"channel_binding": "tls-exporter"},
            privkey=self.privkey_hex,
        )
        challenge = self._challenge(auth, channel_binding=None)
        self.assertRaises(RuntimeError, auth.on_challenge, self._session(), challenge)

    def test_missing_challenge_field_aborts(self):
        auth = create_authenticator("cryptosign2", privkey=self.privkey_hex)
        challenge = self._challenge(auth, channel_binding=None)
        del challenge.extra["signature"]
        self.assertRaises(RuntimeError, auth.on_challenge, self._session(), challenge)


if __name__ == "__main__":
    unittest.main()
