#!/usr/bin/env python3
"""Regenerate tests/vectors/slhdsa_acvp_sha2_128.json.gz from NIST's ACVP-Server.

The extract keeps only the SLH-DSA-SHA2-128s / -128f test groups from the three
FIPS 205 internalProjection.json files (keyGen, sigGen, sigVer), trimmed to keep
the repo small: every keyGen case, the first case of each distinct failure
`reason` per sigVer group (so every kind of tampering NIST tests stays covered),
and the first SIGGEN_PER_GROUP cases of each sigGen group. The full upstream
set can still be run: SLHDSA_ACVP_DIR=<dir of the three files> pytest ... Each upstream
file is fetched from a PINNED commit and checked against a PINNED SHA-256 before
anything is taken from it, and the extract is written deterministically (sorted
keys, gzip mtime 0), so re-running this reproduces the committed file byte for
byte - test_slhdsa.py pins its SHA-256 too.

  python3 tests/vectors/make_slhdsa_acvp.py            # fetch + rebuild
  python3 tests/vectors/make_slhdsa_acvp.py --dir D    # use already-fetched files
"""
import argparse, gzip, hashlib, io, json, os, sys, urllib.request

COMMIT = "c719d09ba78c58c8a2083f0967c23fafb2e088bc"
URL = ("https://raw.githubusercontent.com/usnistgov/ACVP-Server/%s/gen-val/json-files/"
       "SLH-DSA-%s-FIPS205/internalProjection.json")
UPSTREAM_SHA256 = {
    "keyGen": "37e3005b8c9592ea602157e46eb7d9cd17d95455b9c5fc0c1a1a4726609c8592",
    "sigGen": "88ebee9d9aa95a38cd4ecf6c0bb63668782c3af9a931acbcd6364f86e6693347",
    "sigVer": "fc63f0985992bad1e68d24a74b3eec2b82199b4a94b06ba7195b61c44ec092d0",
}
KEEP = ("SLH-DSA-SHA2-128s", "SLH-DSA-SHA2-128f")
SIGGEN_PER_GROUP = 2
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "slhdsa_acvp_sha2_128.json.gz")


def fetch(mode, d):
    if d:
        with open(os.path.join(d, mode + ".json"), "rb") as f:
            raw = f.read()
    else:
        with urllib.request.urlopen(URL % (COMMIT, mode), timeout=120) as r:
            raw = r.read()
    got = hashlib.sha256(raw).hexdigest()
    if got != UPSTREAM_SHA256[mode]:
        sys.exit("%s: sha256 %s != pinned %s" % (mode, got, UPSTREAM_SHA256[mode]))
    return json.loads(raw)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", help="directory holding keyGen.json / sigGen.json / sigVer.json")
    a = ap.parse_args()
    out = {"source": {"repo": "https://github.com/usnistgov/ACVP-Server", "commit": COMMIT,
                      "urls": {m: URL % (COMMIT, m) for m in UPSTREAM_SHA256},
                      "sha256": UPSTREAM_SHA256}}
    for mode in sorted(UPSTREAM_SHA256):
        j = fetch(mode, a.dir)
        groups = [g for g in j["testGroups"] if g["parameterSet"] in KEEP]
        for g in groups:
            if mode == "sigGen":
                g["tests"] = g["tests"][:SIGGEN_PER_GROUP]
            elif mode == "sigVer":
                seen, keep = set(), []
                for t in g["tests"]:
                    if t["reason"] not in seen:
                        seen.add(t["reason"])
                        keep.append(t)
                g["tests"] = keep
        out[mode] = groups
    blob = json.dumps(out, sort_keys=True, separators=(",", ":")).encode()
    bio = io.BytesIO()
    with gzip.GzipFile(fileobj=bio, mode="wb", mtime=0, compresslevel=9, filename="") as g:
        g.write(blob)
    with open(OUT, "wb") as f:
        f.write(bio.getvalue())
    print("wrote %s (%d bytes) sha256 %s" % (OUT, len(bio.getvalue()),
                                              hashlib.sha256(bio.getvalue()).hexdigest()))


if __name__ == "__main__":
    main()
