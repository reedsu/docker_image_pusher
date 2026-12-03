"""Create a deterministic small Zstd OCI image and publish it only locally."""
import hashlib,io,json,os,subprocess,tarfile,time,sys
from pathlib import Path

def digest(data): return "sha256:"+hashlib.sha256(data).hexdigest()
def encode(value): return json.dumps(value,separators=(",",":"),sort_keys=True).encode()
def make(root):
    blobs=root/"blobs"/"sha256";blobs.mkdir(parents=True,exist_ok=True)
    def put(data,media):
        sha=digest(data);(blobs/sha.split(":")[1]).write_bytes(data)
        return {"mediaType":media,"digest":sha,"size":len(data)}
    stream=io.BytesIO()
    with tarfile.open(fileobj=stream,mode="w",format=tarfile.USTAR_FORMAT) as tar:
        payload=b"V1.1.2 isolated digest ledger fixture\n"*256
        info=tarfile.TarInfo("fixture.txt");info.size=len(payload);info.mode=0o644
        info.mtime=0;tar.addfile(info,io.BytesIO(payload))
    raw=stream.getvalue()
    compressed=subprocess.check_output(["zstd","-q","-c","-3"],input=raw)
    layer=put(compressed,"application/vnd.oci.image.layer.v1.tar+zstd")
    cfg=put(encode({"architecture":"amd64","os":"linux","config":{},
        "rootfs":{"type":"layers","diff_ids":[digest(raw)]},
        "history":[{"created_by":"isolated fixture"}]}),"application/vnd.oci.image.config.v1+json")
    manifest=put(encode({"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json",
        "config":cfg,"layers":[layer]}),"application/vnd.oci.image.manifest.v1+json")
    (root/"oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    (root/"index.json").write_bytes(encode({"schemaVersion":2,"manifests":[dict(manifest,annotations={"org.opencontainers.image.ref.name":"fixture"})]}))
    print("FIXTURE_MANIFEST="+manifest["digest"],flush=True)
    return manifest["digest"]

def publish(root):
    subprocess.run(["docker","run","-d","--name","v112-local-registry","-p","127.0.0.1:5000:5000","registry:2"],check=True,timeout=180)
    for _ in range(30):
        if subprocess.run(["curl","-fsS","http://127.0.0.1:5000/v2/"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0: break
        time.sleep(1)
    else: raise RuntimeError("Local registry not ready")
    subprocess.run(["skopeo","copy","--preserve-digests","--dest-tls-verify=false","oci:"+str(root)+":fixture","docker://localhost:5000/v112-fixture:latest"],check=True,timeout=90)
if __name__=="__main__":
    root=Path(sys.argv[1])
    if not root.exists(): make(root)
    publish(root)
