# Pilot Repositories

The upstream repositories used for Track A are cloned into `adg_pilot/repos/`.
That directory is intentionally ignored by git because the clones are large and
are not part of this project's source. The extracted results in
`adg_pilot/output/` are kept.

## Directory layout

```text
adg_pilot/
  repos/                 # ignored upstream clones (about 4.2 GB total)
  output/                # extracted ADG JSON and Mermaid files
  scripts/extract_track_a.py
  tests/test_track_a.py
```

## Requirements

- `git`
- Network access to GitHub
- About 4.2 GB of free disk space for all 11 repositories

Do not clone with `--depth 1`. The extractor uses `git log` to determine ADR
created and modified dates, so commit history is required. Partial clones with
`--filter=blob:none` are safe because they keep history and fetch blobs lazily.

## Repositories

| Batch | Local directory | GitHub repository | Clone style | Extraction commit | Size |
|---|---|---|---|---|---|
| 1 | `agentic-compliance-auditor` | https://github.com/cherryaugusta/agentic-compliance-auditor.git | Full | `b737ee4631e729395dc82caa28453a1e5dbf1a92` | 7.7 MB |
| 1 | `serve` | https://github.com/ScilifelabDataCentre/serve.git | Full | `5a64b62919cdb6de2c28eb8997afae97ef61f306` | 88 MB |
| 1 | `baserow` | https://github.com/baserow/baserow.git | Full | `aed826c2bd20a13127b1f47a1b42a05a874e6434` | 615 MB |
| 1 | `doc-assistant` | https://github.com/dvmhmdsd/doc-assistant.git | Full | `912449fd8550ff50856278b3778c6ed83ef45a1d` | 2.3 MB |
| 2 | `activepieces` | https://github.com/activepieces/activepieces.git | Full | `8ea8421cd709e5913155d1f8a90f3c68c06553cf` | 1.5 GB |
| 2 | `unleash` | https://github.com/Unleash/unleash.git | Full | `aa5645888f06b5a4bd83742eafc1ba7f952af6f6` | 365 MB |
| 2 | `backstage` | https://github.com/backstage/backstage.git | Partial (`blob:none`) | `3e7b88dd5439be33672b146831f49c8d5a98b3da` | 1.1 GB |
| 3 | `apicurio-registry` | https://github.com/Apicurio/apicurio-registry.git | Partial (`blob:none`) | `f647876799d49d355b317c82e578c45f5b25ffba` | 118 MB |
| 3 | `dependency-track` | https://github.com/DependencyTrack/dependency-track.git | Partial (`blob:none`) | `273f14a7427f882a0773b73657dd8249a25cbd9a` | 92 MB |
| 3 | `james-project` | https://github.com/apache/james-project.git | Partial (`blob:none`) | `38c2e0f0185cfa2f52a415cd6161ceaa3b8a9a63` | 209 MB |
| 3 | `Connector` | https://github.com/eclipse-edc/Connector.git | Partial (`blob:none`) | `3701a5ad2ef7939baf6d065faac567228b2a7370` | 55 MB |

## Clone commands

Run these from the project root.

```bash
mkdir -p adg_pilot/repos

git clone https://github.com/cherryaugusta/agentic-compliance-auditor.git adg_pilot/repos/agentic-compliance-auditor
git clone https://github.com/ScilifelabDataCentre/serve.git adg_pilot/repos/serve
git clone https://github.com/baserow/baserow.git adg_pilot/repos/baserow
git clone https://github.com/dvmhmdsd/doc-assistant.git adg_pilot/repos/doc-assistant

git clone https://github.com/activepieces/activepieces.git adg_pilot/repos/activepieces
git clone https://github.com/Unleash/unleash.git adg_pilot/repos/unleash
git clone --filter=blob:none https://github.com/backstage/backstage.git adg_pilot/repos/backstage

git clone --filter=blob:none https://github.com/Apicurio/apicurio-registry.git adg_pilot/repos/apicurio-registry
git clone --filter=blob:none https://github.com/DependencyTrack/dependency-track.git adg_pilot/repos/dependency-track
git clone --filter=blob:none https://github.com/apache/james-project.git adg_pilot/repos/james-project
git clone --filter=blob:none https://github.com/eclipse-edc/Connector.git adg_pilot/repos/Connector
```

## Pin to the extraction commits

This reproduces the exact repository states used for the reported results.

```bash
git -C adg_pilot/repos/agentic-compliance-auditor checkout --detach b737ee4631e729395dc82caa28453a1e5dbf1a92
git -C adg_pilot/repos/serve checkout --detach 5a64b62919cdb6de2c28eb8997afae97ef61f306
git -C adg_pilot/repos/baserow checkout --detach aed826c2bd20a13127b1f47a1b42a05a874e6434
git -C adg_pilot/repos/doc-assistant checkout --detach 912449fd8550ff50856278b3778c6ed83ef45a1d
git -C adg_pilot/repos/activepieces checkout --detach 8ea8421cd709e5913155d1f8a90f3c68c06553cf
git -C adg_pilot/repos/unleash checkout --detach aa5645888f06b5a4bd83742eafc1ba7f952af6f6
git -C adg_pilot/repos/backstage checkout --detach 3e7b88dd5439be33672b146831f49c8d5a98b3da
git -C adg_pilot/repos/apicurio-registry checkout --detach f647876799d49d355b317c82e578c45f5b25ffba
git -C adg_pilot/repos/dependency-track checkout --detach 273f14a7427f882a0773b73657dd8249a25cbd9a
git -C adg_pilot/repos/james-project checkout --detach 38c2e0f0185cfa2f52a415cd6161ceaa3b8a9a63
git -C adg_pilot/repos/Connector checkout --detach 3701a5ad2ef7939baf6d065faac567228b2a7370
```

## Run the extractor

```bash
for repo in \
  agentic-compliance-auditor serve baserow doc-assistant \
  activepieces unleash backstage \
  apicurio-registry dependency-track james-project Connector
do
  python3 adg_pilot/scripts/extract_track_a.py \
    --repo-path "adg_pilot/repos/$repo" \
    --out-dir adg_pilot/output
done
```

## Tests

```bash
python3 -m unittest discover -s adg_pilot/tests -p 'test_*.py' -v
```

The deterministic rerun test in `adg_pilot/tests/test_track_a.py` re-extracts
`agentic-compliance-auditor`, so it needs that clone to be present.

## Notes

- `adg_pilot/repos/` is already listed in the project `.gitignore`.
- `adg_pilot/output/` is not ignored; it contains the generated comparison
  artifacts.
- Star counts are fetched live from the GitHub API unless `--stars` is passed.
- The extractor prioritizes Java L3 modules when a root Maven/Gradle module
  definition is found, then TypeScript workspaces, then Python packages.
