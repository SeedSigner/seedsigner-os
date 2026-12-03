#!/usr/bin/env python3
"""fitsign.py - sign/verify a U-Boot FIT image (uboot.img, boot.img) offline.

The FIT half of air-gapped signing, and the companion to rkloader.py, which
does the Rockchip loader/idblock half. Together they cover every RSA signature
in the boot chain, with no mkimage, no SDK and no vendor blob - so the private
key can live on an air-gapped machine, a SeedSigner over QR, or a token.

WHAT IS SIGNED. mkimage signs a set of byte regions of the FIT's flattened
device tree, not the whole file. The recipe is recorded in the signature node
itself, which is why a rebuild is not needed to re-derive it:

  * `hashed-nodes`   - NUL-separated node paths whose PROPERTIES are covered.
  * `hashed-strings` - (offset, size) into the strings block; only that prefix
                       is covered, so properties added after signing (value,
                       timestamp, ...) append new names harmlessly.

The regions are then, in file order:

  1. every node's FDT_BEGIN_NODE / FDT_END_NODE token - the whole tree
     structure, so adding or removing any node anywhere breaks the signature;
  2. the FDT_PROP tokens (name + data) of the nodes listed in `hashed-nodes`,
     and only those;
  3. the FDT_END token;
  4. the strings-block prefix named by `hashed-strings`.

The FDT header and the memory-reserve block are NOT covered, and neither are
the external payloads - those are bound in by the sha256 `hash` subnodes, which
are themselves covered. Verified by reconstructing the digest
and checking it against the shipped signature under the committed dev pubkey,
for both uboot.img and boot.img.

A consequence worth knowing: the signature node's own properties are excluded,
so `value` and the wall-clock `timestamp` mkimage writes there can both be
zeroed without invalidating anything. That is what `canonicalise` does (making
a signed release comparable against a reproducible rebuild), and it is why
`sign_buf` zeroes the timestamp on every signature: the vendor's in-build
mkimage stamps time(NULL) there, which would otherwise desync two builds of
the same commit.

Padding is RSA-PSS with MGF1-SHA256 and the MAXIMUM salt length (222 bytes for
rsa2048), matching what mkimage emits; note this differs from the Rockchip
loader tier, which uses saltLen 32. Verification recovers the salt length from
the block, so it accepts either - and `sign_buf` derives the salt from the
digest (deterministic_salt) rather than drawing one at random, for the same
reproducibility reason as the timestamp zeroing above.

Pure stdlib.

  digest       <img> [-o <f>]            the 32 bytes to sign
  sign         <img> --key <pem> [-o]    sign locally (key on this host)
  splice       <img> --sig <f> [-o]      write an externally-made signature back
  verify       <img> --pubkey <pem>      full offline verification
  rehash       <img> [-o <f>]            recompute payload `hash` nodes
  setkey       <img> --pubkey --old-pubkey [-o]   swap the embedded RSA key
  canonicalise <img> [-o <f>]            zero the key-dependent + timestamp bytes
  info         <img>                     what would be signed, and with what

Optional hybrid post-quantum signature (prototype - no U-Boot verifies it yet):

  pq-prepare   <img> [-o <f>]            add an empty /configurations/conf/pq-signature
  pq-digest    <img> [-o <f>]            the 32 bytes the PQ key signs (= `digest`)
  pq-sign      <img> --pq-key <k> [--key <pem>] [-o]   SLH-DSA sign (+ RSA re-sign)
  pq-sign      <img> --sig <f> [--pq-pubkey <p>] [-o]  splice an external PQ signature
  pq-verify    <img> --pq-pubkey <p> [--pubkey <pem>]  check PQ (and RSA) signatures

See the HYBRID PQ SIGNATURE section below for what is covered and why.

A full offline key swap of the whole chain is therefore:

  rkloader.py setkey download.bin  --pubkey new.pub   &&  rkloader.py sign ... --key new.key
  rkloader.py setkey idblock.img   --pubkey new.pub   &&  rkloader.py sign ... --key new.key
  fitsign.py  setkey uboot.img --pubkey new.pub --old-pubkey old.pub
  fitsign.py  rehash uboot.img  &&  fitsign.py sign uboot.img --key new.key
  fitsign.py  sign   boot.img   --key new.key          # carries no key itself

HYBRID PQ SIGNATURE. An SLH-DSA-SHA2-128s signature (slhdsa.py, FIPS 205) in
the node /configurations/conf/pq-signature, with properties `algo` =
"slh-dsa-sha2-128s" and `value` (7856 bytes). It signs the SAME 32-byte
signed_digest() the RSA signature signs, as a pure FIPS 205 message under the
context string PQ_CTX (domain separation from the rootfs signature, which may
share the key). It is a hybrid: both must verify; neither replaces the other.

  * The node's PROPERTIES are outside the RSA-signed region (the node is not in
    `hashed-nodes`), so once the node exists RSA and PQ can be signed in either
    order, or on different machines, with byte-identical results.
  * The node's EXISTENCE is inside it: every node's BEGIN/END token is hashed,
    so adding the node changes the digest. pq-prepare therefore runs BEFORE any
    signing, and a later strip of the node breaks the RSA signature too - a
    downgrade to RSA-only is not possible without the RSA key.
  * The name deliberately does not start with "signature": U-Boot's
    fit_config_verify() treats every conf subnode whose name begins
    "signature" as an RSA signature to check, so "signature-pq" would be
    rejected by an unmodified U-Boot. "pq-signature" is ignored by it.
  * The node is a grandchild of /configurations, has no unit address, and its
    configuration stays in `hashed-nodes`, so the configuration-binding rules
    (CVE-2020-10648 / CVE-2021-27097 / CVE-2021-27138) still hold.

Exit codes: 0 ok, 1 usage/IO, 2 verification failed, 3 parse error.
"""
import sys, os, struct, hashlib, argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rkloader import (RkError, deterministic_salt, load_pubkey,          # noqa: E402
                      load_privkey, _mgf1, pss_encode, pss_verify, read,
                      swap_pka_constants, write_out)

FDT_BEGIN_NODE, FDT_END_NODE, FDT_PROP, FDT_NOP, FDT_END = 1, 2, 3, 4, 9
FDT_MAGIC = 0xd00dfeed
SIG_NODE = "/configurations/conf/signature"
PQ_NODE = "/configurations/conf/pq-signature"
PQ_ALGO = "slh-dsa-sha2-128s"
PQ_PARAMS_NAME = "SLH-DSA-SHA2-128s"
PQ_SIG_BYTES, PQ_SK_BYTES, PQ_PK_BYTES = 7856, 64, 32
# FIPS 205 context string. Fixed, never read from the image: an attacker-chosen
# context would be a domain-separation bypass.
PQ_CTX = b"seedsigner-fit-v1"


class FitError(RkError):
    pass


# --- flattened device tree --------------------------------------------------

def fdt_header(buf):
    magic, totalsize, off_struct, off_strings, off_memrsv, version, \
        last_comp, boot_cpu, size_strings, size_struct = struct.unpack_from(">10I", buf, 0)
    if magic != FDT_MAGIC:
        raise FitError("no FDT magic at offset 0 - not a FIT image?")
    return dict(totalsize=totalsize, off_struct=off_struct, off_strings=off_strings,
                off_memrsv=off_memrsv, size_strings=size_strings, size_struct=size_struct)


def fdt_tokens(buf):
    """Yield (kind, path, name, start, end) for every token in the struct block.

    `start`/`end` are byte offsets into the FIT, which is what the region list
    is built from.
    """
    h = fdt_header(buf)
    p, end = h["off_struct"], h["off_struct"] + h["size_struct"]
    strings = bytes(buf[h["off_strings"]:h["off_strings"] + h["size_strings"]])
    path = []
    while p < end:
        start = p
        (tok,) = struct.unpack_from(">I", buf, p)
        p += 4
        if tok == FDT_BEGIN_NODE:
            e = bytes(buf).index(b"\x00", p)
            path.append(bytes(buf[p:e]).decode("latin1"))
            p = (e + 4) & ~3
            yield "begin", "/" + "/".join(x for x in path if x), path[-1], start, p
        elif tok == FDT_END_NODE:
            yield "end", "/" + "/".join(x for x in path if x), None, start, p
            if path:
                path.pop()
        elif tok == FDT_PROP:
            ln, noff = struct.unpack_from(">II", buf, p)
            dstart = p + 8
            p = (dstart + ln + 3) & ~3
            ne = strings.index(b"\x00", noff)
            yield ("prop", "/" + "/".join(x for x in path if x),
                   strings[noff:ne].decode("latin1"), start, p)
        elif tok == FDT_NOP:
            yield "nop", None, None, start, p
        elif tok == FDT_END:
            yield "fdtend", None, None, start, p
            return
        else:
            raise FitError("bad FDT token 0x%x at 0x%x" % (tok, start))


def fdt_props(buf):
    """{node_path: {prop_name: (value_bytes, value_offset)}}"""
    out = {}
    for kind, path, name, s, e in fdt_tokens(buf):
        if kind == "prop":
            ln, _ = struct.unpack_from(">II", buf, s + 4)
            out.setdefault(path, {})[name] = (bytes(buf[s + 12:s + 12 + ln]), s + 12)
    return out


# --- the signed regions -----------------------------------------------------

def signature_node(buf):
    props = fdt_props(buf)
    if SIG_NODE not in props:
        raise FitError("%s has no %s node - it is unsigned, and this tool re-signs "
                       "an already-signed FIT (mkimage builds the node)" % ("image", SIG_NODE))
    return props[SIG_NODE]


def signed_regions(buf):
    """The byte ranges mkimage hashes, in file order. See the module docstring."""
    h = fdt_header(buf)
    sig = signature_node(buf)
    for req in ("hashed-nodes", "hashed-strings"):
        if req not in sig:
            raise FitError("signature node has no '%s' - cannot re-derive what was signed" % req)
    hashed = set(x.decode("latin1") for x in sig["hashed-nodes"][0].split(b"\x00") if x)
    str_off, str_size = struct.unpack(">II", sig["hashed-strings"][0])

    regions = []
    for kind, path, name, s, e in fdt_tokens(buf):
        if kind in ("begin", "end"):
            regions.append((s, e))               # the whole tree structure
        elif kind == "prop" and path in hashed:
            regions.append((s, e))               # only listed nodes' properties
        elif kind == "fdtend":
            regions.append((s, e))
    regions.append((h["off_strings"] + str_off, h["off_strings"] + str_off + str_size))

    merged = []
    for a, b in regions:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def zero_fdt_padding(buf):
    """Zero every byte of the FDT that a rebuild cannot be expected to reproduce:
    the memreserve region (between the header and the structure block) and every
    alignment byte of the struct block - FDT_NOP tokens and the pad after node
    names / property values. Bytes the FDT spec leaves undefined, or that no FIT
    boot path reads.

    Why this exists: mkimage builds the signature node by appending properties
    to an already-full FDT; when libfdt grows the structure block it copies into
    a fresh malloc() buffer, so the pad of whatever property triggered the grow
    holds uninitialised heap memory (observed in shipped CI images: 3 random
    bytes after `hashed-nodes` in uboot.img, different on every build). The same
    heap leak reaches the memreserve region: a u64 at offset 0x28 of both
    uboot.img and boot.img carries pointer residue (0x00007fXX...) that differs
    on every build - which bytes happen to collide between two builds varies, so
    one round of images can look clean while the next desyncs.

    Safe for verification: the signed regions are struct-block tokens plus the
    hashed strings only (see signed_regions) - the memreserve region and all
    pads sit outside them, and hashed-node pads are deterministically zero at
    creation (libfdt zero-initialises), so this changes no hashed byte. Returns
    the number of bytes changed."""
    h = fdt_header(buf)
    # The FDT spec header is 28 bytes and the memreserve region starts at 0x1c;
    # these U-Boot FITs carry an extra field at 0x10 (pointing at 0x28, where
    # their memreserve region begins) plus size_strings/size_struct trailing
    # fields. Detect which layout by the version field's position, then zero
    # from the end of the header to the structure block - uninitialised heap in
    # practice (see above).
    if struct.unpack_from(">I", buf, 0x10)[0] in (16, 17):
        start = 0x1c                                   # standard layout
    else:
        start = max(28, h.get("off_memrsv") or 0)       # extended U-Boot header
    region = bytes(buf[start:h["off_struct"]])
    changed = len(region) - region.count(0)
    buf[start:h["off_struct"]] = b"\x00" * (h["off_struct"] - start)
    for kind, path, name, s, e in fdt_tokens(buf):
        if kind == "begin":
            end = bytes(buf).index(b"\x00", s + 4) + 1   # name incl. NUL
        elif kind == "prop":
            ln, _ = struct.unpack_from(">II", buf, s + 4)
            end = s + 12 + ln                             # value only
        else:
            end = e                                       # nop/end: no payload
        if end < e and any(buf[end:e]):
            changed += len(bytes(buf[end:e])) - bytes(buf[end:e]).count(0)
            buf[end:e] = b"\x00" * (e - end)
    return changed


def signed_digest(buf):
    return hashlib.sha256(b"".join(bytes(buf[a:b]) for a, b in signed_regions(buf))).digest()


def max_salt_len(n):
    """What mkimage uses: the largest salt the modulus allows."""
    emlen = (n.bit_length() - 1 + 7) // 8
    return emlen - 32 - 2


# --- commands ---------------------------------------------------------------

def _algo_check(sig, image):
    algo = sig.get("algo", (b"", 0))[0].rstrip(b"\x00").decode("latin1")
    padding = sig.get("padding", (b"", 0))[0].rstrip(b"\x00").decode("latin1")
    if algo and algo != "sha256,rsa2048":
        raise FitError("%s uses %s; only sha256,rsa2048 is supported" % (image, algo))
    if padding and padding != "pss":
        raise FitError("%s uses %s padding; only pss is supported" % (image, padding))


def cmd_info(a):
    buf = read(a.image)
    sig = signature_node(buf)
    regions = signed_regions(buf)
    total = sum(b - a_ for a_, b in regions)
    print("== %s" % a.image)
    for k in ("algo", "padding", "key-name-hint", "signer-name", "signer-version", "sign-images"):
        if k in sig:
            print("   %-14s : %s" % (k, sig[k][0].rstrip(b"\x00").decode("latin1").replace("\x00", " ")))
    if "timestamp" in sig:
        ts = struct.unpack(">I", sig["timestamp"][0])[0]
        print("   %-14s : %d  (wall clock, OUTSIDE the signed region - normalise it "
              "for reproducibility)" % ("timestamp", ts))
    nodes = [x.decode("latin1") for x in sig["hashed-nodes"][0].split(b"\x00") if x]
    so, ss = struct.unpack(">II", sig["hashed-strings"][0])
    print("   hashed-nodes   : %d nodes" % len(nodes))
    for n in nodes:
        print("                    %s" % n)
    print("   hashed-strings : offset 0x%x, size 0x%x" % (so, ss))
    print("   regions        : %d, %d bytes total" % (len(regions), total))
    print("   signed digest  : %s" % signed_digest(buf).hex())
    print("   value          : %d bytes" % len(sig.get("value", (b"", 0))[0]))
    pq = fdt_props(buf).get(PQ_NODE)
    if pq is not None:
        print("   pq-signature   : %s, %d bytes (outside the RSA-signed region)"
              % (pq.get("algo", (b"?", 0))[0].rstrip(b"\x00").decode("latin1"),
                 len(pq.get("value", (b"", 0))[0])))
    return 0


def cmd_digest(a):
    d = signed_digest(read(a.image))
    if a.out:
        with open(a.out, "wb") as f:
            f.write(d)
        print("wrote %s (%d bytes)" % (a.out, len(d)))
    else:
        print(d.hex())
    return 0


def _write_value(buf, sig, value):
    raw, off = sig["value"]
    if len(value) != len(raw):
        raise FitError("signature is %d bytes but the FIT has room for %d - "
                       "key size mismatch" % (len(value), len(raw)))
    buf[off:off + len(value)] = value


def sign_buf(buf, n, d):
    """Sign an in-memory FIT. Returns the 256-byte signature value.

    The library entry point: callers holding a key in memory (a BIP85-derived
    key on a SeedSigner, say) must never have to write it to disk.

    Deterministic by construction: FDT alignment padding is zeroed first, then
    the PSS salt is derived from the resulting digest (deterministic_salt), and
    finally the wall-clock `timestamp` mkimage left in the signature node is
    zeroed. The timestamp sits outside the signed region; the padding does not
    change any hashed byte (hashed-node pads are already zero - see
    zero_fdt_padding), so nothing on-device changes either way. Signing the same
    FIT twice with the same key therefore yields byte-identical output, which is
    what makes a signed build reproducible; the vendor's in-build signing does
    none of this (random salt + time(NULL) timestamp + uninitialised heap bytes
    in the FDT pad).
    """
    zero_fdt_padding(buf)
    sig = signature_node(buf)
    digest = signed_digest(buf)
    em = pss_encode(digest, n.bit_length() - 1,
                    deterministic_salt(digest, max_salt_len(n)))
    value = pow(int.from_bytes(em, "big"), d, n).to_bytes(256, "big")
    _write_value(buf, sig, value)
    if "timestamp" in sig:
        raw, off = sig["timestamp"]
        buf[off:off + len(raw)] = b"\x00" * len(raw)
    if not verify_buf(buf, n):
        raise FitError("internal error: freshly made signature does not verify")
    return value


def cmd_sign(a):
    buf = read(a.image)
    _algo_check(signature_node(buf), a.image)
    n, e, d = load_privkey(a.key)
    sign_buf(buf, n, d)
    print("signed %s (verified)" % write_out(buf, a.image, a.out))
    return 0


def cmd_splice(a):
    buf = read(a.image)
    sig = signature_node(buf)
    with open(a.sig, "rb") as f:
        value = f.read()
    if len(value) in (512, 513):
        value = bytes.fromhex(value.decode().strip())
    _write_value(buf, sig, value)
    if a.pubkey and not verify_buf(buf, load_pubkey(a.pubkey)[0]):
        raise FitError("spliced signature does NOT verify against %s" % a.pubkey)
    dst = write_out(buf, a.image, a.out)
    print("spliced signature into %s%s"
          % (dst, " (verified)" if a.pubkey else " (NOT verified - pass --pubkey to check)"))
    return 0


def verify_buf(buf, n):
    sig = signature_node(buf)
    value = sig["value"][0]
    s = int.from_bytes(value, "big")
    if s >= n:
        return False
    em = pow(s, 65537, n).to_bytes(256, "big")
    return pss_verify(signed_digest(buf), em, n.bit_length() - 1)


def cmd_verify(a):
    buf = read(a.image)
    _algo_check(signature_node(buf), a.image)
    n, _ = load_pubkey(a.pubkey)
    if verify_buf(buf, n):
        print("OK: %s carries a valid RSA-PSS signature over its FIT metadata" % a.image)
        return 0
    print("FAIL: %s does not verify against %s" % (a.image, a.pubkey))
    return 2


def _image_payloads(buf):
    """{name: (data_offset, size, {hash_node: (algo, value_offset, value_len)})}"""
    props = fdt_props(buf)
    out = {}
    for node, pr in props.items():
        if not node.startswith("/images/") or node.count("/") != 2:
            continue
        if "data-size" not in pr or "data-position" not in pr:
            continue
        size = struct.unpack(">I", pr["data-size"][0])[0]
        pos = struct.unpack(">I", pr["data-position"][0])[0]
        # ONLY `hash`. Rockchip's sibling `digest` node also says algo="sha256"
        # but holds the hash of the DECOMPRESSED payload (the second sha256 in
        # U-Boot's "Checking uboot ... sha256(..) + sha256(..) + OK" line), so it
        # cannot be recomputed from the stored bytes and must never be rewritten
        # from them. It is not covered by the signature either - uboot.img's
        # hashed-nodes lists /images/uboot/hash, not /images/uboot/digest.
        hashes = {}
        hn = node + "/hash"
        if hn in props and "value" in props[hn]:
            algo = props[hn].get("algo", (b"", 0))[0].rstrip(b"\x00").decode("latin1")
            raw, off = props[hn]["value"]
            hashes[hn] = (algo, off, len(raw))
        out[node.split("/")[-1]] = (pos, size, hashes)
    return out


def rehash_buf(buf, report=None):
    """Recompute every sha256 payload `hash` node. Returns the number changed."""
    changed = 0
    for name, (pos, size, hashes) in sorted(_image_payloads(buf).items()):
        actual = hashlib.sha256(bytes(buf[pos:pos + size])).digest()
        for hn, (algo, off, ln) in hashes.items():
            if algo != "sha256" or ln != 32:
                if report:
                    report("   %-10s %s: skipping algo=%r len=%d"
                           % (name, hn.split("/")[-1], algo, ln))
                continue
            if bytes(buf[off:off + ln]) != actual:
                buf[off:off + ln] = actual
                changed += 1
                if report:
                    report("   %-10s %s updated -> %s"
                           % (name, hn.split("/")[-1], actual.hex()[:16]))
    return changed


PAYLOAD_ALIGN = 0x200


def _align(n, a=PAYLOAD_ALIGN):
    return (n + a - 1) & ~(a - 1)


def replace_payload(buf, name, data):
    """Swap one external payload for `data`, re-laying out everything after it.

    Returns a NEW bytearray; the signature is stale afterwards, so sign it.

    mkimage -E stores payloads outside the FDT at `data-position`, each aligned
    to 0x200 (reproduced exactly: fdt 0x1000, kernel 0xa000, ramdisk 0x301200,
    resource 0x361400 in a real boot.img). A payload that changes size shifts
    every payload after it, so their `data-position`s move too.

    Rockchip FITs also carry a root `/totalsize` = align(last payload end, 0x200)
    plus a fixed tail (0xc00 in every image checked). U-Boot reads that many
    bytes from storage, and `/` is a hashed node, so it must be recomputed here
    and the image re-signed - leaving it stale would make U-Boot read the image
    short. Bytes beyond `/totalsize` (uboot.img pads to its partition) are kept.
    """
    payloads = _image_payloads(buf)
    if name not in payloads:
        raise FitError("no external payload named %r (have: %s)"
                       % (name, ", ".join(sorted(payloads))))
    props = fdt_props(buf)
    ordered = sorted(payloads.items(), key=lambda kv: kv[1][0])
    first_pos = ordered[0][1][0]
    old_end = max(p + s for _n, (p, s, _h) in ordered)

    root = props.get("/", {})
    if "totalsize" in root:
        old_total = struct.unpack(">I", root["totalsize"][0])[0]
        tail = old_total - _align(old_end)
    else:
        old_total, tail = len(buf), len(buf) - old_end
    beyond = bytes(buf[old_total:]) if old_total < len(buf) else b""

    out = bytearray(buf[:first_pos])           # the FDT and its padding
    for i, (pname, (pos, size, _h)) in enumerate(ordered):
        body = bytes(data) if pname == name else bytes(buf[pos:pos + size])
        # The first payload stays where it was; each later one follows the
        # previous at the next 0x200 boundary, which is mkimage's own layout.
        new_pos = pos if i == 0 else _align(len(out))
        if len(out) < new_pos:
            out += b"\x00" * (new_pos - len(out))
        struct.pack_into(">I", out, props["/images/" + pname]["data-position"][1], new_pos)
        struct.pack_into(">I", out, props["/images/" + pname]["data-size"][1], len(body))
        out += body

    new_total = _align(len(out)) + tail
    out += b"\x00" * (new_total - len(out))
    if "totalsize" in root:
        struct.pack_into(">I", out, root["totalsize"][1], new_total)
    out += beyond
    rehash_buf(out)
    return out


def cmd_rehash(a):
    """Recompute every sha256 payload hash. Needed after patching a payload."""
    buf = read(a.image)
    changed = rehash_buf(buf, report=print)
    if changed:
        print("rehashed %s (%d hash node(s)); the signature is now stale - re-sign it"
              % (write_out(buf, a.image, a.out), changed))
    else:
        print("%s: all payload hashes already correct" % a.image)
    return 0


def set_pubkey(buf, new_n, old_n):
    """Swap the RSA public key embedded in a FIT payload. Returns hits.

    Locating it needs the OLD key, because the payload is opaque here - there is
    no node saying where the modulus sits. Callers re-keying a whole chain can
    read the old modulus out of idblock.img with rkloader.read_modulus() before
    re-keying that.

    After this the payload has changed, so its `hash` node and the signature are
    both stale: run rehash_buf() then sign_buf().
    """
    hits = 0
    old_be, new_be = old_n.to_bytes(256, "big"), new_n.to_bytes(256, "big")
    at = bytes(buf).find(old_be)
    while at >= 0:
        buf[at:at + 256] = new_be
        hits += 1
        at = bytes(buf).find(old_be, at + 256)
    # the Montgomery constants U-Boot's verifier keeps alongside the modulus
    old_n0 = (-pow(old_n, -1, 1 << 32)) % (1 << 32)
    new_n0 = (-pow(new_n, -1, 1 << 32)) % (1 << 32)
    at = bytes(buf).find(struct.pack(">I", old_n0))
    if at >= 0:
        struct.pack_into(">I", buf, at, new_n0)
        hits += 1
    old_r2 = pow(2, 2 * 2048, old_n).to_bytes(256, "big")
    new_r2 = pow(2, 2 * 2048, new_n).to_bytes(256, "big")
    at = bytes(buf).find(old_r2)
    if at >= 0:
        buf[at:at + 256] = new_r2
        hits += 1
    # The SKE engine's Barrett constant (rsa,np) derives from the modulus too;
    # U-Boot proper verifies boot.img with it when FIT_HW_CRYPTO is on. The burn
    # pin (hash@np) rides along where present - fit-sign.sh removes it from this
    # DTB in some builds, and swap_pka_constants no-ops on a missing field.
    hits += swap_pka_constants(buf, old_n, new_n)
    return hits


def cmd_setkey(a):
    """Replace the RSA public key embedded in a payload (uboot.img's control DTB).

    boot.img carries no key, so this is a no-op there; uboot.img embeds the
    pubkey that U-Boot proper uses to verify boot.img, inside its uncompressed
    `fdt` payload (the U-Boot control DTB).

    Note this does NOT touch the lzma-compressed `uboot` payload, which has a
    Rockchip `digest` node this tool cannot recompute - see _image_payloads().
    """
    buf = read(a.image)
    new = load_pubkey(a.pubkey)[0]
    if not a.old_pubkey:
        raise FitError("--old-pubkey is required: the key to replace cannot be "
                       "located in the payload otherwise")
    hits = set_pubkey(buf, new, load_pubkey(a.old_pubkey)[0])
    if not hits:
        print("%s embeds no copy of that key - nothing to do" % a.image)
        return 0
    dst = write_out(buf, a.image, a.out)
    print("replaced the embedded key in %s (%d location(s))" % (dst, hits))
    print("   run 'fitsign.py rehash' then 'sign' - the payload changed, so its "
          "hash node and the signature are both stale")
    return 0


def cmd_canonicalise(a):
    """Zero every byte that a rebuild cannot be expected to reproduce."""
    buf = read(a.image)
    sig = signature_node(buf)
    cleared = []
    pad = zero_fdt_padding(buf)
    if pad:
        cleared.append("fdt padding (%d bytes, uninitialised heap)" % pad)
    if "value" in sig:
        raw, off = sig["value"]
        buf[off:off + len(raw)] = b"\x00" * len(raw)
        cleared.append("value (%d bytes, key-dependent)" % len(raw))
    if "timestamp" in sig:
        raw, off = sig["timestamp"]
        buf[off:off + len(raw)] = b"\x00" * len(raw)
        cleared.append("timestamp (%d bytes, wall clock)" % len(raw))
    pq = fdt_props(buf).get(PQ_NODE, {})
    if "value" in pq:
        raw, off = pq["value"]
        buf[off:off + len(raw)] = b"\x00" * len(raw)
        cleared.append("pq-signature value (%d bytes, key-dependent)" % len(raw))
    dst = write_out(buf, a.image, a.out)
    print("canonicalised %s" % dst)
    for c in cleared:
        print("   zeroed %s" % c)
    print("   sha256: %s" % hashlib.sha256(bytes(buf)).hexdigest())
    return 0


# --- hybrid post-quantum signature (see HYBRID PQ SIGNATURE above) ----------

def _slhdsa():
    """Import slhdsa.py lazily: the build bundles a fixed list of signers
    (rkloader/fitsign/minisign/luckfox_release), so every non-PQ command must
    keep working where slhdsa.py was not installed beside this file."""
    try:
        import slhdsa
    except ImportError:
        raise FitError("PQ commands need slhdsa.py beside fitsign.py")
    assert slhdsa.PARAMS[PQ_PARAMS_NAME].sig_bytes == PQ_SIG_BYTES
    return slhdsa


def _fdt_prop_bytes(nameoff, value):
    b = struct.pack(">III", FDT_PROP, len(value), nameoff) + value
    return b + b"\x00" * (-len(b) % 4)


def pq_prepare(buf):
    """Return a NEW FIT with an empty pq-signature node added to the signed
    configuration. The node changes the tree structure, which IS hashed, so any
    existing RSA signature is stale afterwards: prepare first, then sign both.

    The FDT grows by ~7.9 KiB. External payloads (mkimage -E, `data-position`)
    that would now overlap it are moved up by a 0x200-aligned delta, with their
    `data-position` and the root `/totalsize` updated; trailing zero padding
    (uboot.img is padded to its partition) absorbs the growth where it can.
    """
    props = fdt_props(buf)
    if PQ_NODE in props:
        raise FitError("%s already exists" % PQ_NODE)
    signature_node(buf)
    for node, pr in props.items():
        if node.startswith("/images/") and "data-offset" in pr:
            raise FitError("%s uses data-offset (relative to the FDT end); only "
                           "data-position layouts can be re-laid out" % node)
    h = fdt_header(buf)
    if h["off_strings"] != h["off_struct"] + h["size_struct"]:
        raise FitError("strings block does not directly follow the structure block")
    conf = PQ_NODE.rsplit("/", 1)[0]
    at = None
    for kind, path, _n, s, _e in fdt_tokens(buf):
        if kind == "end" and path == conf:
            at = s
    if at is None:
        raise FitError("no %s node" % conf)

    strings = bytearray(buf[h["off_strings"]:h["off_strings"] + h["size_strings"]])

    def soff(name):
        b = name.encode() + b"\x00"
        i = bytes(strings).find(b)
        while i > 0 and strings[i - 1] != 0:          # must start a string
            i = bytes(strings).find(b, i + 1)
        if i < 0:
            i = len(strings)
            strings.extend(b)
        return i

    name = PQ_NODE.rsplit("/", 1)[1].encode() + b"\x00"
    node = struct.pack(">I", FDT_BEGIN_NODE) + name + b"\x00" * (-len(name) % 4)
    node += _fdt_prop_bytes(soff("algo"), PQ_ALGO.encode() + b"\x00")
    node += _fdt_prop_bytes(soff("value"), b"\x00" * PQ_SIG_BYTES)
    node += struct.pack(">I", FDT_END_NODE)

    fdt = bytearray(buf[:at]) + node + bytes(buf[at:h["off_strings"]]) + strings
    size_struct = h["size_struct"] + len(node)
    struct.pack_into(">I", fdt, 4, len(fdt))                       # totalsize
    struct.pack_into(">I", fdt, 12, h["off_struct"] + size_struct)  # off_strings
    struct.pack_into(">II", fdt, 32, len(strings), size_struct)

    payloads = _image_payloads(buf)
    if not payloads:
        return fdt + bytearray(buf[h["totalsize"]:])
    first = min(pos for pos, _s, _h in payloads.values())
    delta = 0 if len(fdt) <= first else _align(len(fdt) - first)
    out = fdt + b"\x00" * (first + delta - len(fdt)) + bytearray(buf[first:])
    if delta:
        nprops = fdt_props(out)
        for pname, (pos, _s, _h) in payloads.items():
            struct.pack_into(">I", out, nprops["/images/" + pname]["data-position"][1],
                             pos + delta)
        root = nprops.get("/", {})
        if "totalsize" in root:
            old_total = struct.unpack(">I", root["totalsize"][0])[0]
            struct.pack_into(">I", out, root["totalsize"][1], old_total + delta)
            beyond = bytes(buf[old_total:])
            cut = min(delta, len(beyond) - len(beyond.rstrip(b"\x00")))
            if cut:
                del out[len(out) - cut:]
    return out


def _pq_node(buf):
    """The pq-signature node's properties, or None. Raises if it is malformed."""
    pq = fdt_props(buf).get(PQ_NODE)
    if pq is None:
        return None
    algo = pq.get("algo", (b"", 0))[0].rstrip(b"\x00").decode("latin1")
    if algo != PQ_ALGO:
        raise FitError("%s has algo %r; only %r is supported" % (PQ_NODE, algo, PQ_ALGO))
    if len(pq.get("value", (b"", 0))[0]) != PQ_SIG_BYTES:
        raise FitError("%s value must be %d bytes" % (PQ_NODE, PQ_SIG_BYTES))
    hashed = signature_node(buf).get("hashed-nodes", (b"", 0))[0].split(b"\x00")
    if PQ_NODE.encode() in hashed:
        raise FitError("%s is listed in hashed-nodes: its value would sit inside the "
                       "RSA-signed region, making the two signatures circular" % PQ_NODE)
    return pq


def pq_message(buf):
    """What the PQ key signs: the RSA region digest (32 bytes). The FIPS 205
    context PQ_CTX is applied by slhdsa.sign/verify, not prepended here."""
    if _pq_node(buf) is None:
        raise FitError("no %s node - run pq-prepare first (then sign RSA and PQ)" % PQ_NODE)
    return signed_digest(buf)


def pq_splice(buf, value):
    pq = _pq_node(buf)
    if pq is None:
        raise FitError("no %s node - run pq-prepare first" % PQ_NODE)
    raw, off = pq["value"]
    if len(value) != len(raw):
        raise FitError("PQ signature is %d bytes, expected %d" % (len(value), len(raw)))
    buf[off:off + len(value)] = value


def pq_sign_buf(buf, sk):
    """SLH-DSA-sign a prepared FIT in place. Deterministic (FIPS 205
    opt_rand = PK.seed), and it reads only the RSA-signed region, so it gives the
    same bytes whether RSA was signed before, after, or not at all."""
    slh = _slhdsa()
    zero_fdt_padding(buf)                  # changes no hashed byte; reproducibility
    sig = slh.sign(bytes(sk), pq_message(buf), PQ_CTX, params=PQ_PARAMS_NAME)
    pq_splice(buf, sig)
    if pq_problems(buf, slh.public_key(bytes(sk), PQ_PARAMS_NAME), required=True):
        raise FitError("internal error: freshly made PQ signature does not verify")
    return sig


def pq_problems(buf, pq_pk, required=False):
    """[] when the PQ signature is good - or absent and not `required`, so a
    FIT with no PQ node passes unchanged. The RSA half is verify_buf()'s job."""
    try:
        pq = _pq_node(buf)
    except FitError as e:
        return [str(e)]
    if pq is None:
        return ["no %s node" % PQ_NODE] if required else []
    if not _slhdsa().verify(bytes(pq_pk), signed_digest(buf), pq["value"][0], PQ_CTX,
                            params=PQ_PARAMS_NAME):
        return ["SLH-DSA signature does not verify"]
    return []


def _load_pq(path, want):
    with open(path, "rb") as f:
        return _slhdsa()._key_bytes(f.read(), want)


def cmd_pq_prepare(a):
    buf = pq_prepare(read(a.image))
    dst = write_out(buf, a.image, a.out)
    print("added %s to %s; sign it now with pq-sign and sign (RSA), in either order"
          % (PQ_NODE, dst))
    return 0


def cmd_pq_digest(a):
    d = pq_message(read(a.image))
    if a.out:
        with open(a.out, "wb") as f:
            f.write(d)
        print("wrote %s (%d bytes); sign it with SLH-DSA-SHA2-128s, context %r"
              % (a.out, len(d), PQ_CTX.decode()))
    else:
        print(d.hex())
    return 0


def cmd_pq_sign(a):
    buf = read(a.image)
    if _pq_node(buf) is None:
        buf = pq_prepare(buf)
        print("added %s - the structure changed, so the RSA signature must be (re)made "
              "after this" % PQ_NODE)
    if a.pq_key:
        pq_sign_buf(buf, _load_pq(a.pq_key, PQ_SK_BYTES))
        how = "signed (verified)"
    else:
        with open(a.sig, "rb") as f:
            value = f.read()
        if len(value) != PQ_SIG_BYTES:
            value = _slhdsa()._key_bytes(value, PQ_SIG_BYTES)
        pq_splice(buf, value)
        if a.pq_pubkey:
            p = pq_problems(buf, _load_pq(a.pq_pubkey, PQ_PK_BYTES), required=True)
            if p:
                raise FitError("spliced PQ signature does NOT verify: %s" % "; ".join(p))
        how = "spliced" + (" (verified)" if a.pq_pubkey else " (NOT verified)")
    if a.key:
        _algo_check(signature_node(buf), a.image)
        n, _e, d = load_privkey(a.key)
        sign_buf(buf, n, d)
        how += " + RSA re-signed"
    print("PQ %s: %s" % (how, write_out(buf, a.image, a.out)))
    return 0


def cmd_pq_verify(a):
    buf = read(a.image)
    problems = pq_problems(buf, _load_pq(a.pq_pubkey, PQ_PK_BYTES), required=True)
    if a.pubkey:
        _algo_check(signature_node(buf), a.image)
        if not verify_buf(buf, load_pubkey(a.pubkey)[0]):
            problems.insert(0, "RSA-PSS signature does not verify")
    if problems:
        print("FAIL: %s" % a.image)
        for p in problems:
            print("   - %s" % p)
        return 2
    print("OK: %s carries a valid SLH-DSA-SHA2-128s signature%s over its FIT metadata"
          % (a.image, " and a valid RSA-PSS signature" if a.pubkey else ""))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="fitsign.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, out=False):
        sp = sub.add_parser(name)
        sp.add_argument("image")
        if out:
            sp.add_argument("-o", "--out", help="write here instead of in place")
        sp.set_defaults(fn=fn)
        return sp

    add("info", cmd_info)
    d = add("digest", cmd_digest)
    d.add_argument("-o", "--out", help="write the raw 32 bytes here")
    s = add("sign", cmd_sign, out=True)
    s.add_argument("--key", required=True, help="RSA private key PEM")
    sp = add("splice", cmd_splice, out=True)
    sp.add_argument("--sig", required=True, help="256-byte (or hex) signature file")
    sp.add_argument("--pubkey", help="verify the result against this public key")
    v = add("verify", cmd_verify)
    v.add_argument("--pubkey", required=True, help="RSA public key PEM")
    add("rehash", cmd_rehash, out=True)
    sk = add("setkey", cmd_setkey, out=True)
    sk.add_argument("--pubkey", required=True, help="the new RSA public key PEM")
    sk.add_argument("--old-pubkey", required=True, help="the key currently embedded")
    add("canonicalise", cmd_canonicalise, out=True)
    add("pq-prepare", cmd_pq_prepare, out=True)
    pd = add("pq-digest", cmd_pq_digest)
    pd.add_argument("-o", "--out", help="write the raw 32 bytes here")
    ps = add("pq-sign", cmd_pq_sign, out=True)
    g = ps.add_mutually_exclusive_group(required=True)
    g.add_argument("--pq-key", help="SLH-DSA-SHA2-128s private key (64 bytes, raw or hex)")
    g.add_argument("--sig", help="an externally made PQ signature (7856 bytes, raw or hex)")
    ps.add_argument("--pq-pubkey", help="with --sig: verify the result against this key")
    ps.add_argument("--key", help="also (re-)sign RSA with this private key PEM")
    pv = add("pq-verify", cmd_pq_verify)
    pv.add_argument("--pq-pubkey", required=True, help="SLH-DSA public key (32 bytes)")
    pv.add_argument("--pubkey", help="also check the RSA signature against this PEM")

    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except RkError as e:
        print("fitsign: %s" % e, file=sys.stderr)
        return 3
    except (OSError, IOError) as e:
        print("fitsign: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
