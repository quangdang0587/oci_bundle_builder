import argparse
import hashlib
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import tarfile
import urllib.error
import urllib.parse
import urllib.request

import yaml

ARTIFACTORY = os.environ.get("ART_URL", "https://artifactory.dyn.ntnxdpro.com/artifactory")
HELM_REPO = "canaveral-helm"
DOCKER_REPO = "canaveral-legacy-docker"
PLATFORM = (os.environ.get("IMAGE_OS", "linux"), os.environ.get("IMAGE_ARCH", "amd64"))
TOKEN = os.environ.get("ART_TOKEN") or os.environ.get("ARTIFACTORY_TOKEN", "")

DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
MANIFEST_ACCEPT = ", ".join([DOCKER_MANIFEST, OCI_MANIFEST, DOCKER_LIST, OCI_INDEX])
LAYER_TYPES = {
    "application/vnd.docker.image.rootfs.diff.tar.gzip": "application/vnd.oci.image.layer.v1.tar+gzip",
    "application/vnd.oci.image.layer.v1.tar+gzip": "application/vnd.oci.image.layer.v1.tar+gzip",
    "application/vnd.oci.image.layer.v1.tar+zstd": "application/vnd.oci.image.layer.v1.tar+zstd",
    "application/vnd.oci.image.layer.v1.tar": "application/vnd.oci.image.layer.v1.tar",
}

SSL = ssl._create_unverified_context()
LAYOUT = None
BLOBS = None


def request(url, accept=None):
    if not TOKEN:
        raise SystemExit("ART_TOKEN is not set")
    headers = {"X-JFrog-Art-Api": TOKEN}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, headers=headers)
    context = SSL if url.startswith("https:") else None
    try:
        return urllib.request.urlopen(req, context=context, timeout=900)
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", "replace")[:400]
        raise SystemExit("artifactory HTTP %s for %s\n%s" % (err.code, url, body))
    except urllib.error.URLError as err:
        raise SystemExit("cannot reach %s: %s" % (url, err.reason))


def blob_path(digest):
    return os.path.join(BLOBS, digest.split(":", 1)[1])


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_digest(digest):
    if not digest:
        return None
    digest = str(digest).strip().lower()
    if digest.startswith("sha256:"):
        digest = digest.split(":", 1)[1]
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    return digest


def download(url, dest, want=None):
    want = normalize_digest(want)
    if want and os.path.exists(dest) and sha256_file(dest) == want:
        return
    part = dest + ".part"
    h = hashlib.sha256()
    try:
        with request(url) as r, open(part, "wb") as f:
            for chunk in iter(lambda: r.read(1 << 20), b""):
                h.update(chunk)
                f.write(chunk)
    except BaseException:
        if os.path.exists(part):
            os.remove(part)
        raise
    if want and h.hexdigest() != want:
        os.remove(part)
        raise SystemExit("digest mismatch for %s" % url)
    os.rename(part, dest)


def fetch_blob(base, digest):
    download("%s/blobs/%s" % (base, digest), blob_path(digest), digest.split(":", 1)[1])


def write_blob(data):
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    with open(blob_path(digest), "wb") as f:
        f.write(data)
    return digest


def version_key(version):
    version = str(version).lstrip("v").split("+", 1)[0]
    core, _, pre = version.partition("-")
    nums = tuple(int(p) if p.isdigit() else -1 for p in core.split("."))
    pre_key = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.split(r"[.-]", pre)) if pre else ()
    return nums, not pre, pre_key


def load_helm_index(repo):
    url = "%s/api/helm/%s/index.yaml" % (ARTIFACTORY, repo)
    print("fetching %s" % url, flush=True)
    with request(url) as r:
        data = r.read()
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    entries = (yaml.load(data, Loader=loader) or {}).get("entries") or {}
    return {name: sorted(vs, key=lambda e: version_key(e["version"]), reverse=True)
            for name, vs in entries.items() if vs}, url


def search_apps(entries, term):
    names = sorted(n for n in entries if term.lower() in n.lower())
    if not names:
        print("no charts matching %r" % term)
    for name in names:
        print("%-50s latest=%-24s versions=%d" % (name, entries[name][0]["version"], len(entries[name])))


def fetch_chart(entries, index_url, app, version, dest_dir):
    if app not in entries:
        close = sorted(n for n in entries if app.lower() in n.lower())[:20]
        raise SystemExit("chart %s not found%s" % (app, "; did you mean: " + ", ".join(close) if close else ""))
    versions = entries[app]
    if version:
        matches = [e for e in versions if str(e["version"]) == version]
        if not matches:
            raise SystemExit("%s version %s not found; recent versions: %s"
                             % (app, version, ", ".join(str(e["version"]) for e in versions[:10])))
        entry = matches[0]
    else:
        entry = versions[0]
    urls = entry.get("urls") or []
    if not urls:
        raise SystemExit("chart %s %s has no download url in the helm index" % (app, entry["version"]))
    url = urllib.parse.urljoin(index_url, urls[0])
    dest = os.path.join(dest_dir, "%s-%s.tgz" % (app, entry["version"]))
    print("chart download %s" % url, flush=True)
    download(url, dest, entry.get("digest"))
    return dest


def registry_like(value):
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value or "{{" in value or "://" in value or " " in value:
        return False
    return "." in value or "/" in value or value.startswith("canaveral")


def updated_registry(node, inherited):
    registry = inherited
    sources = [node]
    if isinstance(node.get("global"), dict):
        sources.append(node["global"])
    for source in sources:
        for key in ("imageRegistry", "dockerRegistry"):
            if registry_like(source.get(key)):
                registry = source[key].strip().rstrip("/")
        if source is not node and registry_like(source.get("registry")):
            registry = source["registry"].strip().rstrip("/")
    return registry


def join_ref(registry, repository, tag):
    repository = str(repository).strip().strip("/")
    tag = str(tag).strip()
    if not repository or not tag or "{{" in repository or "{{" in tag:
        return ""
    if registry and "{{" not in registry:
        registry = registry.rstrip("/")
        if repository != registry and not repository.startswith(registry + "/"):
            repository = registry + "/" + repository
    if ":" in repository.rsplit("/", 1)[-1]:
        repository = repository.rsplit(":", 1)[0]
    return "%s:%s" % (repository, tag)


def find_images(node, found, values_mode=False, registry=None):
    if isinstance(node, dict):
        if node.get("kind") == "CustomResourceDefinition":
            return
        if values_mode:
            registry = updated_registry(node, registry)
            local = node["registry"].strip().rstrip("/") if registry_like(node.get("registry")) else registry
            if isinstance(node.get("repository"), str) and node.get("tag") not in (None, ""):
                ref = join_ref(local, node["repository"], node["tag"])
                if ref:
                    found.append(ref)
        for key, value in node.items():
            if key == "image" and isinstance(value, str):
                found.append(value)
            else:
                find_images(value, found, values_mode, registry)
    elif isinstance(node, list):
        for item in node:
            find_images(item, found, values_mode, registry)


def load_yaml(data, name):
    if not data:
        return {}
    try:
        doc = yaml.safe_load(data)
    except yaml.YAMLError as err:
        print("warning: skipping %s: %s" % (name, err))
        return {}
    return doc if isinstance(doc, dict) else {}


def merge_values(base, override):
    """Helm coalesce: override wins, maps merge recursively, null removes the key."""
    merged = dict(base)
    for key, value in override.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_values(merged[key], value)
        else:
            merged[key] = value
    return merged


def template_literal_images(data):
    found = []
    for line in data.decode("utf-8", "replace").splitlines():
        if "{{" in line or "}}" in line:
            continue
        match = re.search(r"""image:\s*["']?([^\s"']+)""", line)
        if match:
            found.append(match.group(1))
    return found


def load_chart_tgz(source):
    tar = tarfile.open(source, "r:gz") if isinstance(source, str) else tarfile.open(fileobj=io.BytesIO(source), mode="r:gz")
    with tar:
        files = {m.name.lstrip("./"): tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
    roots = sorted(name[:-len("Chart.yaml")] for name in files if name.count("/") == 1 and name.endswith("/Chart.yaml"))
    if not roots:
        raise SystemExit("no Chart.yaml found in chart archive")
    return load_chart(files, roots[0])


def load_chart(files, root):
    chart = {
        "meta": load_yaml(files.get(root + "Chart.yaml"), root + "Chart.yaml"),
        "values": load_yaml(files.get(root + "values.yaml"), root + "values.yaml"),
        "template_refs": [],
        "subcharts": {},
    }
    if not chart["meta"].get("dependencies") and root + "requirements.yaml" in files:
        chart["meta"]["dependencies"] = load_yaml(files[root + "requirements.yaml"], root + "requirements.yaml").get("dependencies")
    sub_dirs = set()
    for name, data in files.items():
        if not name.startswith(root):
            continue
        rest = name[len(root):]
        base = os.path.basename(rest)
        if rest.startswith("templates/") and base.endswith((".yaml", ".yml", ".tpl")) and "crd" not in base.lower():
            chart["template_refs"] += template_literal_images(data)
        elif rest.startswith("charts/"):
            parts = rest.split("/")
            if len(parts) == 2 and base.endswith(".tgz"):
                sub = load_chart_tgz(data)
                chart["subcharts"][sub["meta"].get("name") or base[:-4]] = sub
            elif len(parts) == 3 and parts[2] == "Chart.yaml":
                sub_dirs.add(parts[1])
    for sub_dir in sub_dirs:
        sub = load_chart(files, "%scharts/%s/" % (root, sub_dir))
        chart["subcharts"][sub["meta"].get("name") or sub_dir] = sub
    return chart


def chart_value_images(chart, overrides, parent_global, found, label):
    """Collect images from a chart's values after applying the parent's overrides, like helm does."""
    values = merge_values(chart["values"], overrides)
    values["global"] = merge_values(values.get("global") or {}, parent_global)

    used = []
    for dep in chart["meta"].get("dependencies") or []:
        sub = chart["subcharts"].get(dep.get("name"))
        if sub is not None:
            used.append((dep.get("alias") or dep["name"], sub))
    for name, sub in chart["subcharts"].items():
        if not any(s is sub for _, s in used):
            used.append((name, sub))
    keys = {key for key, _ in used}

    find_images({k: v for k, v in values.items() if k not in keys}, found, values_mode=True)
    found += chart["template_refs"]
    for key, sub in used:
        sub_overrides = values.get(key) if isinstance(values.get(key), dict) else {}
        chart_value_images(sub, sub_overrides, values["global"], found, "%s/%s" % (label, key))


def values_image_refs(chart_tgz, values_files):
    overrides = {}
    for values_file in values_files:
        with open(values_file, "rb") as f:
            overrides = merge_values(overrides, load_yaml(f.read(), values_file))
    found = []
    chart = load_chart_tgz(chart_tgz)
    chart_value_images(chart, overrides, {}, found, chart["meta"].get("name", ""))
    return found


def image_ref_qualified(ref):
    ref = ref.strip().strip("\"'")
    if not ref or "{{" in ref:
        return False
    body = ref.split("@", 1)[0]
    if ":" in body.rsplit("/", 1)[-1]:
        body = body.rsplit(":", 1)[0]
    return "/" in body


def chart_image_refs(chart_tgz, values_files, sets, use_helm):
    rendered = []
    helm_ok = False
    if use_helm:
        helm = shutil.which("helm")
        if not helm:
            print("warning: helm not found; scanning chart values only, templated images may be missed")
        else:
            cmd = [helm, "template", "ntnx", chart_tgz]
            for values_file in values_files:
                cmd += ["-f", values_file]
            for item in sets:
                cmd += ["--set", item]
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode:
                tail = "\n".join((result.stderr or result.stdout).strip().splitlines()[-20:])
                print("warning: helm template failed; scanning chart values instead\n%s" % tail)
            else:
                helm_ok = True
                for doc in re.split(r"^---\s*$", result.stdout, flags=re.M):
                    try:
                        find_images(yaml.safe_load(doc), rendered)
                    except yaml.YAMLError as err:
                        print("warning: skipping unparsable rendered document: %s" % err)
    static = values_image_refs(chart_tgz, values_files)
    if helm_ok:
        # Bare name:tag values are already rendered by helm. Keep only refs that
        # name a registry path, so disabled components with a full image still
        # get packed and short names are not pulled from the wrong repository.
        static = [ref for ref in static if image_ref_qualified(ref)]
    return rendered + static


def parse_image(ref, default_repo):
    """Split an image ref into (artifactory docker repo, image path, tag, manifest reference)."""
    ref = ref.strip().strip("\"'")
    digest = None
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    path, tag = ref, None
    if ":" in ref.rsplit("/", 1)[-1]:
        path, tag = ref.rsplit(":", 1)
    parts = path.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        parts = parts[1:]
    if len(parts) > 1 and (parts[0] == default_repo or parts[0].startswith("canaveral-")):
        repo, parts = parts[0], parts[1:]
    else:
        repo = default_repo
    return repo, "/".join(parts), tag or digest, digest or tag


def collect_images(refs, default_repo, excludes):
    images, seen = [], set()
    for raw in refs:
        raw = raw.strip()
        if not raw or "{{" in raw or raw.endswith(":"):
            print("warning: skipping unresolved image ref %r" % raw)
            continue
        if any(re.search(p, raw) for p in excludes):
            print("excluded %s" % raw)
            continue
        image = parse_image(raw, default_repo)
        if not image[2]:
            print("warning: skipping image without tag or digest %r" % raw)
            continue
        if image not in seen:
            seen.add(image)
            images.append(image)
    tags = {}
    for repo, path, tag, _ in images:
        tags.setdefault((repo, path), []).append(tag)
    for (repo, path), found in tags.items():
        if len(found) > 1:
            print("warning: %s/%s resolved to several tags: %s" % (repo, path, ", ".join(found)), flush=True)
    return images


def get_manifest(base, ref, label):
    with request("%s/manifests/%s" % (base, ref), MANIFEST_ACCEPT) as r:
        manifest = json.loads(r.read().decode())
        media_type = manifest.get("mediaType") or r.headers.get("Content-Type", "").split(";")[0].strip()
    if media_type in (DOCKER_LIST, OCI_INDEX) or ("manifests" in manifest and "layers" not in manifest):
        chosen = None
        for item in manifest.get("manifests") or []:
            platform = item.get("platform") or {}
            if platform.get("os") == "unknown" or not item.get("digest"):
                continue
            if (platform.get("os"), platform.get("architecture")) == PLATFORM:
                return get_manifest(base, item["digest"], label)
            if chosen is None:
                chosen = item
        if not chosen:
            raise SystemExit("no usable manifest for %s" % label)
        platform = chosen.get("platform") or {}
        print("warning: no %s/%s manifest for %s; using %s/%s" % (
            PLATFORM[0], PLATFORM[1], label, platform.get("os"), platform.get("architecture")), flush=True)
        return get_manifest(base, chosen["digest"], label)
    if media_type not in (DOCKER_MANIFEST, OCI_MANIFEST) and "layers" not in manifest:
        raise SystemExit("unexpected manifest type for %s: %s" % (label, media_type or "unknown"))
    return manifest


def add_image(repo, path, tag, ref):
    base = "%s/api/docker/%s/v2/%s" % (ARTIFACTORY, repo, path)
    label = "%s/%s:%s" % (repo, path, tag)
    manifest = get_manifest(base, ref, label)
    fetch_blob(base, manifest["config"]["digest"])
    layers = []
    for layer in manifest["layers"]:
        if layer["mediaType"] not in LAYER_TYPES:
            raise SystemExit("unexpected layer type for %s: %s" % (label, layer["mediaType"]))
        fetch_blob(base, layer["digest"])
        size = layer.get("size")
        if size is None:
            size = os.path.getsize(blob_path(layer["digest"]))
        layers.append({"mediaType": LAYER_TYPES[layer["mediaType"]], "digest": layer["digest"], "size": size})
    config_size = manifest["config"].get("size")
    if config_size is None:
        config_size = os.path.getsize(blob_path(manifest["config"]["digest"]))
    oci = {
        "schemaVersion": 2,
        "mediaType": OCI_MANIFEST,
        "config": {"mediaType": OCI_CONFIG, "digest": manifest["config"]["digest"], "size": config_size},
        "layers": layers,
    }
    data = json.dumps(oci, separators=(",", ":")).encode()
    name = path.rsplit("/", 1)[-1]
    print("image %s layers=%d" % (label, len(layers)), flush=True)
    return {"mediaType": OCI_MANIFEST, "digest": write_blob(data), "size": len(data),
            "annotations": {"org.opencontainers.image.ref.name": "%s:%s" % (name, tag)}}


def add_chart(path):
    with tarfile.open(path, "r:gz") as t:
        member = next(m for m in t.getmembers() if m.name.count("/") == 1 and m.name.endswith("/Chart.yaml"))
        meta = yaml.safe_load(t.extractfile(member).read())
    with open(path, "rb") as f:
        content = f.read()
    config = json.dumps(meta, separators=(",", ":")).encode()
    manifest = {
        "schemaVersion": 2,
        "mediaType": OCI_MANIFEST,
        "config": {"mediaType": "application/vnd.cncf.helm.config.v1+json", "digest": write_blob(config), "size": len(config)},
        "layers": [{"mediaType": "application/vnd.cncf.helm.chart.content.v1.tar+gzip",
                    "digest": write_blob(content), "size": len(content)}],
        "annotations": {"org.opencontainers.image.title": meta["name"],
                        "org.opencontainers.image.version": str(meta["version"]),
                        "org.opencontainers.image.description": meta.get("description") or ""},
    }
    data = json.dumps(manifest, separators=(",", ":")).encode()
    print("chart %s:%s" % (meta["name"], meta["version"]), flush=True)
    entry = {"mediaType": OCI_MANIFEST, "digest": write_blob(data), "size": len(data),
             "annotations": {"org.opencontainers.image.ref.name": "%s:%s" % (meta["name"], meta["version"])}}
    return entry, meta["name"], str(meta["version"])


def add_bytes(tar, name, data):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def add_dir(tar, name):
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    tar.addfile(info)


def parse_args():
    p = argparse.ArgumentParser(
        description="Build an app bundle from a helm chart in Artifactory, pulling every image the chart references. "
                    "Set ART_TOKEN to a JFrog API token. ART_URL overrides the Artifactory root.",
        epilog="examples:\n"
               "  %(prog)s --search ncm\n"
               "  %(prog)s out/ --app smsp-app-test-qa --list-images\n"
               "  %(prog)s out/ --app smsp-app-test-qa --version 0.0.31\n"
               "  %(prog)s out/ --chart ./my-chart-1.0.0.tgz",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("out", nargs="?", help="output directory")
    p.add_argument("legacy_chart", nargs="?", help=argparse.SUPPRESS)
    p.add_argument("--app", help="chart name in the helm repo")
    p.add_argument("--version", help="chart version (default: latest)")
    p.add_argument("--chart", help="local chart .tgz instead of --app")
    p.add_argument("--search", metavar="TERM", help="list charts in the helm repo whose name contains TERM")
    p.add_argument("--helm-repo", default=HELM_REPO, help="artifactory helm repo (default: %(default)s)")
    p.add_argument("--docker-repo", default=DOCKER_REPO,
                   help="artifactory docker repo for images without an explicit repo (default: %(default)s)")
    p.add_argument("-f", "--values", action="append", default=[], help="extra values file for helm template")
    p.add_argument("--set", action="append", default=[], help="extra --set for helm template")
    p.add_argument("--exclude", action="append", default=[], metavar="REGEX", help="skip image refs matching REGEX")
    p.add_argument("--extra-image", action="append", default=[], metavar="REF", help="add an image not in the chart")
    p.add_argument("--no-helm", action="store_true", help="scan values.yaml instead of running helm template")
    p.add_argument("--list-images", action="store_true", help="print the resolved images and stop")
    args = p.parse_args()
    args.chart = args.chart or args.legacy_chart
    if sum(bool(x) for x in (args.app, args.chart, args.search)) != 1:
        p.error("exactly one of --app, --chart or --search is required")
    if not args.search and not args.out:
        p.error("output directory is required")
    return args


def main():
    global LAYOUT, BLOBS
    args = parse_args()
    if not TOKEN:
        raise SystemExit("ART_TOKEN is not set")

    if args.search:
        entries, _ = load_helm_index(args.helm_repo)
        search_apps(entries, args.search)
        return

    LAYOUT = os.path.join(args.out, "layout")
    BLOBS = os.path.join(LAYOUT, "blobs", "sha256")
    os.makedirs(BLOBS, exist_ok=True)

    chart_tgz = args.chart
    if args.app:
        entries, index_url = load_helm_index(args.helm_repo)
        chart_tgz = fetch_chart(entries, index_url, args.app, args.version, args.out)

    refs = chart_image_refs(chart_tgz, args.values, args.set, not args.no_helm) + args.extra_image
    images = collect_images(refs, args.docker_repo, args.exclude)
    print("resolved %d images:" % len(images))
    for repo, path, tag, _ in images:
        print("  %s/%s:%s" % (repo, path, tag))
    if args.list_images:
        return
    if not images:
        raise SystemExit("no images found in chart %s" % chart_tgz)

    entries = [add_image(*image) for image in images]
    chart_entry, chart_name, chart_version = add_chart(chart_tgz)
    entries.append(chart_entry)
    with open(os.path.join(LAYOUT, "index.json"), "w") as f:
        json.dump({"schemaVersion": 2, "manifests": entries}, f, indent=2)
    with open(os.path.join(LAYOUT, "oci-layout"), "w") as f:
        json.dump({"imageLayoutVersion": "1.0.0"}, f)

    inner = os.path.join(args.out, "services-bundle.tgz")
    with tarfile.open(inner, "w:gz", compresslevel=1) as t:
        add_dir(t, "./")
        for top in ("index.json", "oci-layout"):
            t.add(os.path.join(LAYOUT, top), "./" + top)
        add_dir(t, "./blobs/")
        add_dir(t, "./blobs/sha256/")
        for blob in sorted(os.listdir(BLOBS)):
            t.add(os.path.join(BLOBS, blob), "./blobs/sha256/" + blob)

    services = {}
    for repo, path, tag, _ in images:
        name = path.rsplit("/", 1)[-1]
        namespace = "/".join([repo] + path.split("/")[:-1])
        service = services.setdefault(name, {"image": "", "name": "", "tag": [], "version": "", "sha256": "", "filer": "",
                                             "namespace": namespace, "image_type": "docker"})
        if service["namespace"] != namespace:
            print("warning: %s resolved in more than one namespace (%s, %s)" % (
                name, service["namespace"], namespace), flush=True)
        if tag not in service["tag"]:
            service["tag"].append(tag)
    services[chart_name] = {"image": "", "name": "", "tag": [chart_version], "version": "", "sha256": "", "filer": "",
                            "namespace": "", "image_type": "helm"}
    metadata = {
        "artifacts": {"services-bundle": [{"image_type": "services-bundle", "name": "services-bundle.tgz",
                                           "path": "artifacts/services-bundle.tgz", "sha256": sha256_file(inner),
                                           "size": os.path.getsize(inner), "version": ""}]},
        "bundle": True, "bundle_name": "bundle.tar.gz", "dependencies": [], "platform_bundle": False,
        "pc_registry": False, "rim_url": "", "spec": "v2", "version": chart_version, "provenance": False,
    }

    outer = os.path.join(args.out, "%s-%s-bundle.tgz" % (chart_name, chart_version))
    with tarfile.open(outer, "w:gz", compresslevel=1) as t:
        add_dir(t, "./")
        add_dir(t, "./artifacts/")
        t.add(inner, "./artifacts/services-bundle.tgz")
        add_bytes(t, "./metadata.json", json.dumps(metadata, indent=4).encode())
        add_bytes(t, "./services-bundle.json", json.dumps(services, indent=4).encode())
    print("bundle %s size=%d sha256=%s" % (outer, os.path.getsize(outer), sha256_file(outer)))


if __name__ == "__main__":
    main()
