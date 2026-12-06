#!/usr/bin/env python3
"""Launcher: runtimes by provider, the standard runtime opt-in, draft runs in their runtime, L2 confinement.
Ported from staging operator patches 135, 136, 137a and 138 (2026-12-05/06; PQ-240…249).

  136  a runtime is found under its provider's namespace — the first provider with a VERIFIED certificate wins;
       none certified → refused, naming the platform id.
  135  a component without a runtime is placed in `standard` only if it is on the opt-in list (or `*`).
  137a place_dev(): a draft runs only for a DEVELOPMENT organisation, only if its source matches its content id, only
       with safe archive paths and a matching id — then in its declared runtime (else standard), never in-process,
       with TENANT forced to that organisation.
  138  listed runtimes get --user/--read-only/--tmpfs/--cap-drop/no-new-privileges/memory/cpus/pids; others unchanged.
Network, broker and filestore are faked. Exit 1 on failure.
"""
import hashlib, io, json, os, sys, tarfile, tempfile, types, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import launcher as L  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("  PASS " if ok else "  FAIL ") + name + (" — " + str(detail)[:160] if detail else ""))
    if not ok:
        fails.append(name)


TMP = tempfile.mkdtemp()
L.COMPONENTS = TMP                                   # opt-in list + runtimes live under a throwaway tree
L.COMPONENT_CACHE = os.path.join(TMP, "cache")
os.makedirs(os.path.join(TMP, "_common"), exist_ok=True)
L.P138_FILE = os.path.join(TMP, "_common", "l2_confinement_for.txt")


def certs(verified_for):
    return lambda sid, network_url=None: ({"conformance": {"verified": True}, "subject": {"id": sid}}
                                          if sid in verified_for else None)


# ── 136 ──────────────────────────────────────────────────────────────────────────────────────────────────────────
print("[136] runtime by provider")
L._resolve_cert = certs({"ds:airawatdeveloper:runtime/standard", "ds:airawatplatform:runtime/standard"})
check("the platform provider wins when both are certified", L._p136_runtime("standard")[0] == "ds:airawatplatform:runtime/standard")
L._resolve_cert = certs({"ds:airawatdeveloper:runtime/documents"})
check("falls back to the next provider", L._p136_runtime("documents")[0] == "ds:airawatdeveloper:runtime/documents")
L._resolve_cert = certs(set())
rid, cert = L._p136_runtime("geo")
check("none certified: no certificate, names the platform id", cert is None and rid == "ds:airawatplatform:runtime/geo", rid)
_rd = os.path.join(TMP, "runtimes", "standard"); os.makedirs(_rd, exist_ok=True)
open(os.path.join(_rd, "meta.yaml"), "w").write("image: x\n")
_dig = L._dir_digest(_rd)
L._resolve_cert = lambda sid, network_url=None: {"conformance": {"verified": True},
    "evidence_digest": (_dig if "airawatdeveloper" in sid else "sha2-256:other")}
check("prefers the provider whose certificate matches the runtime on disk",
      L._p136_runtime("standard")[0] == "ds:airawatdeveloper:runtime/standard")
L._resolve_cert = lambda sid, network_url=None: {"conformance": {"verified": True},
    **({"evidence_digest": _dig} if "airawatdeveloper" in sid else {})}
check("a matching certificate beats one with no evidence",
      L._p136_runtime("standard")[0] == "ds:airawatdeveloper:runtime/standard")
import shutil as _sh; _sh.rmtree(os.path.join(TMP, "runtimes"))
L._resolve_cert = certs(set())
check("no hard-coded runtime namespace left", 'f"ds:airawatdeveloper:runtime/{profile}"' not in open(L.__file__).read())


def component(name, meta_extra=""):
    d = os.path.join(TMP, "engines", name); os.makedirs(d, exist_ok=True)
    open(os.path.join(d, "meta.yaml"), "w").write("component_id: ds:devorg:engine/%s\nentrypoint: run.py\n%s" % (name, meta_extra))
    open(os.path.join(d, "run.py"), "w").write("print('hi')\n")
    return d


# ── 135 ──────────────────────────────────────────────────────────────────────────────────────────────────────────
print("[135] standard runtime opt-in")
ran_inproc = []
real_run = L.subprocess.run
L.subprocess.run = lambda cmd, **k: (ran_inproc.append(cmd), types.SimpleNamespace(returncode=0, stdout="", stderr=""))[1]
d = component("plain")
rc, out = L._place_resolved(d, "run-tok", {})
check("not on the list: unchanged (in-process)", rc == 0 and ran_inproc, out)
open(os.path.join(TMP, "_common", "standard_runtime_for.txt"), "w").write("# opt-in\nplain\n")
ran_inproc.clear()
rc, out = L._place_resolved(d, "run-tok", {})
check("on the list: placed in the standard runtime (refused here: none certified)", rc == 87 and "runtime/standard" in out and not ran_inproc, out)
os.remove(os.path.join(TMP, "_common", "standard_runtime_for.txt"))
L.subprocess.run = real_run


# ── 137a ─────────────────────────────────────────────────────────────────────────────────────────────────────────
print("[137a] draft runs")
BLOBS = {}


def tgz(files):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w:gz") as tf:
        for n, data in files.items():
            raw = data.encode(); ti = tarfile.TarInfo(n); ti.size = len(raw); tf.addfile(ti, io.BytesIO(raw))
    blob = b.getvalue(); fid = "sha2-256:" + hashlib.sha256(blob).hexdigest(); BLOBS[fid] = blob
    return fid


class _FS:
    def get(self, fid, timeout=None):
        if fid not in BLOBS:
            raise OSError("404")
        return BLOBS[fid]


sys.modules["aos_svc"] = types.SimpleNamespace(client_for=lambda *a, **k: types.SimpleNamespace(filestore=_FS()))
WORLD = {"tenant": "devorg", "env": "development"}


def fake_urlopen(req, timeout=None):
    url = req if isinstance(req, str) else req.full_url
    if url.endswith("/v1/context"):
        return io.BytesIO(json.dumps({"tenant": WORLD["tenant"]}).encode())
    if url.endswith("/v1/tenants/resolve"):
        return io.BytesIO(json.dumps({"environment": WORLD["env"]}).encode())
    raise AssertionError(url)


L.urllib.request.urlopen = fake_urlopen
placed = []
def _fake_place(d, tok, env, label="", profile_default=None, force_l2=False):
    rp = os.path.join(d, "run.py")
    placed.append((d, env, profile_default, force_l2, os.path.isdir(d),
                   os.stat(rp).st_mode if os.path.exists(rp) else 0, os.stat(d).st_mode & 0o777))
    return 0, "ran"


L._place_resolved = _fake_place
META = "component_id: ds:devorg:engine/x\nentrypoint: run.py\n"
good = tgz({"meta.yaml": META, "run.py": ""})
rc, out = L.place_dev("dev-tok", {"TENANT": "someone-else"}, cid="ds:devorg:engine/x", source_file_id=good)
check("runs in standard, with the development organisation's TENANT only",
      rc == 0 and placed and placed[-1][2] == "standard" and placed[-1][1]["TENANT"] == "devorg", out)
check("drafts always run confined (force_l2)", placed[-1][3] is True)
check("the draft folder is readable by the confined user (755)", placed[-1][6] == 0o755, oct(placed[-1][6]))
check("the draft folder exists during the run and is removed after", placed[-1][4] and not os.path.exists(placed[-1][0]))
n = len(placed)
WORLD.update(tenant="city", env="production")
rc, out = L.place_dev("tok", {}, cid="ds:devorg:engine/x", source_file_id=good)
check("refused outside a development organisation", rc == 87 and "not a development organisation" in out and len(placed) == n, out)
WORLD.update(tenant="devorg", env="development")
wrong = "sha2-256:" + "1" * 64; BLOBS[wrong] = BLOBS[good]
rc, out = L.place_dev("tok", {}, cid="ds:devorg:engine/x", source_file_id=wrong)
check("refused when the source does not match its id", rc == 87 and "does not match" in out, out)
rc, out = L.place_dev("tok", {}, cid="ds:devorg:engine/x", source_file_id=tgz({"meta.yaml": META, "../../evil.py": "x"}))
check("refused on a path escape in the archive", rc == 87 and "unsafe path" in out, out)
rc, out = L.place_dev("tok", {}, cid="ds:devorg:engine/x", source_file_id=tgz({"meta.yaml": META.replace("engine/x", "engine/other")}))
check("refused when the draft is another component", rc == 87 and "not ds:devorg:engine/x" in out, out)
rc, out = L.place_dev("tok", {}, cid="ds:devorg:engine/x", source_file_id=None)
check("refused without a staged source", rc == 87, out)
rc, out = L.place_dev("tok", {}, cid="ds:devorg:engine/x", source_file_id=tgz({"meta.yaml": "entrypoint: run.py\n"}))
check("refused when the draft declares no component_id", rc == 87 and "no component_id" in out, out)


def tgz_raw(add):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w:gz") as tf:
        add(tf)
    blob = b.getvalue(); fid = "sha2-256:" + hashlib.sha256(blob).hexdigest(); BLOBS[fid] = blob
    return fid


def member(tf, name, typ=tarfile.REGTYPE, data=b"x", mode=0o644, link=""):
    ti = tarfile.TarInfo(name); ti.type = typ; ti.mode = mode; ti.linkname = link
    ti.size = len(data) if typ == tarfile.REGTYPE else 0
    tf.addfile(ti, io.BytesIO(data) if typ == tarfile.REGTYPE else None)


n0 = len(placed)
rc, out = L.place_dev("tok", {}, cid="ds:devorg:engine/x",
                      source_file_id=tgz_raw(lambda tf: (member(tf, "meta.yaml", data=META.encode(), mode=0o600),
                                                         member(tf, "run.py", data=b"", mode=0o600))))
check("owner-only files become world-readable (644)", rc == 0 and placed[-1][5] & 0o777 == 0o644, oct(placed[-1][5]))
for label, add in [("a device file", lambda tf: (member(tf, "meta.yaml", data=META.encode()), member(tf, "sda", tarfile.BLKTYPE))),
                   ("a FIFO", lambda tf: (member(tf, "meta.yaml", data=META.encode()), member(tf, "p", tarfile.FIFOTYPE))),
                   ("a hardlink", lambda tf: (member(tf, "meta.yaml", data=META.encode()), member(tf, "h", tarfile.LNKTYPE, link="meta.yaml")))]:
    rc, out = L.place_dev("tok", {}, cid="ds:devorg:engine/x", source_file_id=tgz_raw(add))
    check("refused: an archive with %s" % label, rc == 87 and "only files and folders" in out, out)
n = len(placed)
rc, out = L.place_dev("tok", {}, cid="ds:devorg:engine/x",
                      source_file_id=tgz_raw(lambda tf: (member(tf, "meta.yaml", data=META.encode()), member(tf, "run.py", data=b"", mode=0o4755))))
import stat as _st
check("a setuid file unpacks without its setuid bit",
      rc == 0 and len(placed) == n + 1 and not (placed[-1][5] & (_st.S_ISUID | _st.S_ISGID)), oct(placed[-1][5]))
L.UNPACK_MAX_BYTES = 10
rc, out = L.place_dev("tok", {}, cid="ds:devorg:engine/x", source_file_id=tgz({"meta.yaml": META, "run.py": "y" * 100}))
check("refused: an archive bigger than the cap", rc == 87 and "MB" in out, out)
L.UNPACK_MAX_BYTES = 200 * 1024 * 1024
check("no draft folders left behind", not [d for d in os.listdir(os.path.join(L.COMPONENT_CACHE, "_dev"))])


# ── 138 ──────────────────────────────────────────────────────────────────────────────────────────────────────────
print("[138] L2 confinement")
check("not listed: no flags", L._p138_flags("standard", {}) == {"args": [], "network": "", "env": {}})
open(L.P138_FILE, "w").write("standard\n")
a = " ".join(L._p138_flags("standard", {})["args"])
check("listed: every flag", all(f in a for f in ("--user 65534:65534", "--read-only", "--cap-drop ALL",
                                                  "--security-opt no-new-privileges", "--memory 4g", "--pids-limit 512")), a)
check("runtime limits override the defaults", "--memory 8g" in " ".join(L._p138_flags("standard", {"limits": {"memory": "8g"}})["args"]))
check("wired into the docker command", 'cmd += _l2["args"]' in open(L.__file__).read())
_src = open(L.__file__).read()
check("warm containers in a certified runtime get the flags and environment",
      'cmd += _wl2["args"]' in _src and '**_wl2["env"]' in _src)

print("RESULT:", "ALL PASS" if not fails else "FAIL %s" % fails)
sys.exit(1 if fails else 0)
