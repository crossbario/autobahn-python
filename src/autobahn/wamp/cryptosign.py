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
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.
#
###############################################################################

# PEP 563/649: defer annotation evaluation so string forward-references combined
# with ``| None`` (e.g. ``"ISecurityModule" | None``) are never evaluated at
# class-definition time. Without this, such an annotation raises
# ``TypeError: unsupported operand type(s) for |: 'str' and 'NoneType'`` on
# CPython < 3.14 (where annotations are evaluated eagerly). See #1878.
from __future__ import annotations

import binascii
import hashlib
import os
import struct
from binascii import a2b_hex, b2a_hex
from typing import Any
from collections.abc import Callable

import txaio

from autobahn import util
from autobahn.util import parse_keyfile
from autobahn.wamp.interfaces import ICryptosignKey, ISecurityModule
from autobahn.wamp.message import _URI_PAT_REALM_NAME_ETH
from autobahn.wamp.mnemonic import mnemonic_to_private_key
from autobahn.wamp.types import Challenge

__all__ = [
    "HAS_CRYPTOSIGN",
]

try:
    # try to import everything we need for WAMP-cryptosign
    from nacl import bindings, encoding, signing
    from nacl.exceptions import BadSignatureError
    from nacl.signing import SignedMessage
except ImportError:
    HAS_CRYPTOSIGN = False
else:
    HAS_CRYPTOSIGN = True
    __all__.append("CryptosignKey")
    __all__.extend(
        [
            "CRYPTOSIGN2_LABEL_CLIENT",
            "CRYPTOSIGN2_LABEL_ROUTER",
            "cryptosign2_build_transcript",
            "cryptosign2_digest",
            "cryptosign2_sign",
            "cryptosign2_verify",
        ]
    )


def _unpack(keydata):
    """
    Unpack a SSH agent key blob into parts.

    See: http://blog.oddbit.com/2011/05/08/converting-openssh-public-keys/
    """
    parts = []
    while keydata:
        # read the length of the data
        dlen = struct.unpack(">I", keydata[:4])[0]

        # read in <length> bytes
        data, keydata = keydata[4 : dlen + 4], keydata[4 + dlen :]
        parts.append(data)
    return parts


def _pack(keyparts):
    """
    Pack parts into a SSH key blob.
    """
    parts = []
    for part in keyparts:
        parts.append(struct.pack(">I", len(part)))
        parts.append(part)
    return b"".join(parts)


def _read_ssh_ed25519_pubkey(keydata):
    """
    Parse an OpenSSH Ed25519 public key from a string into a raw public key.

    Example input:

        ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJukDU5fqXv/yVhSirsDWsUFyOodZyCSLxyitPPzWJW9 oberstet@office-corei7

    :param keydata: The OpenSSH Ed25519 public key data to parse.
    :type keydata: str

    :returns: pair of raw public key (32 bytes) and comment
    :rtype: tuple
    """
    if type(keydata) != str:
        raise Exception(f"invalid type {type(keydata)} for keydata")

    parts = keydata.strip().split()
    if len(parts) != 3:
        raise Exception("invalid SSH Ed25519 public key")
    algo, keydata, comment = parts

    if algo != "ssh-ed25519":
        raise Exception(f"not a Ed25519 SSH public key (but {algo})")

    blob = binascii.a2b_base64(keydata)

    try:
        key = _unpack(blob)[1]
    except Exception as e:
        raise Exception(f"could not parse key ({e})")

    if len(key) != 32:
        raise Exception(
            f"invalid length {len(key)} for embedded raw key (must be 32 bytes)"
        )

    return key, comment


class _SSHPacketReader:
    """
    Read OpenSSH packet format which is used for key material.
    """

    def __init__(self, packet):
        self._packet = packet
        self._idx = 0
        self._len = len(packet)

    def get_remaining_payload(self):
        return self._packet[self._idx :]

    def get_bytes(self, size):
        if self._idx + size > self._len:
            raise Exception("incomplete packet")

        value = self._packet[self._idx : self._idx + size]
        self._idx += size
        return value

    def get_uint32(self):
        return struct.unpack(">I", self.get_bytes(4))[0]

    def get_string(self):
        return self.get_bytes(self.get_uint32())


def _makepad(size: int) -> bytes:
    assert 0 <= size < 255
    return b"".join(x.to_bytes(1, byteorder="big") for x in range(1, size + 1))


def _read_ssh_ed25519_privkey(keydata):
    """
    Parse an OpenSSH Ed25519 private key from a string into a raw private key.

    Example input:

        -----BEGIN OPENSSH PRIVATE KEY-----
        b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW
        QyNTUxOQAAACCbpA1OX6l7/8lYUoq7A1rFBcjqHWcgki8corTz81iVvQAAAKDWjZ0Y1o2d
        GAAAAAtzc2gtZWQyNTUxOQAAACCbpA1OX6l7/8lYUoq7A1rFBcjqHWcgki8corTz81iVvQ
        AAAEArodzIMjH9MOBz0X+HDvL06rEJOMYFhzGQ5zXPM7b7fZukDU5fqXv/yVhSirsDWsUF
        yOodZyCSLxyitPPzWJW9AAAAFm9iZXJzdGV0QG9mZmljZS1jb3JlaTcBAgMEBQYH
        -----END OPENSSH PRIVATE KEY-----


    :param keydata: The OpenSSH Ed25519 private key data to parse.
    :type keydata: str

    :returns: pair of raw private key (32 bytes) and comment
    :rtype: tuple
    """

    # Some pointers:
    # https://github.com/ronf/asyncssh/blob/master/asyncssh/public_key.py
    # https://github.com/ronf/asyncssh/blob/master/asyncssh/ed25519.py
    # crypto_sign_ed25519_sk_to_seed
    # https://github.com/jedisct1/libsodium/blob/master/src/libsodium/crypto_sign/ed25519/sign_ed25519_api.c#L27
    # https://tools.ietf.org/html/draft-bjh21-ssh-ed25519-02
    # http://blog.oddbit.com/2011/05/08/converting-openssh-public-keys/

    SSH_BEGIN = "-----BEGIN OPENSSH PRIVATE KEY-----"
    SSH_END = "-----END OPENSSH PRIVATE KEY-----"
    OPENSSH_KEY_V1 = b"openssh-key-v1\0"

    if not (keydata.startswith(SSH_BEGIN) and keydata.endswith(SSH_END)):
        raise Exception(
            "invalid OpenSSH private key (does not start/end with OPENSSH preamble)"
        )

    ssh_end = keydata.find(SSH_END)
    keydata = keydata[len(SSH_BEGIN) : ssh_end]
    keydata = "".join(x.strip() for x in keydata.split())
    blob = binascii.a2b_base64(keydata)

    blob = blob[len(OPENSSH_KEY_V1) :]
    packet = _SSHPacketReader(blob)

    cipher_name = packet.get_string()
    kdf = packet.get_string()
    packet.get_string()  # kdf_data
    nkeys = packet.get_uint32()
    packet.get_string()  # public_key
    key_data = packet.get_string()
    mac = packet.get_remaining_payload()

    block_size = 8

    if cipher_name != b"none":
        raise Exception(
            "encrypted private keys not supported (please remove the passphrase from your private key or use SSH agent)"
        )

    if kdf != b"none":
        raise Exception("passphrase encrypted private keys not supported")

    if nkeys != 1:
        raise Exception(
            f"multiple private keys in a key file not supported (found {nkeys} keys)"
        )

    if mac:
        raise Exception("invalid OpenSSH private key (found remaining payload for mac)")

    packet = _SSHPacketReader(key_data)

    packet.get_uint32()  # check1
    packet.get_uint32()  # check2

    alg = packet.get_string()

    if alg != b"ssh-ed25519":
        raise Exception(
            'invalid key type: we only support Ed25519 (found "{}")'.format(
                alg.decode("ascii")
            )
        )

    vk = packet.get_string()
    sk = packet.get_string()

    if len(vk) != bindings.crypto_sign_PUBLICKEYBYTES:
        raise Exception("invalid public key length")

    if len(sk) != bindings.crypto_sign_SECRETKEYBYTES:
        raise Exception("invalid public key length")

    comment = packet.get_string()  # comment
    pad = packet.get_remaining_payload()

    if len(pad) and (len(pad) >= block_size or pad != _makepad(len(pad))):
        raise Exception(
            f"invalid OpenSSH private key (padlen={len(pad)}, actual_pad={pad}, expected_pad={_makepad(len(pad))})"
        )

    # secret key (64 octets) = 32 octets seed || 32 octets secret key derived of seed
    seed = sk[: bindings.crypto_sign_SEEDBYTES]

    comment = comment.decode("ascii")

    return seed, comment


def _read_signify_ed25519_signature(signature_file):
    """
    Read a Ed25519 signature file created with OpenBSD signify.

    http://man.openbsd.org/OpenBSD-current/man1/signify.1
    """
    with open(signature_file, encoding="utf8") as f:
        # signature file format: 2nd line is base64 of 'Ed' || 8 random octets || 64 octets Ed25519 signature
        sig = binascii.a2b_base64(f.read().splitlines()[1])[10:]
        if len(sig) != 64:
            raise Exception(
                f"bogus Ed25519 signature: raw signature length was {len(sig)}, but expected 64"
            )
        return sig


def _read_signify_ed25519_pubkey(pubkey_file):
    """
    Read a public key from a Ed25519 key pair created with OpenBSD signify.

    http://man.openbsd.org/OpenBSD-current/man1/signify.1
    """
    with open(pubkey_file, encoding="utf8") as f:
        # signature file format: 2nd line is base64 of 'Ed' || 8 random octets || 32 octets Ed25519 public key
        pubkey = binascii.a2b_base64(f.read().splitlines()[1])[10:]
        if len(pubkey) != 32:
            raise Exception(
                f"bogus Ed25519 public key: raw key length was {len(pubkey)}, but expected 32"
            )
        return pubkey


def _qrcode_from_signify_ed25519_pubkey(pubkey_file, mode="text"):
    """

    Usage:

    1. Get the OpenBSD 5.7 release public key from here

        http://cvsweb.openbsd.org/cgi-bin/cvsweb/src/etc/signify/Attic/openbsd-57-base.pub?rev=1.1

    2. Generate QR Code and print to terminal

        print(cryptosign._qrcode_from_signify_ed25519_pubkey('openbsd-57-base.pub'))

    3. Compare to (scroll down) QR code here

        https://www.openbsd.org/papers/bsdcan-signify.html
    """
    assert mode in ["text", "svg"]

    import qrcode

    with open(pubkey_file, encoding="utf8") as f:
        pubkey = f.read().splitlines()[1]

        qr = qrcode.QRCode(box_size=3, error_correction=qrcode.ERROR_CORRECT_L)
        qr.add_data(pubkey)

        if mode == "text":
            import io

            with io.StringIO() as data_buffer:
                qr.print_ascii(out=data_buffer, invert=True)
                return data_buffer.getvalue()
        elif mode == "svg":
            import qrcode.image.svg

            image = qr.make_image(image_factory=qrcode.image.svg.SvgImage)
            return image.to_string()
        else:
            raise Exception("logic error")


def _verify_signify_ed25519_signature(pubkey_file, signature_file, message):
    """
    Verify a Ed25519 signature created with OpenBSD signify.

    This will raise a `nacl.exceptions.BadSignatureError` if the signature is bad
    and return silently when the signature is good.

    Usage:

    1. Create a signature:

        signify-openbsd -S -s ~/.signify/crossbario-trustroot.sec -m .profile

    2. Verify the signature

        from autobahn.wamp import cryptosign

        with open('.profile', 'rb') as f:
            message = f.read()
            cryptosign._verify_signify_ed25519_signature('.signify/crossbario-trustroot.pub', '.profile.sig', message)

    http://man.openbsd.org/OpenBSD-current/man1/signify.1
    """
    pubkey = _read_signify_ed25519_pubkey(pubkey_file)
    verify_key = signing.VerifyKey(pubkey)
    sig = _read_signify_ed25519_signature(signature_file)
    verify_key.verify(message, sig)


# CryptosignKey from
#   - raw byte string or file with raw bytes
#   - SSH private key string or key file
#   - SSH agent proxy
#
# VerifyKey from
#   - raw byte string or file with raw bytes
#   - SSH public key string or key file

if HAS_CRYPTOSIGN:

    def _format_challenge(
        challenge: Challenge,
        channel_id_raw: bytes | None,
        channel_id_type: str | None,
    ) -> bytes:
        """
        Format the challenge based on provided parameters

        :param challenge: The WAMP-cryptosign challenge object for which a signature should be computed.
        :param channel_id_raw: The 32-byte TLS channel ID, when channel_id_type is set.
        :param channel_id_type: The type of the channel id: 'tls-unique' (RFC 5929, TLS
            <= 1.2), 'tls-exporter' (RFC 9266, TLS 1.3), or None for no channel binding.
        """
        if not isinstance(challenge, Challenge):
            raise Exception(
                f"challenge must be instance of autobahn.wamp.types.Challenge, not {type(challenge)}"
            )

        if "challenge" not in challenge.extra:
            raise Exception("missing challenge value in challenge.extra")

        # the challenge sent by the router (a 32 bytes random value)
        challenge_hex = challenge.extra["challenge"]

        if type(challenge_hex) != str:
            raise Exception(
                f"invalid type {type(challenge_hex)} for challenge (expected a hex string)"
            )

        if len(challenge_hex) != 64:
            raise Exception(
                f"unexpected challenge (hex) length: was {len(challenge_hex)}, but expected 64"
            )

        # the challenge for WAMP-cryptosign is a 32 bytes random value in Hex encoding (that is, a unicode string)
        challenge_raw = binascii.a2b_hex(challenge_hex)

        if channel_id_type in ("tls-unique", "tls-exporter"):
            assert len(channel_id_raw) == 32, (
                f"unexpected TLS transport channel ID length (was {len(channel_id_raw)}, but expected 32)"
            )

            # with TLS channel binding (tls-unique RFC 5929 on TLS <= 1.2, tls-exporter
            # RFC 9266 on TLS 1.3), the message to be signed by the client actually is the
            # XOR of the challenge and the 32-byte TLS channel ID
            data = util.xor(challenge_raw, channel_id_raw)
        elif channel_id_type is None:
            # when no channel binding was requested, the message to be signed by the client is the challenge only
            data = challenge_raw
        else:
            assert False, f'invalid channel_id_type "{channel_id_type}"'

        return data

    def _sign_challenge(data: bytes, signer_func: Callable) -> bytes:
        """
        Sign the provided data using the provided signer.

        :param data: challenge to sign
        :param signer_func: The callable function to use for signing
        :returns: A Deferred/Future that resolves to the computed signature.
        :rtype: str
        """
        # a raw byte string is signed, and the signature is also a raw byte string
        d1 = signer_func(data)

        # asyncio lacks callback chaining (and we cannot use co-routines, since we want
        # to support older Pythons), hence we need d2
        d2 = txaio.create_future()

        def process(signature_raw):
            # convert the raw signature into a hex encode value (unicode string)
            signature_hex = binascii.b2a_hex(signature_raw).decode("ascii")

            # we return the concatenation of the signature and the message signed (96 bytes)
            data_hex = binascii.b2a_hex(data).decode("ascii")

            sig = signature_hex + data_hex
            txaio.resolve(d2, sig)

        txaio.add_callbacks(d1, process, None)

        return d2

    # ------------------------------------------------------------------------
    # WAMP-Cryptosign2 (authmethod "cryptosign2")
    #
    # Replaces the legacy cryptosign construction (XOR channel binding + node-key
    # signing oracle + no domain separation; see GHSA-c6c2-36h5-gwm3 /
    # wamp-proto#585) with: each party signs a DOMAIN-SEPARATED SHA-256 hash of a
    # length-prefixed, co-determined transcript, using PLAIN Ed25519.
    #
    # Internal design contract: autobahn#2096 / crossbar#2431.
    # ------------------------------------------------------------------------

    # Per-direction domain-separation labels (field 0 of the transcript). WAMP-URI
    # style (lowercase, no whitespace); the label also carries method + version
    # (the method name "cryptosign2" IS the version - changing the transcript is a
    # new method, cryptosign3). FROZEN for cryptosign2 / 26.12.1 (maintainer
    # decision D-T3, 2026-12-15).
    CRYPTOSIGN2_LABEL_CLIENT = "wamp.auth.cryptosign2.sig.client"
    CRYPTOSIGN2_LABEL_ROUTER = "wamp.auth.cryptosign2.sig.router"

    # fixed WAMP-cryptosign value sizes (bytes)
    _CRYPTOSIGN2_NONCE_BYTES = 32
    _CRYPTOSIGN2_PUBKEY_BYTES = 32
    _CRYPTOSIGN2_CHANNEL_ID_BYTES = 32

    def _cryptosign2_field(value: str | bytes | None) -> bytes:
        """
        Encode one transcript field as ``uint16_be(len) || value`` (network byte
        order length prefix). ``str`` values are UTF-8 encoded; ``None`` encodes as a
        zero-length field (prefix ``0x0000``, no value bytes). This fixed framing is
        what makes the transcript injective.
        """
        if value is None:
            raw = b""
        elif isinstance(value, str):
            raw = value.encode("utf8")
        elif isinstance(value, (bytes, bytearray)):
            raw = bytes(value)
        else:
            raise TypeError(f"invalid transcript field type {type(value)}")
        if len(raw) >= 65536:
            raise ValueError(
                f"transcript field too long ({len(raw)} bytes, must be < 65536)"
            )
        return struct.pack("!H", len(raw)) + raw

    def cryptosign2_build_transcript(
        label: str,
        *,
        channel_binding: str | None,
        channel_id: bytes | None,
        pubkey_router: bytes,
        pubkey_client: bytes,
        nonce_router: bytes,
        nonce_client: bytes,
        authmethod: str = "cryptosign2",
        realm: str | None = None,
        authid: str | None = None,
        authrole: str | None = None,
    ) -> bytes:
        """
        Build the WAMP-cryptosign2 transcript ``T``: an injective, length-prefixed
        byte string (each field ``uint16_be(len) || value``, fixed count and order;
        ``label`` is field 0 and provides domain separation).

        .. warning::
            **FROZEN for cryptosign2 / 26.12.1** (maintainer decisions D-T1/D-T2,
            2026-12-15): the field set, order, and length-prefix encoding are the
            interop contract - changing any of them is a NEW method (cryptosign3),
            not a compatible change. The three requested-identity fields (realm,
            authid, authrole) are kept as optional slots (zero-length when unbound,
            D-T2 option A); client-driven binding + router ``assigned==requested``
            enforcement is a later, additive policy refinement. This function is the
            single source of truth for the transcript - keep it that way.
        """
        # coupling invariant (D9/§4.2): the channel-binding TYPE and the channel_id
        # are bound together - both present, or both absent. A half-null pair is
        # malformed (it would otherwise be a silent downgrade seam).
        if bool(channel_binding) != bool(channel_id):
            raise ValueError(
                "channel_binding type and channel_id must be both present or both absent"
            )
        # fixed-length binary fields must match their exact sizes
        for _name, _val, _size in (
            ("pubkey_router", pubkey_router, _CRYPTOSIGN2_PUBKEY_BYTES),
            ("pubkey_client", pubkey_client, _CRYPTOSIGN2_PUBKEY_BYTES),
            ("nonce_router", nonce_router, _CRYPTOSIGN2_NONCE_BYTES),
            ("nonce_client", nonce_client, _CRYPTOSIGN2_NONCE_BYTES),
        ):
            if not isinstance(_val, (bytes, bytearray)) or len(_val) != _size:
                raise ValueError(f"{_name} must be exactly {_size} bytes")
        if channel_id is not None and len(channel_id) != _CRYPTOSIGN2_CHANNEL_ID_BYTES:
            raise ValueError(
                f"channel_id must be exactly {_CRYPTOSIGN2_CHANNEL_ID_BYTES} bytes"
            )

        # fixed field order; field 0 = label (domain separation + method/version)
        fields: tuple[str | bytes | None, ...] = (
            label,  # 0
            authmethod,  # 1
            channel_binding,  # 2  (coupled with channel_id)
            channel_id,  # 3
            pubkey_router,  # 4
            pubkey_client,  # 5
            nonce_router,  # 6
            nonce_client,  # 7
            realm,  # 8  (optional: client-bound requested value)
            authid,  # 9  (optional)
            authrole,  # 10 (optional)
        )
        return b"".join(_cryptosign2_field(f) for f in fields)

    def cryptosign2_digest(label: str, **transcript) -> bytes:
        """
        Compute ``SHA256(T)`` - the 32-byte message that is signed with plain
        Ed25519. Separated out so a security-module / async signer can sign the
        digest without re-deriving the transcript. ``**transcript`` is forwarded to
        :func:`cryptosign2_build_transcript`.
        """
        return hashlib.sha256(
            cryptosign2_build_transcript(label, **transcript)
        ).digest()

    def cryptosign2_sign(
        signing_key: "signing.SigningKey", label: str, **transcript
    ) -> bytes:
        """
        Compute a WAMP-cryptosign2 signature ``Ed25519(SHA256(T))`` (PLAIN Ed25519,
        NOT Ed25519ph) with an in-process NaCl signing key; return the 64-byte
        detached signature. ``**transcript`` is forwarded to
        :func:`cryptosign2_build_transcript`.
        """
        return signing_key.sign(cryptosign2_digest(label, **transcript)).signature

    def cryptosign2_verify(
        verify_key: "signing.VerifyKey", signature: bytes, label: str, **transcript
    ) -> bool:
        """
        Verify a 64-byte WAMP-cryptosign2 detached signature over ``SHA256(T)``.
        Returns ``True`` on success, ``False`` on a bad/ill-formed signature. Raises
        on a malformed transcript (e.g. the channel-binding coupling invariant), so
        caller bugs surface rather than silently failing closed.
        """
        if not isinstance(signature, (bytes, bytearray)) or len(signature) != 64:
            return False
        digest = cryptosign2_digest(label, **transcript)
        try:
            verify_key.verify(digest, bytes(signature))
        except BadSignatureError:
            return False
        return True

    class CryptosignKey:
        """
        A cryptosign private key for signing, and hence usable for authentication or a
        public key usable for verification (but can't be used for signing).
        """

        def __init__(
            self,
            key,
            can_sign: bool,
            security_module: ISecurityModule | None = None,
            key_no: int | None = None,
            comment: str | None = None,
        ) -> None:
            if not (
                isinstance(key, signing.VerifyKey)
                or isinstance(key, signing.SigningKey)
            ):
                raise Exception(f"invalid type {type(key)} for key")

            assert (can_sign and isinstance(key, signing.SigningKey)) or (
                not can_sign and isinstance(key, signing.VerifyKey)
            )
            self._key = key
            self._can_sign = can_sign
            self._security_module = security_module
            self._key_no = key_no
            self._comment = comment

        @property
        def security_module(self) -> "ISecurityModule" | None:
            """
            Implements :meth:`autobahn.wamp.interfaces.IKey.security_module`.
            """
            return self._security_module

        @property
        def key_no(self) -> int | None:
            """
            Implements :meth:`autobahn.wamp.interfaces.IKey.key_no`.
            """
            return self._key_no

        @property
        def comment(self) -> str | None:
            """
            Implements :meth:`autobahn.wamp.interfaces.IKey.comment`.
            """
            return self._comment

        @property
        def key_type(self) -> str:
            """
            Implements :meth:`autobahn.wamp.interfaces.IKey.key_type`.
            """
            return "cryptosign"

        @property
        def can_sign(self) -> bool:
            """
            Implements :meth:`autobahn.wamp.interfaces.IKey.can_sign`.
            """
            return self._can_sign

        def sign(self, data: bytes) -> bytes:
            """
            Implements :meth:`autobahn.wamp.interfaces.IKey.sign`.
            """
            if not self._can_sign:
                raise Exception("a signing key required to sign")

            if type(data) != bytes:
                raise Exception("data to be signed must be binary")

            sig: SignedMessage = self._key.sign(data)

            # we only return the actual signature! if we return "sig",
            # it gets coerced into the concatenation of message + signature
            # not sure which order, but we don't want that. we only want
            # the signature
            return txaio.create_future_success(sig.signature)

        def sign_challenge(
            self,
            challenge: Challenge,
            channel_id: bytes | None = None,
            channel_id_type: str | None = None,
        ) -> bytes:
            """
            Implements :meth:`autobahn.wamp.interfaces.ICryptosignKey.sign_challenge`.
            """
            assert challenge.method in [
                "cryptosign",
                "cryptosign-proxy",
            ], f'unexpected cryptosign challenge with method "{challenge.method}"'

            data = _format_challenge(challenge, channel_id, channel_id_type)

            return _sign_challenge(data, self.sign)

        def sign_cryptosign2(self, label: str, **transcript):
            """
            Produce a WAMP-cryptosign2 signature: sign ``SHA256(T)`` (see
            :func:`cryptosign2_build_transcript`) with this key and return a
            Deferred/Future that resolves to the HEX of the **64-byte detached**
            Ed25519 signature *only* (cryptosign2 drops the legacy
            signature||message echo). ``label`` selects the per-direction domain
            (``CRYPTOSIGN2_LABEL_CLIENT`` / ``CRYPTOSIGN2_LABEL_ROUTER``);
            ``**transcript`` is forwarded to
            :func:`cryptosign2_build_transcript`. Signing goes through
            :meth:`sign`, so an async security module / HSM is supported.
            """
            digest = cryptosign2_digest(label, **transcript)

            # sign the digest via the (possibly async / HSM-backed) signer; it
            # resolves to the raw 64-byte signature
            d1 = self.sign(digest)

            # asyncio lacks callback chaining, mirror _sign_challenge: use a
            # second future that resolves to the hex-encoded detached signature
            d2 = txaio.create_future()

            def process(signature_raw):
                txaio.resolve(d2, binascii.b2a_hex(signature_raw).decode("ascii"))

            txaio.add_callbacks(d1, process, None)

            return d2

        def verify_cryptosign2(
            self, signature: bytes, label: str, **transcript
        ) -> bool:
            """
            Verify a **64-byte detached** WAMP-cryptosign2 ``signature`` (raw
            bytes) against this key over ``SHA256(T)``. Returns ``True`` on a
            valid signature, ``False`` on a bad/ill-formed one; raises on a
            malformed transcript. ``label`` selects the signing direction;
            ``**transcript`` is forwarded to
            :func:`cryptosign2_build_transcript`.
            """
            if isinstance(self._key, signing.SigningKey):
                verify_key = self._key.verify_key
            else:
                verify_key = self._key
            return cryptosign2_verify(verify_key, signature, label, **transcript)

        def public_key(self, binary: bool = False) -> str | bytes:
            """
            Returns the public key part of a signing key or the (public) verification key.

            :returns: The public key in Hex encoding.
            :rtype: str or None
            """
            if isinstance(self._key, signing.SigningKey):
                key = self._key.verify_key
            else:
                key = self._key

            if binary:
                return key.encode()
            else:
                return key.encode(encoder=encoding.HexEncoder).decode("ascii")

        @classmethod
        def from_pubkey(
            cls, pubkey: bytes, comment: str | None = None
        ) -> "CryptosignKey":
            if not (comment is None or type(comment) == str):
                raise ValueError(f"invalid type {type(comment)} for comment")

            if type(pubkey) != bytes:
                raise ValueError(f"invalid key type {type(pubkey)} (expected binary)")

            if len(pubkey) != 32:
                raise ValueError(f"invalid key length {len(pubkey)} (expected 32)")

            return cls(key=signing.VerifyKey(pubkey), can_sign=False, comment=comment)

        @classmethod
        def from_bytes(cls, key: bytes, comment: str | None = None) -> "CryptosignKey":
            if not (comment is None or type(comment) == str):
                raise ValueError(f"invalid type {type(comment)} for comment")

            if type(key) != bytes:
                raise ValueError(f"invalid key type {type(key)} (expected binary)")

            if len(key) != 32:
                raise ValueError(f"invalid key length {len(key)} (expected 32)")

            return cls(key=signing.SigningKey(key), can_sign=True, comment=comment)

        @classmethod
        def from_file(
            cls, filename: str, comment: str | None = None
        ) -> "CryptosignKey":
            """
            Load an Ed25519 (private) signing key (actually, the seed for the key) from a raw file of 32 bytes length.
            This can be any random byte sequence, such as generated from Python code like

                os.urandom(32)

            or from the shell

                dd if=/dev/urandom of=client02.key bs=1 count=32

            :param filename: Filename of the key.
            :param comment: Comment for key (optional).
            """
            if not (comment is None or type(comment) == str):
                raise Exception(f"invalid type {type(comment)} for comment")

            if type(filename) != str:
                raise Exception(f"invalid type {filename} for filename")

            with open(filename, "rb") as f:
                key_data = f.read()

            return cls.from_bytes(key_data, comment=comment)

        @classmethod
        def from_ssh_file(cls, filename: str) -> "CryptosignKey":
            """
            Load an Ed25519 key from a SSH key file. The key file can be a (private) signing
            key (from a SSH private key file) or a (public) verification key (from a SSH
            public key file). A private key file must be passphrase-less.
            """

            with open(filename, "rb") as f:
                key_data = f.read().decode("utf-8").strip()
            return cls.from_ssh_bytes(key_data)

        @classmethod
        def from_ssh_bytes(cls, key_data: str) -> "CryptosignKey":
            """
            Load an Ed25519 key from SSH key file. The key file can be a (private) signing
            key (from a SSH private key file) or a (public) verification key (from a SSH
            public key file). A private key file must be passphrase-less.
            """
            SSH_BEGIN = "-----BEGIN OPENSSH PRIVATE KEY-----"
            if key_data.startswith(SSH_BEGIN):
                # OpenSSH private key
                key_data, comment = _read_ssh_ed25519_privkey(key_data)
                key = signing.SigningKey(key_data, encoder=encoding.RawEncoder)
                can_sign = True
            else:
                # OpenSSH public key
                key_data, comment = _read_ssh_ed25519_pubkey(key_data)
                key = signing.VerifyKey(key_data)
                can_sign = False

            return cls(key=key, can_sign=can_sign, comment=comment)

        @classmethod
        def from_seedphrase(cls, seedphrase: str, index: int = 0) -> "CryptosignKey":
            """
            Create a private key from the given BIP-39 mnemonic seed phrase and index,
            which can be used to sign and create signatures.

            :param seedphrase: The BIP-39 seedphrase ("Mnemonic") from which to derive the account.
            :param index: The account index in account hierarchy defined by the seedphrase.
            :return: New instance of :class:`EthereumKey`
            """
            # BIP44 path for WAMP
            # https://github.com/wamp-proto/wamp-proto/issues/401
            # https://github.com/satoshilabs/slips/pull/1322
            derivation_path = f"m/44'/655'/0'/0/{index}"

            key_raw = mnemonic_to_private_key(seedphrase, derivation_path)
            assert type(key_raw) == bytes
            assert len(key_raw) == 32

            # create WAMP-Cryptosign key object from raw bytes
            key = cls.from_bytes(key_raw)

            return key

        @classmethod
        def from_keyfile(cls, keyfile: str) -> "CryptosignKey":
            """
            Create a public or private key from reading the given public or private key file.

            Here is an example key file that includes an CryptosignKey private key ``private-key-ed25519``, which
            is loaded in this function, and other fields, which are ignored by this function:

            .. code-block::

                This is a comment (all lines until the first empty line are comments indeed).

                creator: oberstet@intel-nuci7
                created-at: 2022-07-05T12:29:48.832Z
                user-id: oberstet@intel-nuci7
                public-key-ed25519: 7326d9dc0307681cc6940fde0e60eb31a6e4d642a81e55c434462ce31f95deed
                public-adr-eth: 0x10848feBdf7f200Ba989CDf7E3eEB3EC03ae7768
                private-key-ed25519: f750f42b0430e28a2e272c3cedcae4dcc4a1cf33bc345c35099d3322626ab666
                private-key-eth: 4d787714dcb0ae52e1c5d2144648c255d660b9a55eac9deeb80d9f506f501025

            :param keyfile: Path (relative or absolute) to a public or private keys file.
            :return: New instance of :class:`CryptosignKey`
            """
            if not os.path.exists(keyfile) or not os.path.isfile(keyfile):
                raise RuntimeError(f'keyfile "{keyfile}" is not a file')

            # now load the private or public key file - this returns a dict which should
            # include (for a private key):
            #
            #   private-key-ed25519: 20e8c05d0ede9506462bb049c4843032b18e8e75b314583d0c8d8a4942f9be40
            #
            # or (for a public key only):
            #
            #   public-key-ed25519: 7326d9dc0307681cc6940fde0e60eb31a6e4d642a81e55c434462ce31f95deed
            #
            data = parse_keyfile(keyfile)

            privkey_ed25519_hex = data.get("private-key-ed25519", None)
            if privkey_ed25519_hex is None:
                pubkey_ed25519_hex = data.get("public-key-ed25519", None)
                if pubkey_ed25519_hex is None:
                    raise RuntimeError(
                        f'neither "private-key-ed25519" nor "public-key-ed25519" found in keyfile {keyfile}'
                    )
                else:
                    return CryptosignKey.from_pubkey(
                        binascii.a2b_hex(pubkey_ed25519_hex)
                    )
            else:
                return CryptosignKey.from_bytes(binascii.a2b_hex(privkey_ed25519_hex))

    ICryptosignKey.register(CryptosignKey)

    class CryptosignAuthextra:
        """
        WAMP-Cryptosign authextra object.
        """

        __slots__ = [
            "_pubkey",
            "_trustroot",
            "_challenge",
            "_channel_binding",
            "_channel_id",
            "_realm",
            "_chain_id",
            "_block_no",
            "_delegate",
            "_seeder",
            "_bandwidth",
            "_signature",
        ]

        def __init__(
            self,
            pubkey: bytes | None = None,
            challenge: bytes | None = None,
            channel_binding: str | None = None,
            channel_id: bytes | None = None,
            # domain address, certificates are verified against owner of the domain
            trustroot: bytes | None = None,
            # FIXME: add delegate address
            # FIXME: add certificates
            # FIXME: remove reservation
            realm: bytes | None = None,
            chain_id: int | None = None,
            block_no: int | None = None,
            delegate: bytes | None = None,
            seeder: bytes | None = None,
            bandwidth: int | None = None,
            signature: bytes | None = None,
        ):
            if pubkey:
                assert len(pubkey) == 32
            if trustroot:
                assert len(trustroot) == 20
            if challenge:
                assert len(challenge) == 32
            if channel_binding:
                assert channel_binding in ["tls-unique", "tls-exporter"]
            if channel_id:
                assert len(channel_id) == 32
            if realm:
                assert len(realm) == 20
            if delegate:
                assert len(delegate) == 20
            if seeder:
                assert len(seeder) == 20
            if signature:
                assert len(signature) == 65
            self._pubkey = pubkey
            self._trustroot = trustroot
            self._challenge = challenge
            self._channel_binding = channel_binding
            self._channel_id = channel_id
            self._realm = realm
            self._chain_id = chain_id
            self._block_no = block_no
            self._delegate = delegate
            self._seeder = seeder
            self._bandwidth = bandwidth
            self._signature = signature

        @property
        def pubkey(self) -> bytes | None:
            return self._pubkey

        @pubkey.setter
        def pubkey(self, value: bytes | None):
            assert value is None or len(value) == 20
            self._pubkey = value

        @property
        def trustroot(self) -> bytes | None:
            return self._trustroot

        @trustroot.setter
        def trustroot(self, value: bytes | None):
            assert value is None or len(value) == 20
            self._trustroot = value

        @property
        def challenge(self) -> bytes | None:
            return self._challenge

        @challenge.setter
        def challenge(self, value: bytes | None):
            assert value is None or len(value) == 32
            self._challenge = value

        @property
        def channel_binding(self) -> str | None:
            return self._channel_binding

        @channel_binding.setter
        def channel_binding(self, value: str | None):
            assert value is None or value in ["tls-unique", "tls-exporter"]
            self._channel_binding = value

        @property
        def channel_id(self) -> bytes | None:
            return self._channel_id

        @channel_id.setter
        def channel_id(self, value: bytes | None):
            assert value is None or len(value) == 32
            self._channel_id = value

        @property
        def realm(self) -> bytes | None:
            return self._realm

        @realm.setter
        def realm(self, value: bytes | None):
            assert value is None or len(value) == 20
            self._realm = value

        @property
        def chain_id(self) -> int | None:
            return self._chain_id

        @chain_id.setter
        def chain_id(self, value: int | None):
            assert value is None or value > 0
            self._chain_id = value

        @property
        def block_no(self) -> int | None:
            return self._block_no

        @block_no.setter
        def block_no(self, value: int | None):
            assert value is None or value > 0
            self._block_no = value

        @property
        def delegate(self) -> bytes | None:
            return self._delegate

        @delegate.setter
        def delegate(self, value: bytes | None):
            assert value is None or len(value) == 20
            self._delegate = value

        @property
        def seeder(self) -> bytes | None:
            return self._seeder

        @seeder.setter
        def seeder(self, value: bytes | None):
            assert value is None or len(value) == 20
            self._seeder = value

        @property
        def bandwidth(self) -> int | None:
            return self._bandwidth

        @bandwidth.setter
        def bandwidth(self, value: int | None):
            assert value is None or value > 0
            self._bandwidth = value

        @property
        def signature(self) -> bytes | None:
            return self._signature

        @signature.setter
        def signature(self, value: bytes | None):
            assert value is None or len(value) == 65
            self._signature = value

        @staticmethod
        def parse(data: dict[str, Any]) -> "CryptosignAuthextra":
            obj = CryptosignAuthextra()

            pubkey = data.get("pubkey", None)
            if pubkey is not None:
                if type(pubkey) != str:
                    raise ValueError(f"invalid type {type(pubkey)} for pubkey")
                if len(pubkey) != 32 * 2:
                    raise ValueError(f"invalid length {len(pubkey)} of pubkey")
                obj._pubkey = a2b_hex(pubkey)

            challenge = data.get("challenge", None)
            if challenge is not None:
                if type(challenge) != str:
                    raise ValueError(f"invalid type {type(challenge)} for challenge")
                if len(challenge) != 32 * 2:
                    raise ValueError(f"invalid length {len(challenge)} of challenge")
                obj._challenge = a2b_hex(challenge)

            channel_binding = data.get("channel_binding", None)
            if channel_binding is not None:
                if type(channel_binding) != str:
                    raise ValueError(
                        f"invalid type {type(channel_binding)} for channel_binding"
                    )
                if channel_binding not in ["tls-unique", "tls-exporter"]:
                    raise ValueError(
                        f'invalid value "{channel_binding}" for channel_binding'
                    )
                obj._channel_binding = channel_binding

            channel_id = data.get("channel_id", None)
            if channel_id is not None:
                if type(channel_id) != str:
                    raise ValueError(f"invalid type {type(channel_id)} for channel_id")
                if len(channel_id) != 32 * 2:
                    raise ValueError(f"invalid length {len(channel_id)} of channel_id")
                obj._channel_id = a2b_hex(channel_id)

            trustroot = data.get("trustroot", None)
            if trustroot is not None:
                if type(trustroot) != str:
                    raise ValueError(
                        f"invalid type {type(trustroot)} for trustroot - expected a string"
                    )
                if not _URI_PAT_REALM_NAME_ETH.match(trustroot):
                    raise ValueError(
                        f'invalid value "{type(trustroot)}" for trustroot - expected an Ethereum address'
                    )
                obj._trustroot = a2b_hex(trustroot[2:])

            reservation = data.get("reservation", None)
            if reservation is not None:
                if type(reservation) != dict:
                    raise ValueError(
                        f"invalid type {type(reservation)} for reservation"
                    )

                chain_id = reservation.get("chain_id", None)
                if chain_id is not None:
                    if type(chain_id) != int:
                        raise ValueError(
                            f"invalid type {type(chain_id)} for reservation.chain_id - expected an integer"
                        )
                    obj._chain_id = chain_id

                block_no = reservation.get("block_no", None)
                if block_no is not None:
                    if type(block_no) != int:
                        raise ValueError(
                            f"invalid type {type(block_no)} for reservation.block_no - expected an integer"
                        )
                    obj._block_no = block_no

                realm = reservation.get("realm", None)
                if realm is not None:
                    if type(realm) != str:
                        raise ValueError(
                            f"invalid type {type(realm)} for reservation.realm - expected a string"
                        )
                    if not _URI_PAT_REALM_NAME_ETH.match(realm):
                        raise ValueError(
                            f'invalid value "{type(realm)}" for reservation.realm - expected an Ethereum address'
                        )
                    obj._realm = a2b_hex(realm[2:])

                delegate = reservation.get("delegate", None)
                if delegate is not None:
                    if type(delegate) != str:
                        raise ValueError(
                            f"invalid type {type(delegate)} for reservation.delegate - expected a string"
                        )
                    if not _URI_PAT_REALM_NAME_ETH.match(delegate):
                        raise ValueError(
                            f'invalid value "{type(delegate)}" for reservation.delegate - expected an Ethereum address'
                        )
                    obj._delegate = a2b_hex(delegate[2:])

                seeder = reservation.get("seeder", None)
                if seeder is not None:
                    if type(seeder) != str:
                        raise ValueError(
                            f"invalid type {type(seeder)} for reservation.seeder - expected a string"
                        )
                    if not _URI_PAT_REALM_NAME_ETH.match(seeder):
                        raise ValueError(
                            f'invalid value "{type(seeder)}" for reservation.seeder - expected an Ethereum address'
                        )
                    obj._seeder = a2b_hex(seeder[2:])

                bandwidth = reservation.get("bandwidth", None)
                if bandwidth is not None:
                    if type(bandwidth) != int:
                        raise ValueError(
                            f"invalid type {type(bandwidth)} for reservation.bandwidth - expected an integer"
                        )
                    obj._bandwidth = bandwidth

            signature = data.get("signature", None)
            if signature is not None:
                if type(signature) != str:
                    raise ValueError(f"invalid type {type(signature)} for signature")
                if len(signature) != 65 * 2:
                    raise ValueError(f"invalid length {len(signature)} of signature")
                obj._signature = a2b_hex(signature)

            return obj

        def marshal(self) -> dict[str, Any]:
            res = {}

            # FIXME: marshal check-summed eth addresses

            if self._pubkey is not None:
                res["pubkey"] = b2a_hex(self._pubkey).decode()

            if self._challenge is not None:
                res["challenge"] = b2a_hex(self._challenge).decode()
            if self._channel_binding is not None:
                res["channel_binding"] = self._channel_binding
            if self._channel_id is not None:
                res["channel_id"] = b2a_hex(self._channel_id).decode()

            if self._trustroot is not None:
                res["trustroot"] = "0x" + b2a_hex(self._trustroot).decode()

            reservation = {}
            if self._chain_id is not None:
                reservation["chain_id"] = self._chain_id
            if self._block_no is not None:
                reservation["block_no"] = self._block_no
            if self._realm is not None:
                reservation["realm"] = "0x" + b2a_hex(self._realm).decode()
            if self._delegate is not None:
                reservation["delegate"] = "0x" + b2a_hex(self._delegate).decode()
            if self._seeder is not None:
                reservation["seeder"] = "0x" + b2a_hex(self._seeder).decode()
            if self._bandwidth is not None:
                reservation["bandwidth"] = self._bandwidth
            if reservation:
                res["reservation"] = reservation

            if self._signature is not None:
                res["signature"] = b2a_hex(self._signature).decode()

            return res

    __all__.extend(
        ["CryptosignAuthextra", "CryptosignKey", "format_challenge", "sign_challenge"]
    )
