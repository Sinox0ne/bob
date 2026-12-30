"""Prüft, ob es für die Images der Container eine neuere Version gibt.

Vergleicht den lokalen Digest mit dem der Registry (nur HEAD-Anfragen, es wird
nichts heruntergeladen; zählt bei Docker Hub nicht zum Pull-Limit).
"""
import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
])


def parse_ref(ref):
    """'lscr.io/linuxserver/jellyfin:latest' -> (registry, repo, tag); None bei Digest/lokalen Images."""
    if "@" in ref or re.fullmatch(r"(sha256:)?[0-9a-f]{12,64}", ref):
        return None
    name, tag = ref, "latest"
    if ":" in ref.rsplit("/", 1)[-1]:
        name, tag = ref.rsplit(":", 1)
    parts = name.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        reg, repo = parts[0], "/".join(parts[1:])
    else:
        reg, repo = "registry-1.docker.io", name if "/" in name else f"library/{name}"
    if reg == "docker.io":
        reg = "registry-1.docker.io"
    return reg, repo, tag


def _head(url, token=None):
    headers = {"Accept": ACCEPT, "User-Agent": "nodemaster-admin"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, method="HEAD", headers=headers)
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.headers.get("Docker-Content-Digest")


def remote_digest(reg, repo, tag):
    url = f"https://{reg}/v2/{repo}/manifests/{tag}"
    try:
        return _head(url)
    except urllib.error.HTTPError as e:
        if e.code != 401:
            raise
        auth = e.headers.get("WWW-Authenticate", "")
    params = dict(re.findall(r'(\w+)="([^"]*)"', auth))
    realm = params.pop("realm", None)
    if not realm:
        raise RuntimeError("Registry verlangt unbekannte Anmeldung")
    params.setdefault("scope", f"repository:{repo}:pull")
    with urllib.request.urlopen(f"{realm}?{urllib.parse.urlencode(params)}", timeout=15) as r:
        data = json.load(r)
    return _head(url, data.get("token") or data.get("access_token"))


def local_digests(ref):
    p = subprocess.run(["docker", "image", "inspect", ref, "--format", "{{json .RepoDigests}}"],
                       capture_output=True, text=True, timeout=20)
    if p.returncode:
        return None
    return [d.split("@", 1)[1] for d in json.loads(p.stdout or "[]") if "@" in d]


def check(ref):
    """-> {"update": bool|None, "error": str|None}"""
    parsed = parse_ref(ref)
    if not parsed:
        return {"update": None, "error": "lokales Image"}
    local = local_digests(ref)
    if not local:
        return {"update": None, "error": "lokal gebaut"}
    try:
        remote = remote_digest(*parsed)
    except Exception as e:
        return {"update": None, "error": str(e)[:120]}
    if not remote:
        return {"update": None, "error": "kein Digest"}
    return {"update": remote not in local, "error": None}


if __name__ == "__main__":
    import sys
    for ref in sys.argv[1:]:
        print(ref, check(ref))
