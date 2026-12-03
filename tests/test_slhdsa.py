#!/usr/bin/env python3
"""Tests for opt/luckfox/secure-boot/slhdsa.py (FIPS 205 SLH-DSA-SHA2-128s/f).

Known-answer tests come from NIST's own ACVP-Server FIPS 205 vectors:

  https://github.com/usnistgov/ACVP-Server/tree/c719d09ba78c58c8a2083f0967c23fafb2e088bc/gen-val/json-files
    SLH-DSA-keyGen-FIPS205/internalProjection.json  sha256 37e3005b...6e8592
    SLH-DSA-sigGen-FIPS205/internalProjection.json  sha256 88ebee9d...693347
    SLH-DSA-sigVer-FIPS205/internalProjection.json  sha256 fc63f098...c092d0

tests/vectors/slhdsa_acvp_sha2_128.json.gz is a deterministic extract of the
SHA2-128s/128f groups (see tests/vectors/make_slhdsa_acvp.py, which checks the
upstream hashes and reproduces the extract byte for byte). Its own SHA-256 is
pinned below.

  * default            every keyGen and sigVer case in the extract, every 128f
                       sigGen case, the first 128s sigGen case of each group
  * SLHDSA_KAT_ALL=1   every case in the extract
  * SLHDSA_ACVP_DIR=D  additionally every SHA2-128s/f case in the FULL upstream
                       files in D (keyGen.json, sigGen.json, sigVer.json),
                       after checking their pinned SHA-256 (~1 min)
"""
import gzip, hashlib, json, os, sys, unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "opt", "luckfox", "secure-boot"))
sys.path.insert(0, os.path.join(REPO, "tests", "vectors"))
import slhdsa as S                 # noqa: E402
import make_slhdsa_acvp as M       # noqa: E402

VECTORS = os.path.join(REPO, "tests", "vectors", "slhdsa_acvp_sha2_128.json.gz")
VECTORS_SHA256 = "c0fe09d2120b169af341abe8ccf2364a9e4d6865e60abf3a322dec808ca59243"
ACVP_COMMIT = "c719d09ba78c58c8a2083f0967c23fafb2e088bc"
UPSTREAM_SHA256 = {
    "keyGen": "37e3005b8c9592ea602157e46eb7d9cd17d95455b9c5fc0c1a1a4726609c8592",
    "sigGen": "88ebee9d9aa95a38cd4ecf6c0bb63668782c3af9a931acbcd6364f86e6693347",
    "sigVer": "fc63f0985992bad1e68d24a74b3eec2b82199b4a94b06ba7195b61c44ec092d0",
}


def _hex(t, k):
    return bytes.fromhex(t.get(k, ""))


def run_keygen(g, t):
    sk, pk = S.keygen(_hex(t, "skSeed"), _hex(t, "skPrf"), _hex(t, "pkSeed"), g["parameterSet"])
    return sk == _hex(t, "sk") and pk == _hex(t, "pk")


def run_siggen(g, t):
    p, sk, m = g["parameterSet"], _hex(t, "sk"), _hex(t, "message")
    addrnd = None if g["deterministic"] else _hex(t, "additionalRandomness")
    if g["signatureInterface"] == "internal":
        sig = S.sign_internal(m, sk, addrnd, p)
    elif g["preHash"] == "pure":
        sig = S.sign(sk, m, _hex(t, "context"), addrnd, p)
    else:
        sig = S.hash_sign(sk, m, t["hashAlg"], _hex(t, "context"), addrnd, p)
    return sig == _hex(t, "signature")


def run_sigver(g, t):
    p, pk, m, sig = g["parameterSet"], _hex(t, "pk"), _hex(t, "message"), _hex(t, "signature")
    if g["signatureInterface"] == "internal":
        ok = S.verify_internal(m, sig, pk, p)
    elif g["preHash"] == "pure":
        ok = S.verify(pk, m, sig, _hex(t, "context"), p)
    else:
        ok = S.hash_verify(pk, m, sig, t["hashAlg"], _hex(t, "context"), p)
    return ok == t["testPassed"]


RUN = {"keyGen": run_keygen, "sigGen": run_siggen, "sigVer": run_sigver}


class Kat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(VECTORS, "rb") as f:
            raw = f.read()
        cls.sha = hashlib.sha256(raw).hexdigest()
        cls.v = json.loads(gzip.decompress(raw))

    def _run(self, mode, select=lambda g, i: True):
        n = 0
        for g in self.v[mode]:
            for i, t in enumerate(g["tests"]):
                if not select(g, i):
                    continue
                with self.subTest(mode=mode, tcId=t["tcId"], p=g["parameterSet"]):
                    self.assertTrue(RUN[mode](g, t), "%s tcId %d" % (mode, t["tcId"]))
                n += 1
        return n

    def test_vector_file_is_the_pinned_one(self):
        self.assertEqual(self.sha, VECTORS_SHA256)
        self.assertEqual(self.v["source"]["commit"], ACVP_COMMIT)
        self.assertEqual(self.v["source"]["sha256"], UPSTREAM_SHA256)
        # the generator script pins the same upstream (it is what rebuilds the file)
        self.assertEqual(M.COMMIT, ACVP_COMMIT)
        self.assertEqual(M.UPSTREAM_SHA256, UPSTREAM_SHA256)

    def test_both_parameter_sets_present(self):
        for mode in RUN:
            self.assertEqual({g["parameterSet"] for g in self.v[mode]},
                             {"SLH-DSA-SHA2-128s", "SLH-DSA-SHA2-128f"}, mode)

    def test_keygen(self):
        self.assertEqual(self._run("keyGen"), 20)

    def test_sigver(self):
        # every distinct NIST failure reason (modified R / SIGFORS / SIGHT /
        # message, too small, too large) plus the valid cases
        self.assertGreaterEqual(self._run("sigVer"), 40)

    def test_siggen(self):
        everything = os.environ.get("SLHDSA_KAT_ALL") == "1"
        n = self._run("sigGen", lambda g, i: everything or i == 0
                      or g["parameterSet"].endswith("128f"))
        # deterministic + hedged, internal + pure + pre-hash, both sets
        self.assertGreaterEqual(n, 18)


@unittest.skipUnless(os.environ.get("SLHDSA_ACVP_DIR"), "set SLHDSA_ACVP_DIR to run the full NIST set")
class FullAcvp(unittest.TestCase):
    def test_every_sha2_128_case(self):
        d = os.environ["SLHDSA_ACVP_DIR"]
        for mode in RUN:
            with open(os.path.join(d, mode + ".json"), "rb") as f:
                raw = f.read()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), UPSTREAM_SHA256[mode], mode)
            for g in json.loads(raw)["testGroups"]:
                if g["parameterSet"] not in S.PARAMS:
                    continue
                for t in g["tests"]:
                    with self.subTest(mode=mode, tcId=t["tcId"]):
                        self.assertTrue(RUN[mode](g, t))


class Behaviour(unittest.TestCase):
    ENT = bytes(range(48))

    @classmethod
    def setUpClass(cls):
        cls.sk, cls.pk = S.keygen_from_entropy(cls.ENT)
        cls.msg = hashlib.sha256(b"a FIT region digest").digest()
        cls.sig = S.sign(cls.sk, cls.msg, b"ctx")

    def test_sizes(self):
        self.assertEqual(S.PARAMS["SLH-DSA-SHA2-128s"].sig_bytes, 7856)
        self.assertEqual(S.PARAMS["SLH-DSA-SHA2-128f"].sig_bytes, 17088)
        self.assertEqual((len(self.sk), len(self.pk), len(self.sig)), (64, 32, 7856))

    def test_entropy_split_is_skseed_skprf_pkseed(self):
        e = self.ENT
        self.assertEqual(S.keygen(e[:16], e[16:32], e[32:]), (self.sk, self.pk))
        self.assertEqual(self.pk[:16], e[32:])
        with self.assertRaises(S.SlhDsaError):
            S.keygen_from_entropy(e[:47])

    def test_deterministic(self):
        self.assertEqual(S.sign(self.sk, self.msg, b"ctx"), self.sig)
        self.assertEqual(S.keygen_from_entropy(self.ENT), (self.sk, self.pk))

    def test_hedged_differs_but_verifies(self):
        s2 = S.sign(self.sk, self.msg, b"ctx", addrnd=b"\x01" * 16)
        self.assertNotEqual(s2, self.sig)
        self.assertTrue(S.verify(self.pk, self.msg, s2, b"ctx"))

    def test_verify_and_tamper(self):
        self.assertTrue(S.verify(self.pk, self.msg, self.sig, b"ctx"))
        for bit in (0, 7, 8 * 31 + 3):             # flipped message (digest) bits
            m = bytearray(self.msg)
            m[bit // 8] ^= 1 << (bit % 8)
            self.assertFalse(S.verify(self.pk, bytes(m), self.sig, b"ctx"), bit)
        # a bit in R, in SIG_FORS, in the first and in the last XMSS layer
        for off in (0, 16 + 5, 16 + 14 * 13 * 16 + 3, len(self.sig) - 1):
            s = bytearray(self.sig)
            s[off] ^= 0x01
            self.assertFalse(S.verify(self.pk, self.msg, bytes(s), b"ctx"), off)
        self.assertFalse(S.verify(self.pk, self.msg, self.sig, b"other"))
        self.assertFalse(S.verify(self.pk, self.msg, self.sig[:-1], b"ctx"))
        self.assertFalse(S.verify(self.pk, self.msg, self.sig + b"\x00", b"ctx"))
        pk2 = bytearray(self.pk)
        pk2[-1] ^= 1
        self.assertFalse(S.verify(bytes(pk2), self.msg, self.sig, b"ctx"))


if __name__ == "__main__":
    unittest.main()
