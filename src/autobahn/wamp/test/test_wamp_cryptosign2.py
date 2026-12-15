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

import hashlib
import os
import struct
import unittest

from autobahn.wamp.cryptosign import HAS_CRYPTOSIGN

if HAS_CRYPTOSIGN:
    from nacl import signing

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


if __name__ == "__main__":
    unittest.main()
