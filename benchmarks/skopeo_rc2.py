"""Convert the pinned Home Assistant image locally, verify gzip blobs, then upload and read back."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from mihomo_benchmark import measure, require, capture, raw
from skopeo_beta import describe, check_only, same, safe_description
from skopeo_rc import SOURCE, PLATFORM, transfer

TOOL = "quay.io/skopeo/stable@sha256:2681eccb8b02c495b013c2669cbf7f41d5c0b0b0e644e7c69bd3ea9bcb20641f"
GIB = 1024**3
V2S2 = "application/vnd.docker.distribution.manifest.v2+json"
GZIP_LAYER = "application/vnd.docker.image.rootfs.diff.tar.gzip"
HEX = re.compile(r"sha256:([a-f0-9]{64})")

def hash_stream(stream):
    h=hashlib.sha256()
    while True:
        b=stream.read(1024*1024)
        if not b:
            break
        h.update(b)
    return "sha256:"+h.hexdigest()

def file_digest(path):
    with path.open("rb") as stream:
        return hash_stream(stream)

def blob_path(directory, value):
    m=HEX.fullmatch(value)
    if not m:
        raise ValueError("Invalid blob digest")
    return directory/m.group(1)

def verify_local(directory, source):
    start=time.monotonic()
    manifest_path=directory/"manifest.json"
    manifest=json.loads(manifest_path.read_bytes())
    if manifest.get("mediaType")!=V2S2:
        raise ValueError("Local manifest is not Docker schema 2")
    cfg_desc=manifest["config"]
    cfg_path=blob_path(directory,cfg_desc["digest"])
    if cfg_desc["digest"]!=source["config_digest"] or file_digest(cfg_path)!=cfg_desc["digest"] or cfg_path.stat().st_size!=cfg_desc["size"]:
        raise ValueError("Config bytes differ from source")
    cfg=json.loads(cfg_path.read_bytes())
    actual=f"{cfg.get('os')}/{cfg.get('architecture')}"
    if actual!=source["platform"] or cfg.get("variant","")!=source["variant"]:
        raise ValueError("Platform differs")
    diffs=cfg["rootfs"]["diff_ids"]
    if diffs!=source["diff_ids"] or len(diffs)!=len(manifest["layers"]):
        raise ValueError("Rootfs layer list differs")
    checked={}
    for i,(layer,diff) in enumerate(zip(manifest["layers"],diffs)):
        if layer.get("mediaType")!=GZIP_LAYER:
            raise ValueError("Layer is not declared gzip")
        path=blob_path(directory,layer["digest"])
        if path.stat().st_size!=layer["size"]:
            raise ValueError("Layer size mismatch")
        key=layer["digest"]
        if key not in checked:
            if file_digest(path)!=key:
                raise ValueError("Compressed blob hash mismatch")
            with path.open("rb") as fh:
                if fh.read(2)!=b"\x1f\x8b":
                    raise ValueError("Layer does not contain gzip bytes")
            with gzip.open(path,"rb") as stream:
                checked[key]=hash_stream(stream)
        if checked[key]!=diff:
            raise ValueError("Decompressed layer hash differs from upstream")
        print(f"Verified gzip layer {i+1}/{len(diffs)}",flush=True)
    return {"manifest_digest":file_digest(manifest_path),"config_digest":cfg_desc["digest"],
            "platform":actual,"layer_count":len(diffs),"unique_layers":len(checked),
            "compressed_bytes":sum(x["size"] for x in manifest["layers"]),
            "layers":[x["digest"] for x in manifest["layers"]],
            "all_gzip":True,"all_diff_ids_verified":True,
            "seconds":round(time.monotonic()-start,3)}

def write(data, final=False):
    path=Path(os.environ["RUNNER_TEMP"])/"skopeo-rc2.json"
    path.write_text(json.dumps(data,indent=2)+"\n")
    if final:
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as out:
            out.write("## RC2 Zstd to Gzip verification\n\n")
            out.write(f"Final status: {data.get('status')}; stage: {data.get('stage')}\n\n")
            out.write("| Stage | Seconds | Result |\n|---|---:|---|\n")
            for k in ("tool_pull","convert","local_verify","upload","remote_metadata","readback","readback_verify"):
                r=data.get(k)
                if r is not None:
                    out.write(f"| {k} | {r.get('seconds','-')} | {r.get('classification',r.get('decision',r.get('exit_code','verified')))} |\n")
            out.write("\nLocal and readback gates hash every compressed blob and every decompressed layer; the source config digest and platform must match. "
                      "Test repository only. Runner egress is approximate and cache effects may change timings. No remote deletion.\n")
        print("RC2_RESULT="+json.dumps(data,separators=(",",":")),flush=True)

def main():
    data={"source":SOURCE,"status":"failed","stage":"setup"}
    try:
        registry=os.environ["ALIYUN_REGISTRY"].strip()
        namespace=os.environ["ALIYUN_NAME_SPACE"].strip()
        user=os.environ["ALIYUN_REGISTRY_USER"]
        password=os.environ["ALIYUN_REGISTRY_PASSWORD"]
        if not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?",registry) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*",namespace) or not user or not password:
            raise RuntimeError("Invalid registry settings")
        run=os.environ["GITHUB_RUN_ID"]
        attempt=os.environ["GITHUB_RUN_ATTEMPT"]
        if not run.isdigit() or not attempt.isdigit():
            raise RuntimeError("Invalid run identity")
        relative="benchmark-rc2-gzip:run-"+run+"-"+attempt
        target=registry+"/"+namespace+"/"+relative
        data["target"]=relative
        if shutil.disk_usage("/").free < 12*GIB:
            raise RuntimeError("Insufficient disk reserve for local conversion and readback")
        with tempfile.TemporaryDirectory(prefix="skopeo-rc2-") as tmp:
            work=Path(tmp)
            auth=str(work/"auth.json")
            env=dict(os.environ,DOCKER_CONFIG=tmp,REGISTRY_AUTH_FILE=auth,TMPDIR=tmp)
            require(measure(["skopeo","login","--username",user,"--password-stdin",registry],env,90,password),"login")
            source=describe(SOURCE,PLATFORM,env)
            data["source_meta"]=safe_description(source)
            original=json.loads(raw(SOURCE,env))
            data["source_layer_types"]=sorted(set(x.get("mediaType","unknown") for x in original["layers"]))
            if not any(x.endswith("+zstd") for x in data["source_layer_types"]):
                raise RuntimeError("Pinned source no longer demonstrates zstd")
            data["stage"]="tool_pull"
            data["tool_pull"]=measure(["docker","pull","--platform",PLATFORM,TOOL],env,600)
            require(data["tool_pull"],"tool pull")
            ident=capture(["docker","image","inspect","--format","{{.Id}}",TOOL],env).decode().strip()
            data["tool_image_id"]=ident
            base=["docker","run","--rm","--network","host","--user",f"{os.getuid()}:{os.getgid()}",
                  "-v",tmp+":/work","-e","HOME=/work","-e","TMPDIR=/work","--entrypoint","skopeo"]
            data["tool_version"]=capture(base+[ident,"--version"],env).decode().strip()
            if not data["tool_version"].startswith("skopeo version 1.22.3"):
                raise RuntimeError("Unexpected Skopeo version")
            help_text=capture(base+[ident,"copy","--help"],env).decode()
            for flag in ("--dest-compress-format","--dest-force-compress-format","--dest-compress"):
                if flag not in help_text:
                    raise RuntimeError("Required compression flag missing")
            def run_copy(name,flags,src,dst,limit):
                container="rc2-"+run+"-"+attempt+"-"+name
                try:
                    return transfer(base+["--name",container,ident,"copy","--authfile","/work/auth.json"]+flags+[src,dst],env,limit)
                finally:
                    subprocess.run(["docker","rm","-f",container],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30)
            data["stage"]="convert"
            local=work/"converted"
            local.mkdir()
            # Do not upload before verifying actual gzip bytes locally.
            data["convert"]=run_copy("convert",["--format","v2s2","--dest-compress","--dest-compress-format","gzip","--dest-force-compress-format"],
                                     "docker://"+SOURCE,"dir:/work/converted",25*60)
            write(data)
            require(data["convert"],"convert")
            data["stage"]="local_verify"
            data["local_verify"]=verify_local(local,source)
            write(data)
            print("All local gzip blobs and decompressed hashes verified; starting registry upload",flush=True)
            data["stage"]="upload"
            data["upload"]=run_copy("upload",["--preserve-digests"],"dir:/work/converted","docker://"+target,45*60)
            write(data)
            require(data["upload"],"upload")
            data["stage"]="remote_metadata"
            data["remote_metadata"]=check_only(source,target,PLATFORM,env)
            if not same(data["remote_metadata"]["decision"]):
                raise RuntimeError("Remote config/rootfs metadata differs")
            if data["remote_metadata"]["target"]["manifest_digest"]!=data["local_verify"]["manifest_digest"]:
                raise RuntimeError("Registry did not preserve converted manifest")
            write(data)
            # Full readback verifies actual retrievability and all layer bytes, not just metadata.
            data["stage"]="readback"
            back=work/"readback"
            back.mkdir()
            data["readback"]=run_copy("readback",["--preserve-digests"],"docker://"+target,"dir:/work/readback",20*60)
            write(data)
            require(data["readback"],"readback")
            data["stage"]="readback_verify"
            data["readback_verify"]=verify_local(back,source)
            if data["readback_verify"]["manifest_digest"]!=data["local_verify"]["manifest_digest"]:
                raise RuntimeError("Readback manifest differs")
            data["stage"]="complete"
            data["status"]="success"
    except (RuntimeError,OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
        data["error_type"]=type(exc).__name__
        # Only record predefined stage/type; registry details stay in masked job logs.
        print("RC2 failed at "+data["stage"]+" ("+type(exc).__name__+")",flush=True)
    finally:
        write(data,final=True)
    if data["status"]!="success":
        raise SystemExit(1)

if __name__=="__main__":
    main()
