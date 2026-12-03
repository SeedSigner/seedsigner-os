#!/usr/bin/env python3
"""slhdsa.py - SLH-DSA (FIPS 205) for the SHA2 category-1 parameter sets.

A pure-stdlib implementation of SLH-DSA-SHA2-128s and SLH-DSA-SHA2-128f, the
stateless hash-based signature standardised in FIPS 205 (August 2024). It is
the post-quantum half of a HYBRID signature (see fitsign.py `pq-sign`): it is
only ever used alongside the existing RSA-PSS / Ed25519 signatures, never in
place of them, so a bug here can cost availability, never the classical
guarantee.

WHY SLH-DSA, AND WHY STATELESS. Its security rests on SHA-256 alone (no
lattices, no new number theory). Stateful hash signatures (LMS/XMSS) were
rejected: the key is re-derived from a BIP85 seed and may sign on more than one
device, and re-using a one-time-key index there is a total break. SLH-DSA has
no state to lose.

KEYS FROM A SEED. FIPS 205 key generation takes three n-byte seeds (SK.seed,
SK.prf, PK.seed). keygen_from_entropy() splits 3n = 48 bytes of entropy (e.g. a
BIP85-derived 48-byte HEX child) into them in that order, so the same entropy
always yields the same key pair on any device.

DETERMINISTIC SIGNING. sign() defaults to the FIPS 205 deterministic variant
(opt_rand = PK.seed), so the same key, message and context always produce the
same signature bytes - which is what keeps a signed build reproducible.

VALIDATED against the NIST ACVP-Server FIPS 205 vectors (keyGen, sigGen,
sigVer), see tests/test_slhdsa.py. Do not change this file without re-running
them.

NOT CONSTANT-TIME. Python cannot promise that; this is for an offline signing
host or an air-gapped device, not for a network-facing service.

  keygen  --entropy-hex <96 hex> | --entropy-file <f>  -o <prefix>
          [--params SLH-DSA-SHA2-128s]   writes <prefix>.key (64 B) + .pub (32 B)
  pubkey  <key>                          print the public key (hex)
  sign    <key> <msg-file> [-o <sig>] [--ctx <hex>]
  verify  <pub> <msg-file> <sig> [--ctx <hex>]

Exit codes: 0 ok, 1 usage/IO, 2 verification failed.
"""
import argparse
import hashlib
import hmac
import struct
import sys

__all__ = ["PARAMS", "keygen", "keygen_from_entropy", "sign", "verify",
           "sign_internal", "verify_internal", "hash_sign", "hash_verify",
           "public_key", "SlhDsaError"]


class SlhDsaError(ValueError):
    pass


# --- parameter sets (FIPS 205 Table 2) --------------------------------------

class Params:
    __slots__ = ("name", "n", "h", "d", "hp", "a", "k", "lg_w", "m",
                 "w", "len1", "len2", "len", "sig_bytes")

    def __init__(self, name, n, h, d, hp, a, k, lg_w, m):
        self.name, self.n, self.h, self.d, self.hp = name, n, h, d, hp
        self.a, self.k, self.lg_w, self.m = a, k, lg_w, m
        self.w = 1 << lg_w
        self.len1 = (8 * n + lg_w - 1) // lg_w                       # eq. 5.1
        self.len2 = ((self.len1 * (self.w - 1)).bit_length() - 1) // lg_w + 1  # eq. 5.3
        self.len = self.len1 + self.len2
        self.sig_bytes = n * (1 + k * (1 + a) + h + d * self.len)


PARAMS = {
    "SLH-DSA-SHA2-128s": Params("SLH-DSA-SHA2-128s", 16, 63, 7, 9, 12, 14, 4, 30),
    "SLH-DSA-SHA2-128f": Params("SLH-DSA-SHA2-128f", 16, 66, 22, 3, 6, 33, 4, 34),
}
DEFAULT = "SLH-DSA-SHA2-128s"

# ADRS types (FIPS 205 §4.2)
WOTS_HASH, WOTS_PK, TREE, FORS_TREE, FORS_ROOTS, WOTS_PRF, FORS_PRF = range(7)


def _params(p):
    if isinstance(p, Params):
        return p
    try:
        return PARAMS[p]
    except KeyError:
        raise SlhDsaError("unsupported parameter set %r (have: %s)"
                          % (p, ", ".join(sorted(PARAMS))))


def _adrs(layer, tree, typ, w1=0, w2=0, w3=0):
    """ADRS^c, the 22-byte compressed address the SHA2 instantiation hashes
    (FIPS 205 §11.2): layer (1 B) || tree (low 8 B) || type (1 B) || 3 words."""
    return struct.pack(">BQBIII", layer, tree, typ, w1, w2, w3)


def _base_2b(x, b, out_len):
    """FIPS 205 Algorithm 4."""
    out, total, bits, i = [], 0, 0, 0
    mask = (1 << b) - 1
    for _ in range(out_len):
        while bits < b:
            total = (total << 8) | x[i]
            i += 1
            bits += 8
        bits -= b
        out.append((total >> bits) & mask)
    return out


def _mgf1_sha256(seed, length):
    out = b""
    c = 0
    while len(out) < length:
        out += hashlib.sha256(seed + c.to_bytes(4, "big")).digest()
        c += 1
    return out[:length]


# --- the tweakable hash context ---------------------------------------------

class _Ctx:
    """One (parameter set, PK.seed) pair. F, H, T_l and PRF all start with
    SHA-256(PK.seed || 0^(64-n)), exactly one compression block, so it is
    hashed once and copied (FIPS 205 §11.2.1 for n = 16)."""

    def __init__(self, p, pk_seed, sk_seed=None):
        self.p, self.n = p, p.n
        self.pk_seed, self.sk_seed = pk_seed, sk_seed
        self._st = hashlib.sha256(pk_seed + b"\x00" * (64 - p.n))

    def th(self, adrs_c, m):
        """F / H / T_l / PRF: Trunc_n(SHA-256(PK.seed || pad || ADRS^c || m))."""
        h = self._st.copy()
        h.update(adrs_c + m)
        return h.digest()[:self.n]

    # --- WOTS+ (FIPS 205 §5) ---------------------------------------------

    def _chain(self, x, start, steps, prefix):
        """Algorithm 5; prefix = ADRS^c minus its final (hash address) word."""
        st, n = self._st, self.n
        for j in range(start, start + steps):
            h = st.copy()
            h.update(prefix + j.to_bytes(4, "big") + x)
            x = h.digest()[:n]
        return x

    def wots_pkgen(self, layer, tree, kp):
        """Algorithm 6."""
        p = self.p
        w1 = p.w - 1
        tmp = []
        for i in range(p.len):
            sk = self.th(_adrs(layer, tree, WOTS_PRF, kp, i, 0), self.sk_seed)
            tmp.append(self._chain(sk, 0, w1, _adrs(layer, tree, WOTS_HASH, kp, i, 0)[:-4]))
        return self.th(_adrs(layer, tree, WOTS_PK, kp), b"".join(tmp))

    def _wots_msg(self, m):
        p = self.p
        msg = _base_2b(m, p.lg_w, p.len1)
        csum = sum(p.w - 1 - x for x in msg)
        csum <<= (8 - (p.len2 * p.lg_w) % 8) % 8
        return msg + _base_2b(csum.to_bytes((p.len2 * p.lg_w + 7) // 8, "big"),
                              p.lg_w, p.len2)

    def wots_sign(self, m, layer, tree, kp):
        """Algorithm 7."""
        out = []
        for i, mi in enumerate(self._wots_msg(m)):
            sk = self.th(_adrs(layer, tree, WOTS_PRF, kp, i, 0), self.sk_seed)
            out.append(self._chain(sk, 0, mi, _adrs(layer, tree, WOTS_HASH, kp, i, 0)[:-4]))
        return b"".join(out)

    def wots_pk_from_sig(self, sig, m, layer, tree, kp):
        """Algorithm 8."""
        n, w1 = self.n, self.p.w - 1
        tmp = []
        for i, mi in enumerate(self._wots_msg(m)):
            tmp.append(self._chain(sig[i * n:(i + 1) * n], mi, w1 - mi,
                                   _adrs(layer, tree, WOTS_HASH, kp, i, 0)[:-4]))
        return self.th(_adrs(layer, tree, WOTS_PK, kp), b"".join(tmp))

    # --- XMSS (FIPS 205 §6) ----------------------------------------------

    def xmss_tree(self, layer, tree, idx=0):
        """Every leaf of one XMSS tree, then every level: (auth path of `idx`,
        root). Equivalent to Algorithms 9 (xmss_node) and 10 (xmss_sign's AUTH)
        but builds each node exactly once."""
        hp = self.p.hp
        level = [self.wots_pkgen(layer, tree, i) for i in range(1 << hp)]
        auth = []
        for z in range(1, hp + 1):
            auth.append(level[(idx >> (z - 1)) ^ 1])
            level = [self.th(_adrs(layer, tree, TREE, 0, z, i),
                             level[2 * i] + level[2 * i + 1])
                     for i in range(len(level) // 2)]
        return auth, level[0]

    def xmss_pk_from_sig(self, idx, sig, m, layer, tree):
        """Algorithm 11."""
        p, n = self.p, self.n
        wl = p.len * n
        node = self.wots_pk_from_sig(sig[:wl], m, layer, tree, idx)
        auth = sig[wl:]
        ti = idx
        for k in range(p.hp):
            a = auth[k * n:(k + 1) * n]
            if (idx >> k) & 1 == 0:
                ti >>= 1
                node = self.th(_adrs(layer, tree, TREE, 0, k + 1, ti), node + a)
            else:
                ti = (ti - 1) >> 1
                node = self.th(_adrs(layer, tree, TREE, 0, k + 1, ti), a + node)
        return node

    # --- hypertree (FIPS 205 §7) -----------------------------------------

    def ht_sign(self, m, idx_tree, idx_leaf):
        """Algorithm 12. The root of each layer falls out of building its tree,
        so xmss_pk_from_sig (which the spec calls here) is not needed."""
        p = self.p
        out = []
        mask = (1 << p.hp) - 1
        for j in range(p.d):
            auth, root = self.xmss_tree(j, idx_tree, idx_leaf)
            out.append(self.wots_sign(m, j, idx_tree, idx_leaf) + b"".join(auth))
            m = root
            idx_leaf, idx_tree = idx_tree & mask, idx_tree >> p.hp
        return b"".join(out)

    def ht_verify(self, m, sig, idx_tree, idx_leaf, pk_root):
        """Algorithm 13."""
        p = self.p
        xl = (p.len + p.hp) * p.n
        mask = (1 << p.hp) - 1
        node = m
        for j in range(p.d):
            node = self.xmss_pk_from_sig(idx_leaf, sig[j * xl:(j + 1) * xl], node, j, idx_tree)
            idx_leaf, idx_tree = idx_tree & mask, idx_tree >> p.hp
        return hmac.compare_digest(node, pk_root)

    # --- FORS (FIPS 205 §8) ----------------------------------------------

    def fors_sign(self, md, idx_tree, kp):
        """Algorithms 14-16 (fors_skGen, fors_node, fors_sign), building each
        FORS tree level by level."""
        p = self.p
        out = []
        for i, ix in enumerate(_base_2b(md, p.a, p.k)):
            base = i << p.a
            sks = [self.th(_adrs(0, idx_tree, FORS_PRF, kp, 0, base + t), self.sk_seed)
                   for t in range(1 << p.a)]
            out.append(sks[ix])
            level = [self.th(_adrs(0, idx_tree, FORS_TREE, kp, 0, base + t), s)
                     for t, s in enumerate(sks)]
            for z in range(1, p.a + 1):
                out.append(level[(ix >> (z - 1)) ^ 1])
                zb = i << (p.a - z)
                level = [self.th(_adrs(0, idx_tree, FORS_TREE, kp, z, zb + t),
                                 level[2 * t] + level[2 * t + 1])
                         for t in range(len(level) // 2)]
        return b"".join(out)

    def fors_pk_from_sig(self, sig, md, idx_tree, kp):
        """Algorithm 17."""
        p, n = self.p, self.n
        roots = []
        step = (p.a + 1) * n
        for i, ix in enumerate(_base_2b(md, p.a, p.k)):
            part = sig[i * step:(i + 1) * step]
            ti = (i << p.a) + ix
            node = self.th(_adrs(0, idx_tree, FORS_TREE, kp, 0, ti), part[:n])
            for j in range(p.a):
                a = part[(j + 1) * n:(j + 2) * n]
                if (ix >> j) & 1 == 0:
                    ti >>= 1
                    node = self.th(_adrs(0, idx_tree, FORS_TREE, kp, j + 1, ti), node + a)
                else:
                    ti = (ti - 1) >> 1
                    node = self.th(_adrs(0, idx_tree, FORS_TREE, kp, j + 1, ti), a + node)
            roots.append(node)
        return self.th(_adrs(0, idx_tree, FORS_ROOTS, kp), b"".join(roots))


# --- message hashing (FIPS 205 §11.2.1, n = 16) ------------------------------

def _h_msg(p, r, pk_seed, pk_root, m):
    return _mgf1_sha256(r + pk_seed + hashlib.sha256(r + pk_seed + pk_root + m).digest(), p.m)


def _prf_msg(p, sk_prf, opt_rand, m):
    return hmac.new(sk_prf, opt_rand + m, hashlib.sha256).digest()[:p.n]


def _split_digest(p, digest):
    """The md / idx_tree / idx_leaf split of Algorithms 19 and 20."""
    ka = (p.k * p.a + 7) // 8
    tb = (p.h - p.h // p.d + 7) // 8
    lb = (p.h // p.d + 7) // 8
    md = digest[:ka]
    idx_tree = int.from_bytes(digest[ka:ka + tb], "big") % (1 << (p.h - p.h // p.d))
    idx_leaf = int.from_bytes(digest[ka + tb:ka + tb + lb], "big") % (1 << (p.h // p.d))
    return md, idx_tree, idx_leaf


# --- internal functions (FIPS 205 §9) ---------------------------------------

def keygen(sk_seed, sk_prf, pk_seed, params=DEFAULT):
    """Algorithm 18 (slh_keygen_internal). Returns (sk, pk) as bytes:
    sk = SK.seed || SK.prf || PK.seed || PK.root, pk = PK.seed || PK.root."""
    p = _params(params)
    for name, v in (("SK.seed", sk_seed), ("SK.prf", sk_prf), ("PK.seed", pk_seed)):
        if len(v) != p.n:
            raise SlhDsaError("%s must be %d bytes, got %d" % (name, p.n, len(v)))
    _, root = _Ctx(p, pk_seed, sk_seed).xmss_tree(p.d - 1, 0)
    return sk_seed + sk_prf + pk_seed + root, pk_seed + root


def keygen_from_entropy(entropy, params=DEFAULT):
    """3n bytes of entropy (48 for the 128-bit sets) -> (sk, pk). The split is
    SK.seed | SK.prf | PK.seed, in that order - fixed forever, since changing it
    would change every key derived from an existing BIP85 seed."""
    p = _params(params)
    if len(entropy) != 3 * p.n:
        raise SlhDsaError("need exactly %d bytes of entropy, got %d" % (3 * p.n, len(entropy)))
    return keygen(entropy[:p.n], entropy[p.n:2 * p.n], entropy[2 * p.n:], p)


def public_key(sk, params=DEFAULT):
    p = _params(params)
    if len(sk) != 4 * p.n:
        raise SlhDsaError("private key must be %d bytes, got %d" % (4 * p.n, len(sk)))
    return sk[2 * p.n:]


def sign_internal(m, sk, addrnd=None, params=DEFAULT):
    """Algorithm 19 (slh_sign_internal). addrnd=None is the deterministic
    variant (opt_rand = PK.seed)."""
    p = _params(params)
    n = p.n
    if len(sk) != 4 * n:
        raise SlhDsaError("private key must be %d bytes, got %d" % (4 * n, len(sk)))
    sk_seed, sk_prf, pk_seed, pk_root = sk[:n], sk[n:2 * n], sk[2 * n:3 * n], sk[3 * n:]
    opt_rand = pk_seed if addrnd is None else addrnd
    if len(opt_rand) != n:
        raise SlhDsaError("addrnd must be %d bytes" % n)
    r = _prf_msg(p, sk_prf, opt_rand, m)
    md, idx_tree, idx_leaf = _split_digest(p, _h_msg(p, r, pk_seed, pk_root, m))
    c = _Ctx(p, pk_seed, sk_seed)
    sig_fors = c.fors_sign(md, idx_tree, idx_leaf)
    pk_fors = c.fors_pk_from_sig(sig_fors, md, idx_tree, idx_leaf)
    return r + sig_fors + c.ht_sign(pk_fors, idx_tree, idx_leaf)


def verify_internal(m, sig, pk, params=DEFAULT):
    """Algorithm 20 (slh_verify_internal). Never raises on bad input; False."""
    p = _params(params)
    n = p.n
    if len(pk) != 2 * n or len(sig) != p.sig_bytes:
        return False
    pk_seed, pk_root = pk[:n], pk[n:]
    r = sig[:n]
    fl = p.k * (1 + p.a) * n
    sig_fors, sig_ht = sig[n:n + fl], sig[n + fl:]
    md, idx_tree, idx_leaf = _split_digest(p, _h_msg(p, r, pk_seed, pk_root, m))
    c = _Ctx(p, pk_seed)
    pk_fors = c.fors_pk_from_sig(sig_fors, md, idx_tree, idx_leaf)
    return c.ht_verify(pk_fors, sig_ht, idx_tree, idx_leaf, pk_root)


# --- external (pure and pre-hash) interfaces (FIPS 205 §10) ------------------

def _ctx_check(ctx):
    if len(ctx) > 255:
        raise SlhDsaError("context string must be at most 255 bytes")


def sign(sk, m, ctx=b"", addrnd=None, params=DEFAULT):
    """Algorithm 22 (slh_sign), pure mode. Deterministic unless addrnd is
    given."""
    _ctx_check(ctx)
    return sign_internal(bytes([0, len(ctx)]) + ctx + m, sk, addrnd, params)


def verify(pk, m, sig, ctx=b"", params=DEFAULT):
    """Algorithm 24 (slh_verify), pure mode."""
    if len(ctx) > 255:
        return False
    return verify_internal(bytes([0, len(ctx)]) + ctx + m, sig, pk, params)


# OID (DER) and digest function of each pre-hash FIPS 205 §10.2 names.
_PH = {
    "SHA2-224": ("04", lambda m: hashlib.sha224(m).digest()),
    "SHA2-256": ("01", lambda m: hashlib.sha256(m).digest()),
    "SHA2-384": ("02", lambda m: hashlib.sha384(m).digest()),
    "SHA2-512": ("03", lambda m: hashlib.sha512(m).digest()),
    "SHA2-512/224": ("05", lambda m: hashlib.new("sha512_224", m).digest()),
    "SHA2-512/256": ("06", lambda m: hashlib.new("sha512_256", m).digest()),
    "SHA3-224": ("07", lambda m: hashlib.sha3_224(m).digest()),
    "SHA3-256": ("08", lambda m: hashlib.sha3_256(m).digest()),
    "SHA3-384": ("09", lambda m: hashlib.sha3_384(m).digest()),
    "SHA3-512": ("0a", lambda m: hashlib.sha3_512(m).digest()),
    "SHAKE-128": ("0b", lambda m: hashlib.shake_128(m).digest(32)),
    "SHAKE-256": ("0c", lambda m: hashlib.shake_256(m).digest(64)),
}


def _prehash(m, ctx, ph):
    _ctx_check(ctx)
    try:
        oid, fn = _PH[ph]
    except KeyError:
        raise SlhDsaError("unsupported pre-hash %r" % ph)
    return (bytes([1, len(ctx)]) + ctx + bytes.fromhex("06096086480165030402" + oid) + fn(m))


def hash_sign(sk, m, ph, ctx=b"", addrnd=None, params=DEFAULT):
    """Algorithm 23 (hash_slh_sign)."""
    return sign_internal(_prehash(m, ctx, ph), sk, addrnd, params)


def hash_verify(pk, m, sig, ph, ctx=b"", params=DEFAULT):
    """Algorithm 25 (hash_slh_verify)."""
    if len(ctx) > 255:
        return False
    return verify_internal(_prehash(m, ctx, ph), sig, pk, params)


# --- CLI --------------------------------------------------------------------

def _read(path):
    with open(path, "rb") as f:
        return f.read()


def _key_bytes(raw, want):
    """Accept raw bytes or their hex spelling (whitespace ignored)."""
    if len(raw) == want:
        return raw
    try:
        b = bytes.fromhex(raw.decode("ascii").strip())
    except (UnicodeDecodeError, ValueError):
        b = b""
    if len(b) != want:
        raise SlhDsaError("expected a %d-byte key (raw or hex)" % want)
    return b


def _bench(rounds):
    """Wall-clock keygen / sign / verify, plus the tweakable-hash call count,
    so a timing taken here can be scaled to another machine. Run it on the
    target device itself for real numbers."""
    import platform
    import time
    print("python %s on %s (%s)" % (platform.python_version(), platform.machine(),
                                    platform.platform()))
    calls = [0]
    real = _Ctx.th, _Ctx._chain

    def th(self, adrs_c, m):
        calls[0] += 1
        return real[0](self, adrs_c, m)

    def chain(self, x, start, steps, prefix):
        calls[0] += steps
        return real[1](self, x, start, steps, prefix)

    msg = hashlib.sha256(b"bench").digest()
    for name in sorted(PARAMS, reverse=True):
        p = PARAMS[name]
        best = {}
        for r in range(rounds):
            ent = hashlib.sha256(b"%d" % r).digest() + bytes(16)
            t = time.perf_counter()
            sk, pk = keygen_from_entropy(ent, p)
            best["keygen"] = min(best.get("keygen", 1e9), time.perf_counter() - t)
            t = time.perf_counter()
            sig = sign(sk, msg, params=p)
            best["sign"] = min(best.get("sign", 1e9), time.perf_counter() - t)
            t = time.perf_counter()
            if not verify(pk, msg, sig, params=p):
                raise SlhDsaError("self-check failed")
            best["verify"] = min(best.get("verify", 1e9), time.perf_counter() - t)
        _Ctx.th, _Ctx._chain = th, chain
        try:
            counts = {}
            for op, fn in (("keygen", lambda: keygen_from_entropy(bytes(48), p)),
                           ("sign", lambda: sign(sk, msg, params=p)),
                           ("verify", lambda: verify(pk, msg, sig, params=p))):
                calls[0] = 0
                fn()
                counts[op] = calls[0]
        finally:
            _Ctx.th, _Ctx._chain = real
        print("%s  sig %d B  pk %d B" % (name, p.sig_bytes, 2 * p.n))
        for op in ("keygen", "sign", "verify"):
            print("   %-7s %9.3f s   %9d hash calls   %.2f us/call"
                  % (op, best[op], counts[op], 1e6 * best[op] / max(counts[op], 1)))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="slhdsa.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--params", default=DEFAULT, choices=sorted(PARAMS))
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("keygen")
    g = k.add_mutually_exclusive_group(required=True)
    g.add_argument("--entropy-hex")
    g.add_argument("--entropy-file")
    k.add_argument("-o", "--out", required=True, help="output prefix")
    pk = sub.add_parser("pubkey")
    pk.add_argument("key")
    s = sub.add_parser("sign")
    s.add_argument("key")
    s.add_argument("msg")
    s.add_argument("-o", "--out")
    s.add_argument("--ctx", default="", help="context string, hex")
    v = sub.add_parser("verify")
    v.add_argument("pub")
    v.add_argument("msg")
    v.add_argument("sig")
    v.add_argument("--ctx", default="", help="context string, hex")
    b = sub.add_parser("bench", help="time keygen/sign/verify for each parameter set")
    b.add_argument("--rounds", type=int, default=3)
    a = ap.parse_args(argv)
    if a.cmd == "bench":
        return _bench(a.rounds)
    p = PARAMS[a.params]
    try:
        if a.cmd == "keygen":
            ent = (bytes.fromhex(a.entropy_hex) if a.entropy_hex
                   else _key_bytes(_read(a.entropy_file), 3 * p.n))
            sk, pub = keygen_from_entropy(ent, p)
            with open(a.out + ".key", "wb") as f:
                f.write(sk)
            with open(a.out + ".pub", "wb") as f:
                f.write(pub)
            print("wrote %s.key and %s.pub  (%s, pk %s)" % (a.out, a.out, p.name, pub.hex()))
        elif a.cmd == "pubkey":
            print(public_key(_key_bytes(_read(a.key), 4 * p.n), p).hex())
        elif a.cmd == "sign":
            sig = sign(_key_bytes(_read(a.key), 4 * p.n), _read(a.msg),
                       bytes.fromhex(a.ctx), params=p)
            if a.out:
                with open(a.out, "wb") as f:
                    f.write(sig)
                print("wrote %s (%d bytes)" % (a.out, len(sig)))
            else:
                print(sig.hex())
        elif a.cmd == "verify":
            sig = _read(a.sig)
            if len(sig) != p.sig_bytes:
                sig = _key_bytes(sig, p.sig_bytes)
            ok = verify(_key_bytes(_read(a.pub), 2 * p.n), _read(a.msg), sig,
                        bytes.fromhex(a.ctx), p)
            print("OK" if ok else "FAIL")
            return 0 if ok else 2
    except (SlhDsaError, ValueError, OSError) as e:
        print("slhdsa: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
