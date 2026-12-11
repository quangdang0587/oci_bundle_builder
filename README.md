# build_app_bundle.py

Builds an offline app bundle (`<chart>-<version>-bundle.tgz`) from a Helm chart in Artifactory.
The tool finds the app in the Helm repo, works out every container image the chart and its
subcharts deploy, pulls those images from Artifactory, and packs them together with the chart
into an OCI layout, using the same bundle format as `ares-msp-builder create bundle`.

There is no hardcoded image list. The images come from the chart itself.

## Requirements

- Python 3.8+ and PyYAML (`pip install pyyaml`)
- `helm` on `PATH` (recommended; the tool can fall back to reading values only, see `--no-helm`)
- An Artifactory API token with read access to `canaveral-helm` and the docker repos

## Environment variables

| Variable | Purpose | Default |
| --- | --- | --- |
| `ART_TOKEN` (or `ARTIFACTORY_TOKEN`) | JFrog API token, sent as `X-JFrog-Art-Api` | required |
| `ART_URL` | Artifactory root URL | `https://artifactory.dyn.ntnxdpro.com/artifactory` |
| `IMAGE_OS` / `IMAGE_ARCH` | Platform picked from multi-arch images | `linux` / `amd64` |

## Quick start

```bash
export ART_TOKEN=<your-token>

# 1. Find the app in the helm repo
python3 build_app_bundle.py --search smsp

# 2. Check which images will be bundled (downloads only the chart)
python3 build_app_bundle.py out/ --app smsp-app-test-qa --version 0.0.31 --list-images

# 3. Build the bundle
python3 build_app_bundle.py out/ --app smsp-app-test-qa --version 0.0.31
```

Leave out `--version` to use the latest version of the chart.

To build from a chart file you already have:

```bash
python3 build_app_bundle.py out/ --chart ./smsp-app-test-qa-0.0.29.tgz
```

The old form `build_app_bundle.py <out> <chart.tgz>` still works.

## Options

| Option | Description |
| --- | --- |
| `out` | Output directory (required unless `--search`) |
| `--search TERM` | List charts whose name contains `TERM`, with latest version and version count |
| `--app NAME` | Chart name in the Helm repo |
| `--version VER` | Chart version (default: latest by semantic version) |
| `--chart PATH` | Use a local chart `.tgz` instead of `--app` |
| `--helm-repo REPO` | Artifactory Helm repo (default `canaveral-helm`) |
| `--docker-repo REPO` | Docker repo for images that don't name one (default `canaveral-legacy-docker`) |
| `-f, --values FILE` | Extra values file, applied on top of the umbrella values (repeatable) |
| `--set KEY=VAL` | Extra `--set` for `helm template` (repeatable; used only by the `helm template` pass) |
| `--exclude REGEX` | Skip image refs matching `REGEX` (repeatable) |
| `--extra-image REF` | Add an image the chart doesn't reference, e.g. `foo:1.0` (repeatable) |
| `--no-helm` | Don't run `helm template`; resolve images from merged values only |
| `--list-images` | Print the resolved image list and stop |

Exactly one of `--search`, `--app` or `--chart` is required.

## Workflow

```mermaid
flowchart TD
    start([build_app_bundle.py]) --> mode{Mode?}

    mode -->|--search TERM| idx1[Fetch helm index.yaml<br/>from canaveral-helm]
    idx1 --> list[Print matching charts<br/>latest version + count]
    list --> done1([Exit])

    mode -->|--app NAME| idx2[Fetch helm index.yaml]
    idx2 --> pick[Pick --version<br/>or latest semver]
    pick --> dl[Download chart .tgz<br/>verify digest]
    mode -->|--chart PATH| local[Use local chart .tgz]

    dl --> resolve
    local --> resolve

    subgraph resolve [Resolve images]
        direction TB
        helm{helm available<br/>and not --no-helm?}
        helm -->|yes| tmpl[helm template<br/>collect image: fields]
        helm -->|no| merge
        tmpl --> merge[Merge values like Helm<br/>umbrella overrides over subchart values<br/>registry/repository from subchart, tag from umbrella]
        merge --> combine[Combine refs + --extra-image<br/>drop --exclude matches<br/>skip templated or untagged refs]
        combine --> dedup[Map to Artifactory repo/path<br/>de-duplicate, warn on multiple tags]
    end

    dedup --> listonly{--list-images?}
    listonly -->|yes| print[Print image list] --> done2([Exit])
    listonly -->|no| pull

    subgraph build [Build bundle]
        direction TB
        pull[For each image: fetch manifest<br/>pick IMAGE_OS/IMAGE_ARCH if multi-arch<br/>download config + layers into out/layout/blobs]
        pull --> chart[Add helm chart as OCI artifact]
        chart --> layout[Write index.json + oci-layout]
        layout --> inner[Pack services-bundle.tgz]
        inner --> meta[Write metadata.json<br/>and services-bundle.json]
        meta --> outer[Pack chart-version-bundle.tgz]
    end

    outer --> done3([Bundle ready])
```

## How images are resolved

1. **Chart lookup.** The tool reads `<ART_URL>/api/helm/<helm-repo>/index.yaml`, picks the
   requested version (or the newest), downloads the `.tgz` into `out/`, and checks its digest.
2. **Rendering.** If `helm` is available, the tool runs `helm template` and collects every `image:` field
   from the rendered manifests, skipping CRDs.
3. **Values merge.** The tool also walks the umbrella chart and every subchart (including
   packaged `charts/*.tgz` and aliased dependencies) and merges values the way Helm does:
   the umbrella's `<subchart-name-or-alias>:` block is merged over that subchart's own `values.yaml`,
   and `global` is passed down. Images are read from `image: {registry, repository, tag}` maps and
   from plain `image: repo:tag` strings. This also picks up images of subcharts that are
   disabled by default.

   The **registry and repository** therefore come from the subchart, and the **tag** comes from
   the umbrella override when there is one. Example from `smsp-app-test-qa`:

   ```yaml
   # smsp-app-test-qa/charts/ikat/values.yaml
   ikatProxy:
     image:
       registry: artifactory.dyn.ntnxdpro.com/canaveral-legacy-docker
       repository: ikat-proxy
       tag: 1709997852-release      # ignored

   # smsp-app-test-qa/values.yaml
   ikat:
     ikatProxy:
       image:
         tag: "1761431047-release"  # used
   ```

   Only `canaveral-legacy-docker/ikat-proxy:1761431047-release` is bundled.

4. **Mapping to Artifactory.** The registry host is stripped. If the path starts with an
   Artifactory repo (`canaveral-*`), that repo is used; otherwise `--docker-repo` is used.
   Images are pulled from `<ART_URL>/api/docker/<repo>/v2/<path>`.
5. **De-duplication.** Identical images are pulled once. If one image still resolves to
   several tags, the tool prints a warning so you can check the chart.

Refs that are still templated (`{{ ... }}`) or that have no tag or digest are skipped with a warning.

## Output

```
out/
├── <chart>-<version>.tgz             # downloaded chart (with --app)
├── layout/                           # OCI layout working directory (blob cache)
├── services-bundle.tgz               # OCI layout: index.json, oci-layout, blobs/
└── <chart>-<version>-bundle.tgz      # final bundle
```

The final bundle contains:

```
./artifacts/services-bundle.tgz   # all images + the helm chart as OCI artifacts
./metadata.json                   # artifact list, sha256, size, version
./services-bundle.json            # docker images (name, tags, namespace) and the helm chart
```

Blobs already in `out/layout/` with a matching sha256 are not downloaded again, so re-running
into the same `out/` directory is fast.

## Troubleshooting

- **`chart X not found; did you mean: ...`**: check the name with `--search`.
- **`version V not found; recent versions: ...`**: pick one of the listed versions.
- **`helm template failed`**: the chart needs values that weren't provided. Pass them with
  `-f`/`--set`. The tool falls back to the values merge on its own, or you can use `--no-helm`.
- **`artifactory HTTP 404` on an image**: the image isn't in the chosen docker repo. Check the
  path printed by `--list-images`, set `--docker-repo`, or drop the image with `--exclude`.
- **An umbrella override seems to be ignored**: the override path must match the
  subchart's values exactly. For example, `zookeeper.image.tag` has no effect when the subchart
  defines `zk.kubernetesZookeeper.image`; Helm ignores it as well.
- **Always run `--list-images` first** to confirm the image list before a full build.
