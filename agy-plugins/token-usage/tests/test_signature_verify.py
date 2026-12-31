#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Tests for portable Ed25519 and ML-DSA-65 verification (scripts/signature_verify.py)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import signature_verify  # noqa: E402

# RFC 8032 Section 7.1 test vectors (TEST 1, TEST 2, TEST 3).
RFC8032_VECTORS = [
    (
        "TEST 1 (empty message)",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "TEST 2 (1-byte message)",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "TEST 3 (2-byte message)",
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
        "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
]

# Official NIST ACVP FIPS 204 ML-DSA-65 sigVer vectors (external, pure):
# tgId=3 tcId=32 (valid) and tgId=3 tcId=33 (invalid), zlib+base64 encoded.
_ACVP_MLDSA65_POS_B64 = (
    'eNqVmsuqJccRRX9F9NiDiHynZxn5AH+HDMIYg0EaGIT/3WtXf4GFsdR9z61TlRGx99qZ9eeP'
    'P377299//PWX/Jdffvzx68//TPz3v//Jf/1oPbWyatz1xoteo+bbi2W7rZrt52Xb22+sle7I'
    'w898FmeVeuL6unncfN1j88N7Xh1vDx9npnbKPcv2mtNOD2s3tzai9XbM48z8lvsoM1t7+Y3h'
    'KezN9uZJtZfuPXa1aXNEzlbd1+QDK+pLy16rd8w8Stu5vzTufcNq4UaGl+m5pdXnbmtHxLhv'
    'dzuDexpufm9rbm/UNlJJLe+aXip8ce6z7mxlWX/znpzHWMP2bD7fHbcGP+ERzeuoPGcts7V0'
    'Rtg9Y/sxVqCwYqvMkfMZj0s/Pjt6aW21Gynv0b2efV++u42e7EYt1ua8fk/ar5Y9ve3Gw+VX'
    'vd62x+z2ru2943Lde+PdtuzEGZSlvbZP2dVjFr5+ZkpX+nr8jc/CvfFgK6/Qiu8ySrnUd991'
    'qPBhuVaa9/YXr+TXir77zttz8ZQ8Ip8Sb8ejEFZYnczVrFL2iL4nj/Ri8HdhpZ++bxrP3yzt'
    '3e2+09mrZh4iUyObM0pL1nn62kfsfFqUTt3KLW4nlWK1rfROqyvK4OFW4o/j0H3Ze5rb8w0W'
    'arrd3vjcyHUdb7VapBi71pbd6l55lrK88iTU8T567vtXJO5tsOypeOVGXvd0Ysz97PltvbMW'
    'scxPK2lReq99Xoug1nPRKiNuOaed1iKvsSZNuKzeVFdKpU1n3VjztLlxvpkLDeMu6P7MwqU5'
    'Wn90y4w5zqHU48Re5cRzVj/qqclX29zEbvXMzYKy7Pt2pqv1Xdvb2Usv+v/0WORjljx7LaW/'
    'l2oNvsPq6X4ZA+vRrx/GL1MJZvtwly1un20wAjUnWuJmvtb5/WaDS+5UZ32rPqdTwyY3xDqN'
    'lNuJntxKu5Zm9W/ZT3kdEehMyyjnPl+pZ8urxUj21syTp3EWzFqzMq2d6w+tYBSo7k1cITrT'
    'gTbU5Tzc1515pp6O7WbHVAl7ybl/GoRFVWdzM6uUUftdsVCPs+ZZGx0JFZvPP+50cOf8VUKe'
    'Fh3cHwPaRiuUdcZ6eeaO6qy2eqhe9VH7c0vlv/NEwmzyxD7PeZbaYOYuv9VqO55LHdMPMvJp'
    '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'
)

_ACVP_MLDSA65_NEG_B64 = (
    'eNqd2kuqLTtyBuCpFLfthpR6ZMo9SZkCj6MMhTEGQ1XDUHju/mLdGbgecM4+e62UIv74H1L+'
    '849//O3f/v2Pf/1L+Ze//PGPv/75x/jzf/+nP/0xZrqe0+p1lZrne3/96vMrs6xa5lhpp3Y9'
    'T6njWdc98ty9PeOu6T7319ZdrpKf8TyzzL3f1eZ+rivv8qU+xvx27Vfxk7XWU1u781322fce'
    'dV5vqr31p26PSmfsXvq9e/5Gn708/f7Sm1bN7+7veNvpKV91vW3Vde/zfOPe7bs8oOy3Pe+u'
    '35O+dVLvZazvetbd0p1Les+Y8+5tPrm8uw0reedp97reU9t3WrnWvK9c3+s6V7KN1XNOs527'
    'lOt+T9/9u8a5vmv153nW996e3vpXaj0r+carf6usL4/5rqe13kdKO7d3r+dO5dQx6/uMdJeR'
    '76uMez2jv+e817nnmr2mlGqxpHruNvt5yv0d+2mrj+9uj7Lf95evt826axs9r1sJjtr1dHKt'
    '95t9z/S3p9Wxx8h5luerX1rtK/ewUl06X57zGUeP03i67ra03u+ppZ2derp98xlffe63F4up'
    'WXX6ndeqlwWOc9RwWHt5W1LLy0fS/bbe3kcX0776PbZ/LN/s33feppT7Oyd/6b7vckCjrlNO'
    '1v80WiujfiXvfI9yW+mVn24h9TzrWdNH/FIa39rtvcr1fHuX68zS52xvzfk816PzurIvP33O'
    '/bzlLa1rsN6O87Sjw3m85a530ahr5qlH3zu/XK7dcvVfnRvHg4p63lBxX/e9Tn6eNJ/Ltw0t'
    'bM8pfiFZZr7mvR+V94tPOqvs9bUC5bnkNeqVz1Xud1R9qB3sVM1u8zefNfby8b7u/mnaPUHy'
    'ynnBu8I9/fpaSt0qLiNy3y/cpqG5Gbza1qS3pzrvaYOpLyC9fcLI3BUeEygD0NSImbTw7W3M'
    'fO11jsJcdY7e7geg97es7JpWXutV1twzpfeG/+t6LabvdOXus3O9z/UdCGlvwQ7rm+ta92oj'
    '1beuVF6VHO/5vtcOa89w1uvK11NfoDz929cF560qmWE8o9Zyz51y7pjG8nNa5ivXkd/rhfMO'
    'ile72rdnHwb79Kb+MPw8belc7R7wBiRngyuMsPz6le6d9RY4dypfWX2Ob+TkZ+t7UNn2g5Ln'
    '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'
    'I/1//iORs3ctZueP//0/P80S3g=='
)


def _decode_acvp(blob_b64: str) -> dict:
    raw = zlib.decompress(base64.b64decode(blob_b64))
    return json.loads(raw.decode("ascii"))


class TestEd25519Verification(unittest.TestCase):
    def test_rfc8032_valid_vectors(self) -> None:
        for label, pk_hex, msg_hex, sig_hex in RFC8032_VECTORS:
            with self.subTest(vector=label):
                self.assertTrue(
                    signature_verify.verify_ed25519(
                        bytes.fromhex(pk_hex),
                        bytes.fromhex(msg_hex),
                        bytes.fromhex(sig_hex),
                    )
                )

    def test_rfc8032_mutations_rejected(self) -> None:
        _, pk_hex, msg_hex, sig_hex = RFC8032_VECTORS[2]
        pk = bytes.fromhex(pk_hex)
        msg = bytes.fromhex(msg_hex)
        sig = bytes.fromhex(sig_hex)

        # Mutated message
        self.assertFalse(signature_verify.verify_ed25519(pk, msg + b"\x00", sig))
        # Mutated signature bit
        bad_sig = bytearray(sig)
        bad_sig[0] ^= 0x01
        self.assertFalse(signature_verify.verify_ed25519(pk, msg, bytes(bad_sig)))
        # Wrong public key
        other_pk = bytes.fromhex(RFC8032_VECTORS[0][1])
        self.assertFalse(signature_verify.verify_ed25519(other_pk, msg, sig))
        # Wrong lengths
        self.assertFalse(signature_verify.verify_ed25519(pk[:-1], msg, sig))
        self.assertFalse(signature_verify.verify_ed25519(pk + b"\x00", msg, sig))
        self.assertFalse(signature_verify.verify_ed25519(pk, msg, sig[:-1]))
        self.assertFalse(signature_verify.verify_ed25519(pk, msg, sig + b"\x00"))
        # Non-bytes inputs fail cleanly without unhandled exceptions
        self.assertFalse(signature_verify.verify_ed25519("not-bytes", msg, sig))  # type: ignore[arg-type]
        self.assertFalse(signature_verify.verify_ed25519(pk, "not-bytes", sig))  # type: ignore[arg-type]
        self.assertFalse(signature_verify.verify_ed25519(pk, msg, None))  # type: ignore[arg-type]

    def test_ed25519_rejects_non_canonical_s_and_y(self) -> None:
        _, pk_hex, msg_hex, sig_hex = RFC8032_VECTORS[0]
        pk = bytes.fromhex(pk_hex)
        msg = bytes.fromhex(msg_hex)
        sig = bytes.fromhex(sig_hex)

        # Non-canonical S = S + L (still fits in 32 bytes, mathematically equivalent mod L)
        s_val = int.from_bytes(sig[32:], "little")
        non_canon_s = (s_val + signature_verify._ED25519_L).to_bytes(32, "little")
        self.assertFalse(signature_verify.verify_ed25519(pk, msg, sig[:32] + non_canon_s))

        # Non-canonical y >= 2^255 - 19 in public key and R
        bad_y = (signature_verify._ED25519_Q).to_bytes(32, "little")
        self.assertFalse(signature_verify.verify_ed25519(bad_y, msg, sig))
        self.assertFalse(signature_verify.verify_ed25519(pk, msg, bad_y + sig[32:]))

    def test_ed25519_rfc8032_negative_zero_sign_bit_checks(self) -> None:
        # RFC 8032 Section 5.1.3: on Edwards curve -x^2 + y^2 = 1 + d*x^2*y^2,
        # x == 0 occurs iff y == 1 (identity) or y == p - 1 (order-2 point).
        # Sign bit 0 is canonical; sign bit 1 (-0) is non-canonical and rejected.
        zero_s = (0).to_bytes(32, "little")
        canon_one = (1).to_bytes(32, "little")
        non_canon_one = (1 | (1 << 255)).to_bytes(32, "little")
        canon_neg_one = (signature_verify._ED25519_Q - 1).to_bytes(32, "little")
        non_canon_neg_one = ((signature_verify._ED25519_Q - 1) | (1 << 255)).to_bytes(32, "little")

        # Canonical identity: [0]B = ident + [h]ident
        self.assertTrue(signature_verify.verify_ed25519(canon_one, b"msg", canon_one + zero_s))
        # Non-canonical sign bit 1 on A or R rejected for y == 1
        self.assertFalse(signature_verify.verify_ed25519(non_canon_one, b"msg", canon_one + zero_s))
        self.assertFalse(signature_verify.verify_ed25519(canon_one, b"msg", non_canon_one + zero_s))

        # Find a message with odd SHA-512 hash so (0,-1) + [h](0,-1) == (0,1) == [0]B
        odd_msg = None
        for i in range(256):
            cand = bytes([i])
            if hashlib.sha512(canon_neg_one + canon_neg_one + cand).digest()[0] & 1:
                odd_msg = cand
                break
        assert odd_msg is not None
        self.assertTrue(
            signature_verify.verify_ed25519(canon_neg_one, odd_msg, canon_neg_one + zero_s)
        )
        self.assertFalse(
            signature_verify.verify_ed25519(non_canon_neg_one, odd_msg, canon_neg_one + zero_s)
        )
        self.assertFalse(
            signature_verify.verify_ed25519(canon_neg_one, odd_msg, non_canon_neg_one + zero_s)
        )


class TestMlDsa65Verification(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pos = _decode_acvp(_ACVP_MLDSA65_POS_B64)
        cls.neg = _decode_acvp(_ACVP_MLDSA65_NEG_B64)

    def test_nist_acvp_positive_and_negative_vectors(self) -> None:
        self.assertTrue(
            signature_verify.verify_ml_dsa_65(
                bytes.fromhex(self.pos["pk"]),
                bytes.fromhex(self.pos["msg"]),
                bytes.fromhex(self.pos["sig"]),
                context=bytes.fromhex(self.pos["ctx"]),
            )
        )
        self.assertFalse(
            signature_verify.verify_ml_dsa_65(
                bytes.fromhex(self.neg["pk"]),
                bytes.fromhex(self.neg["msg"]),
                bytes.fromhex(self.neg["sig"]),
                context=bytes.fromhex(self.neg["ctx"]),
            )
        )

    def test_mldsa65_malformed_inputs_and_hint_checks(self) -> None:
        pk = bytes.fromhex(self.pos["pk"])
        msg = bytes.fromhex(self.pos["msg"])
        ctx = bytes.fromhex(self.pos["ctx"])
        sig = bytes.fromhex(self.pos["sig"])

        # Mutated message and context
        self.assertFalse(signature_verify.verify_ml_dsa_65(pk, msg + b"\x00", sig, context=ctx))
        self.assertFalse(signature_verify.verify_ml_dsa_65(pk, msg, sig, context=b""))
        # Context > 255 bytes
        self.assertFalse(signature_verify.verify_ml_dsa_65(pk, msg, sig, context=b"a" * 256))
        # Wrong lengths
        self.assertFalse(signature_verify.verify_ml_dsa_65(pk[:-1], msg, sig, context=ctx))
        self.assertFalse(signature_verify.verify_ml_dsa_65(pk, msg, sig[:-1], context=ctx))
        self.assertFalse(signature_verify.verify_ml_dsa_65(pk, msg, sig + b"\x00", context=ctx))
        # Wrong types
        self.assertFalse(signature_verify.verify_ml_dsa_65(None, msg, sig))  # type: ignore[arg-type]

        # ML-DSA-65 signature layout: c_tilde (48) + z (5 * 640 = 3200) + h (55 + 6 = 61) = 3309.
        hint_offset = 48 + 5 * 640
        omega = 55
        # Hint count > omega (56)
        bad_count = bytearray(sig)
        bad_count[hint_offset + omega + 5] = omega + 1
        self.assertFalse(signature_verify.verify_ml_dsa_65(pk, msg, bytes(bad_count), context=ctx))

        # Non-monotonic hint indices within first polynomial: set k[0]=2 with indices [5, 5]
        non_mono = bytearray(sig)
        non_mono[hint_offset] = 5
        non_mono[hint_offset + 1] = 5
        non_mono[hint_offset + omega] = 2
        for i in range(1, 6):
            non_mono[hint_offset + omega + i] = max(2, non_mono[hint_offset + omega + i])
        self.assertFalse(signature_verify.verify_ml_dsa_65(pk, msg, bytes(non_mono), context=ctx))

        # Non-zero trailing padding byte in hint section
        bad_pad = bytearray(sig)
        total_hints = bad_pad[hint_offset + omega + 5]
        if total_hints < omega:
            bad_pad[hint_offset + omega - 1] = 1
            self.assertFalse(signature_verify.verify_ml_dsa_65(pk, msg, bytes(bad_pad), context=ctx))


class TestVerifierPackagingAndHotPaths(unittest.TestCase):
    def test_vendored_hashes_match_documented_revisions(self) -> None:
        vdir = SCRIPTS_DIR / "_vendor"
        expected = {
            "ed25519.py": "8021f85b12579c88a677f8f379fd922805f55e55f4ef8493d0e79c9c7060ce93",
            "mldsa.py": "0e8885d01ed76919f3152caa160f90949c03efc6a3748865aaf4beb2737c7a4a",
        }
        vendored_doc = (vdir / "VENDORED.md").read_text(encoding="utf-8")
        for filename, digest in expected.items():
            actual = hashlib.sha256((vdir / filename).read_bytes()).hexdigest()
            self.assertEqual(actual, digest, filename)
            self.assertIn(digest, vendored_doc)

    def test_missing_or_corrupt_verifier_reports_clean_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            empty_dir = Path(td)
            ok, reason = signature_verify.check_verifiers_available(vendor_dir=empty_dir)
            self.assertFalse(ok)
            self.assertIsNotNone(reason)
            with self.assertRaises(signature_verify.VerifierUnavailableError):
                signature_verify.verify_ed25519(b"\x00" * 32, b"msg", b"\x00" * 64, vendor_dir=empty_dir)

            (empty_dir / "ed25519.py").write_text("def broken(:\n", encoding="utf-8")
            with self.assertRaises(signature_verify.VerifierUnavailableError):
                signature_verify.verify_ed25519(b"\x00" * 32, b"msg", b"\x00" * 64, vendor_dir=empty_dir)

    def test_zero_import_overhead_on_startup_and_isolated_mode(self) -> None:
        # In an isolated Python process (-I) with empty PATH (no external crypto
        # tools), importing self_update and mcp_server must not import the
        # vendored verifiers, while explicit verification still succeeds.
        code = (
            "import sys; sys.path.insert(0, %r); "
            "import self_update, mcp_server; "
            "loaded = [m for m in sys.modules if 'mldsa' in m or 'ed25519' in m or 'signature_verify' in m]; "
            "assert not loaded, f'unexpected eager imports: {loaded}'; "
            "import signature_verify; "
            "ok, err = signature_verify.check_verifiers_available(); "
            "assert ok, err; "
            "assert signature_verify.verify_ed25519("
            "bytes.fromhex('d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a'), "
            "b'', "
            "bytes.fromhex('e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b')"
            "); "
            "print('OK')"
        ) % (str(SCRIPTS_DIR),)
        env = {"PATH": "", "HOME": str(SCRIPTS_DIR.parent)}
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertEqual(proc.stdout.strip(), "OK")


if __name__ == "__main__":
    unittest.main()
