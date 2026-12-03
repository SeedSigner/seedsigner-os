#!/usr/bin/env python3
"""Tests for the hybrid SLH-DSA signature in fitsign.py (pq-* subcommands).

Uses the synthetic FIT from test_fitsign.py and the committed RSA dev key. The
PQ key is derived from fixed 48-byte entropy, as a BIP85 child would be.
"""
import os, sys, struct, hashlib, shutil, tempfile, unittest, importlib.util, contextlib, io
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SB = os.path.join(REPO, "opt", "luckfox", "secure-boot")
sys.path.insert(0, SB)
_spec = importlib.util.spec_from_file_location(
    "test_fitsign", os.path.join(REPO, "tests", "test_fitsign.py"))
tf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tf)
fs = tf.fs
import slhdsa                      # noqa: E402
from rkloader import load_privkey, load_pubkey   # noqa: E402

PQ_SK, PQ_PK = slhdsa.keygen_from_entropy(bytes.fromhex("5e" * 48))
RSA_N, _E, RSA_D = load_privkey(tf.DEV_KEY)


def rsa_sign(buf):
    fs.sign_buf(buf, RSA_N, RSA_D)
    return buf


def pq_sign(buf):
    fs.pq_sign_buf(buf, PQ_SK)
    return buf


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = fs.main(list(argv))
    return rc, out.getvalue()


class Hybrid(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="fitsign-pq-")
        cls.plain = rsa_sign(tf.build_fit())                    # RSA only, no PQ node
        cls.prepared = fs.pq_prepare(bytearray(cls.plain))      # empty PQ node
        cls.pq_then_rsa = rsa_sign(pq_sign(bytearray(cls.prepared)))
        cls.rsa_then_pq = pq_sign(rsa_sign(bytearray(cls.prepared)))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def path(self, name, data):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    # --- a FIT without the node is untouched ---------------------------------

    def test_fit_without_pq_node_is_accepted_unchanged(self):
        buf = bytearray(self.plain)
        self.assertIsNone(fs._pq_node(buf))
        self.assertEqual(fs.pq_problems(buf, PQ_PK), [])          # optional: fine
        self.assertNotEqual(fs.pq_problems(buf, PQ_PK, required=True), [])
        self.assertTrue(fs.verify_buf(buf, RSA_N))
        if hasattr(fs, "verify_full"):
            self.assertEqual(fs.verify_full(buf, RSA_N), (True, []))
        self.assertEqual(run("verify", self.path("plain.img", buf), "--pubkey", tf.DEV_PUB)[0], 0)

    # --- the node itself -----------------------------------------------------

    def test_prepare_adds_the_node_and_moves_payloads_intact(self):
        pq = fs.fdt_props(self.prepared)[fs.PQ_NODE]
        self.assertEqual(pq["algo"][0], b"slh-dsa-sha2-128s\x00")
        self.assertEqual(pq["value"][0], b"\x00" * 7856)
        old, new = fs._image_payloads(self.plain), fs._image_payloads(self.prepared)
        self.assertEqual(old.keys(), new.keys())
        for name in old:
            (p0, s0, _), (p1, s1, _) = old[name], new[name]
            self.assertEqual(s0, s1)
            self.assertEqual(p1 % fs.PAYLOAD_ALIGN, p0 % fs.PAYLOAD_ALIGN)
            self.assertGreaterEqual(p1, fs.fdt_header(self.prepared)["totalsize"])
            self.assertEqual(bytes(self.prepared[p1:p1 + s1]), bytes(self.plain[p0:p0 + s0]))
        self.assertEqual(fs.rehash_buf(bytearray(self.prepared)), 0)   # hashes still match
        with self.assertRaises(fs.FitError):
            fs.pq_prepare(bytearray(self.prepared))                    # only once

    def test_node_structure_is_signed_but_its_properties_are_not(self):
        # adding the node changes the digest (so stripping it later breaks RSA) ...
        self.assertNotEqual(fs.signed_digest(self.plain), fs.signed_digest(self.prepared))
        self.assertFalse(fs.verify_buf(bytearray(self.prepared), RSA_N))
        # ... but nothing inside it is covered
        buf = bytearray(self.pq_then_rsa)
        d = fs.signed_digest(buf)
        raw, off = fs.fdt_props(buf)[fs.PQ_NODE]["value"]
        buf[off:off + len(raw)] = b"\xa5" * len(raw)
        self.assertEqual(fs.signed_digest(buf), d)
        self.assertTrue(fs.verify_buf(buf, RSA_N))
        for a, b in fs.signed_regions(buf):
            self.assertFalse(a < off + len(raw) and off < b, "value overlaps region %x-%x" % (a, b))

    def test_passes_the_configuration_binding_rules(self):
        buf = bytearray(self.pq_then_rsa)
        # a grandchild of /configurations, no unit address, conf still hashed
        self.assertNotIn("@", fs.PQ_NODE)
        self.assertEqual(fs.PQ_NODE.count("/"), 3)
        hashed = fs.signature_node(buf)["hashed-nodes"][0].split(b"\x00")
        self.assertIn(b"/configurations/conf", hashed)
        self.assertNotIn(fs.PQ_NODE.encode(), hashed)
        # U-Boot checks every conf subnode whose name STARTS with "signature"
        self.assertFalse(fs.PQ_NODE.rsplit("/", 1)[1].startswith("signature"))
        if hasattr(fs, "binding_problems"):
            self.assertEqual(fs.binding_problems(buf), [])
            self.assertEqual(fs.verify_full(buf, RSA_N), (True, []))

    # --- hybrid round trip, order and determinism -----------------------------

    def test_roundtrip_both_signatures_verify(self):
        buf = bytearray(self.pq_then_rsa)
        self.assertTrue(fs.verify_buf(buf, RSA_N))
        self.assertEqual(fs.pq_problems(buf, PQ_PK, required=True), [])
        img = self.path("hybrid.img", buf)
        pub = self.path("pq.pub", PQ_PK)
        rc, out = run("pq-verify", img, "--pq-pubkey", pub, "--pubkey", tf.DEV_PUB)
        self.assertEqual(rc, 0, out)
        rc, out = run("info", img)
        self.assertIn("pq-signature   : slh-dsa-sha2-128s, 7856 bytes", out)

    def test_signing_order_does_not_matter(self):
        self.assertEqual(bytes(self.pq_then_rsa), bytes(self.rsa_then_pq))

    def test_signing_is_byte_reproducible(self):
        again = rsa_sign(pq_sign(fs.pq_prepare(rsa_sign(tf.build_fit()))))
        self.assertEqual(bytes(again), bytes(self.pq_then_rsa))
        self.assertEqual(bytes(pq_sign(bytearray(self.pq_then_rsa))), bytes(self.pq_then_rsa))

    def test_cli_sign_matches_library(self):
        img = self.path("cli.img", self.plain)
        key = self.path("pq.key", PQ_SK.hex().encode())          # hex spelling accepted
        rc, out = run("pq-sign", img, "--pq-key", key, "--key", tf.DEV_KEY)
        self.assertEqual(rc, 0, out)
        with open(img, "rb") as f:
            self.assertEqual(f.read(), bytes(self.pq_then_rsa))

    def test_airgap_digest_and_splice(self):
        img = self.path("airgap.img", rsa_sign(bytearray(self.prepared)))
        rc, out = run("pq-digest", img)
        self.assertEqual(rc, 0, out)
        d = bytes.fromhex(out.strip())
        self.assertEqual(d, fs.signed_digest(self.prepared))     # the RSA digest
        sig = self.path("pq.sig", slhdsa.sign(PQ_SK, d, fs.PQ_CTX))   # "on the card"
        pub = self.path("pq2.pub", PQ_PK)
        rc, out = run("pq-sign", img, "--sig", sig, "--pq-pubkey", pub)
        self.assertEqual(rc, 0, out)
        with open(img, "rb") as f:
            self.assertEqual(f.read(), bytes(self.pq_then_rsa))
        self.assertNotEqual(run("pq-digest", self.path("np.img", self.plain))[0], 0)

    def test_splice_refuses_a_bad_signature(self):
        img = self.path("bad.img", self.prepared)
        sig = self.path("bad.sig", b"\x01" * 7856)
        rc, _ = run("pq-sign", img, "--sig", sig, "--pq-pubkey", self.path("p.pub", PQ_PK))
        self.assertNotEqual(rc, 0)

    # --- tamper detection ---------------------------------------------------

    def test_flipped_digest_bit_fails(self):
        buf = bytearray(self.pq_then_rsa)
        sig = fs.fdt_props(buf)[fs.PQ_NODE]["value"][0]
        d = bytearray(fs.signed_digest(buf))
        d[17] ^= 0x10
        self.assertFalse(slhdsa.verify(PQ_PK, bytes(d), sig, fs.PQ_CTX))
        # and through the image: one bit of a hashed property (the payload hash)
        _, off = fs.fdt_props(buf)["/images/kernel/hash"]["value"]
        buf[off] ^= 0x01
        self.assertEqual(fs.pq_problems(buf, PQ_PK, required=True),
                         ["SLH-DSA signature does not verify"])
        self.assertFalse(fs.verify_buf(buf, RSA_N))

    def test_flipped_signature_bit_fails_pq_only(self):
        for at in (0, 3000, 7855):
            buf = bytearray(self.pq_then_rsa)
            _, off = fs.fdt_props(buf)[fs.PQ_NODE]["value"]
            buf[off + at] ^= 0x80
            self.assertNotEqual(fs.pq_problems(buf, PQ_PK, required=True), [], at)
            self.assertTrue(fs.verify_buf(buf, RSA_N))          # independent halves
            rc, _ = run("pq-verify", self.path("t.img", buf), "--pq-pubkey",
                        self.path("t.pub", PQ_PK), "--pubkey", tf.DEV_PUB)
            self.assertEqual(rc, 2)

    def test_wrong_key_and_wrong_context_fail(self):
        buf = bytearray(self.pq_then_rsa)
        _, other = slhdsa.keygen_from_entropy(bytes(48))
        self.assertNotEqual(fs.pq_problems(buf, other, required=True), [])
        sig = fs.fdt_props(buf)[fs.PQ_NODE]["value"][0]
        self.assertFalse(slhdsa.verify(PQ_PK, fs.signed_digest(buf), sig, b""))

    def test_rsa_without_pq_on_a_prepared_image_is_caught(self):
        buf = rsa_sign(bytearray(self.prepared))                  # PQ value left empty
        self.assertTrue(fs.verify_buf(buf, RSA_N))
        self.assertNotEqual(fs.pq_problems(buf, PQ_PK), [])       # present => checked

    def test_bad_algo_and_hashed_pq_node_are_refused(self):
        buf = bytearray(self.pq_then_rsa)
        _, off = fs.fdt_props(buf)[fs.PQ_NODE]["algo"]
        buf[off:off + 4] = b"xxxx"
        self.assertNotEqual(fs.pq_problems(buf, PQ_PK), [])
        # listing the PQ node in hashed-nodes would make the signatures circular
        real = fs.signature_node(self.pq_then_rsa)
        fake = dict(real, **{"hashed-nodes": (real["hashed-nodes"][0] + fs.PQ_NODE.encode()
                                              + b"\x00", 0)})
        with mock.patch.object(fs, "signature_node", lambda b: fake):
            with self.assertRaises(fs.FitError):
                fs.pq_message(bytearray(self.pq_then_rsa))

    def test_canonicalise_zeroes_the_pq_value(self):
        img = self.path("canon.img", self.pq_then_rsa)
        self.assertEqual(run("canonicalise", img)[0], 0)
        with open(img, "rb") as f:
            buf = bytearray(f.read())
        self.assertEqual(fs.fdt_props(buf)[fs.PQ_NODE]["value"][0], b"\x00" * 7856)
        self.assertEqual(fs.signed_digest(buf), fs.signed_digest(self.pq_then_rsa))

    def test_rockchip_totalsize_and_partition_padding(self):
        """Root /totalsize (Rockchip) plus zero padding past it, as uboot.img is
        padded to its partition: the growth moves the payload and /totalsize up
        by the same 0x200-aligned delta and is absorbed by the padding."""
        part = 0x10000
        buf = rsa_sign(build_rk_fit(part))
        out = fs.pq_prepare(buf)
        self.assertEqual(len(out), part)
        t0, t1 = rk_totalsize(buf), rk_totalsize(out)
        (p0, s0, _), (p1, s1, _) = fs._image_payloads(buf)["kernel"], fs._image_payloads(out)["kernel"]
        self.assertEqual(t1 - t0, p1 - p0)
        self.assertEqual((p1 - p0) % fs.PAYLOAD_ALIGN, 0)
        self.assertEqual(bytes(out[p1:p1 + s1]), bytes(buf[p0:p0 + s0]))
        self.assertEqual(t1 - (p1 + s1), t0 - (p0 + s0))           # same tail
        self.assertFalse(any(out[p1 + s1:]))
        rsa_sign(pq_sign(out))
        self.assertTrue(fs.verify_buf(out, RSA_N))
        self.assertEqual(fs.pq_problems(out, PQ_PK, required=True), [])


def build_rk_fit(part, payload=b"KERNEL" * 40):
    """Like test_fitsign.build_fit, plus a root /totalsize and partition padding."""
    f = tf.Fdt()
    f.begin("")
    f.prop("totalsize", struct.pack(">I", 0))
    f.begin("images")
    f.begin("kernel")
    f.prop("data-size", struct.pack(">I", len(payload)))
    f.prop("data-position", struct.pack(">I", 0))
    f.begin("hash")
    f.prop("algo", b"sha256\x00")
    f.prop("value", hashlib.sha256(payload).digest())
    f.end()
    f.end()
    f.end()
    f.begin("configurations")
    f.prop("default", b"conf\x00")
    f.begin("conf")
    f.prop("kernel", b"kernel\x00")
    prefix = len(f.strings)
    f.begin("signature")
    f.prop("algo", b"sha256,rsa2048\x00")
    f.prop("padding", b"pss\x00")
    f.prop("hashed-nodes", b"\x00".join([b"/", b"/configurations", b"/configurations/conf",
                                         b"/images/kernel", b"/images/kernel/hash"]) + b"\x00")
    f.prop("hashed-strings", struct.pack(">II", 0, prefix))
    f.prop("value", b"\x00" * 256)
    f.end()
    f.end()
    f.end()
    f.end()
    blob = f.finish()
    pos = fs._align(len(blob))
    buf = blob + b"\x00" * (pos - len(blob)) + bytearray(payload)
    props = fs.fdt_props(buf)
    struct.pack_into(">I", buf, props["/images/kernel"]["data-position"][1], pos)
    total = fs._align(len(buf)) + 0xc00
    struct.pack_into(">I", buf, props["/"]["totalsize"][1], total)
    return buf + b"\x00" * (part - len(buf))


def rk_totalsize(buf):
    return struct.unpack(">I", fs.fdt_props(buf)["/"]["totalsize"][0])[0]


if __name__ == "__main__":
    unittest.main()
