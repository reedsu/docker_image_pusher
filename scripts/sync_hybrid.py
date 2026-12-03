"""Opt-in hybrid engine; immutable source and legacy target mapping."""
import hashlib
import json
import re
import subprocess
import time
import sync_images as legacy
from plan_sync import proof_valid

SHA = re.compile(r"sha256:[a-f0-9]{64}")
GZIP = {"application/vnd.docker.image.rootfs.diff.tar.gzip",
        "application/vnd.oci.image.layer.v1.tar+gzip"}
ZSTD = {"application/vnd.oci.image.layer.v1.tar+zstd"}
MANIFEST = {"application/vnd.docker.distribution.manifest.v2+json",
            "application/vnd.oci.image.manifest.v1+json"}
CONFIG = {"application/vnd.docker.container.image.v1+json",
          "application/vnd.oci.image.config.v1+json"}

def canonical(ref):
    parts = ref.split("/")
    if len(parts) == 1:
        return "docker.io/library/" + ref
    if "." not in parts[0] and ":" not in parts[0] and parts[0] != "localhost":
        return "docker.io/" + ref
    if parts[0] == "docker.io" and len(parts) == 2:
        return "docker.io/library/" + parts[1]
    return ref

def repo_name(ref):
    name = ref.split("@", 1)[0]
    return name.rsplit(":", 1)[0] if ":" in name.rsplit("/", 1)[-1] else name

def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()

def platform_key(platform):
    parts = platform.split("/")
    if len(parts) not in (2,3):
        raise ValueError("Invalid platform")
    os_name, arch = parts[:2]
    return os_name, arch, parts[2] if len(parts)==3 else ("v8" if arch=="arm64" else "")

def config_platform(cfg):
    arch = cfg.get("architecture")
    return cfg.get("os"), arch, cfg.get("variant") or ("v8" if arch=="arm64" else "")

def select_manifest(doc, platform):
    matches = [x.get("digest","") for x in doc["manifests"]
               if config_platform(x.get("platform",{})) == platform_key(platform)]
    if len(matches)!=1 or not SHA.fullmatch(matches[0]):
        raise ValueError("Missing or ambiguous platform")
    return matches[0]

def metadata(manifest,cfg,manifest_digest,platform):
    if manifest.get("mediaType") not in MANIFEST or manifest.get("schemaVersion")!=2:
        raise ValueError("Unsupported manifest")
    c=manifest["config"]
    layers=manifest["layers"]
    diffs=cfg["rootfs"]["diff_ids"]
    if (c.get("mediaType") not in CONFIG or not isinstance(layers,list)
        or not isinstance(diffs,list) or cfg["rootfs"].get("type")!="layers"
        or len(layers)!=len(diffs) or config_platform(cfg)!=platform_key(platform)):
        raise ValueError("Invalid config or platform")
    for x in [c,*layers]:
        if not SHA.fullmatch(x.get("digest","")) or not isinstance(x.get("size"),int) or x["size"]<0:
            raise ValueError("Invalid descriptor")
    if any(not SHA.fullmatch(x) for x in diffs):
        raise ValueError("Invalid rootfs digest")
    types=[x.get("mediaType","") for x in layers]
    safe=all(t in GZIP|ZSTD for t in types) and not any(x.get("urls") for x in layers)
    return {"manifest":manifest_digest,"config":c["digest"],"platform":platform,
            "diff_ids":diffs,"layers":[x["digest"] for x in layers],
            "types":types,"sizes":[x["size"] for x in layers],"supported":safe}

def equivalent(a,b):
    # Remote metadata equivalence, not a complete layer-download audit.
    return bool(a and b and a["supported"] and b["supported"] and
                all(a[k]==b[k] for k in ("config","platform","diff_ids")))

def skip_equivalent(a,b):
    # Recompressed layers must not be silently treated as identical blobs.
    return bool(equivalent(a,b) and a["layers"]==b["layers"] and a["sizes"]==b["sizes"]
                and [t in ZSTD for t in a["types"]]==[t in ZSTD for t in b["types"]])

def proof_matches(proof,source,dest):
    return bool(proof_valid(proof) and equivalent(source,dest)
                and proof["source_manifest"]==source["manifest"]
                and proof["target_manifest"]==dest["manifest"]
                and proof["config"]==source["config"])

def route(meta):
    return "skopeo" if meta["supported"] and all(t in GZIP for t in meta["types"]) else "docker"

class Hybrid:
    def __init__(self,registry,namespace,authfile,pull_seconds,push_seconds):
        self.registry=registry
        self.namespace=namespace
        self.authfile=authfile
        self.pull_seconds=pull_seconds
        self.push_seconds=push_seconds
        self.proofs={}
        self.last_proof=None

    def login(self,user,password):
        legacy.retry(lambda:legacy.logged(["skopeo","login","--authfile",self.authfile,"--username",user,
                       "--password-stdin",self.registry],"login",60,password),"login")

    def inspect(self,ref,platform,target=False):
        def get(ref,*kind):
            return subprocess.check_output(["skopeo","inspect","--authfile",self.authfile,*kind,
                                            "docker://"+ref],stderr=subprocess.DEVNULL,
                                            timeout=min(90,self.pull_seconds))
        raw=get(ref,"--raw")
        doc=json.loads(raw)
        if "@" in ref and digest(raw)!=ref.rsplit("@",1)[1]:
            raise ValueError("Source digest mismatch")
        if "manifests" in doc:
            if target:
                raise ValueError("Unexpected destination index")
            selected=select_manifest(doc,platform)
        else:
            selected=digest(raw)
        pinned=repo_name(ref)+"@"+selected
        raw=get(pinned,"--raw")
        if digest(raw)!=selected:
            raise ValueError("Manifest digest mismatch")
        manifest=json.loads(raw)
        cfg_bytes=get(pinned,"--raw","--config")
        desc=manifest["config"]
        if digest(cfg_bytes)!=desc["digest"] or len(cfg_bytes)!=desc["size"]:
            raise ValueError("Config digest or size mismatch")
        return pinned,metadata(manifest,json.loads(cfg_bytes),selected,platform)

    def target_meta(self,target,platform):
        try:
            return self.inspect(target,platform,target=True)[1]
        except (ValueError,KeyError,TypeError,OSError,subprocess.SubprocessError):
            return None

    def copy(self,row):
        self.last_proof=None
        platform=row["platform"] or "linux/amd64"
        source=canonical(row["source"])
        target=self.registry+"/"+self.namespace+"/"+row["target"]
        try:
            pinned,meta=self.inspect(source,platform)
        except (ValueError,KeyError,TypeError,OSError,subprocess.SubprocessError) as exc:
            # Never write an unchecked mutable source tag.
            raise legacy.CommandError("resolve",1,"source metadata unavailable or unsupported") from exc
        if not meta["supported"]:
            raise legacy.CommandError("resolve",1,"unverified layer format; use legacy docker explicitly")
        current=self.target_meta(target,platform)
        if skip_equivalent(meta,current):
            return "skipped","verified matching remote metadata"
        proof=self.proofs.get(row["target"])
        if proof_matches(proof,meta,current):
            self.last_proof=proof
            return "skipped","verified prior Docker transfer proof"
        legacy.disk_check()
        engine=route(meta)
        push_budget=self.push_seconds
        if engine=="skopeo":
            try:
                copy_start=time.monotonic()
                legacy.retry_budgeted(lambda remaining:legacy.logged(["skopeo","copy","--authfile",self.authfile,
                    "--preserve-digests","docker://"+pinned,"docker://"+target],
                    "skopeo-copy",remaining),"skopeo-copy",push_budget)
            except legacy.CommandError as exc:
                if legacy.classify(exc)!="compatibility":
                    raise
                print("Skopeo compatibility error; using Docker",flush=True)
                engine="docker-fallback"
                push_budget -= time.monotonic()-copy_start
                if push_budget <= 1:
                    raise legacy.CommandError("push",124,"transfer budget exhausted")
        pushed=None
        if engine!="skopeo":
            pushed=legacy.copy_one(dict(row,source=pinned,platform=platform),self.registry,self.namespace,
                            self.pull_seconds,push_budget)
        dest=self.target_meta(target,platform)
        if not equivalent(meta,dest):
            raise legacy.CommandError("verify",1,"destination metadata not equivalent")
        if engine=="skopeo" and (not skip_equivalent(meta,dest) or meta["manifest"]!=dest["manifest"]):
            raise legacy.CommandError("verify",1,"preserve-digests verification failed")
        if engine!="skopeo" and pushed==dest["manifest"]:
            proof={"kind":"docker-push-v1","source_manifest":meta["manifest"],
                   "target_manifest":dest["manifest"],"config":meta["config"]}
            if proof_valid(proof):
                self.last_proof=proof
        return "success",engine+"; metadata verified"
