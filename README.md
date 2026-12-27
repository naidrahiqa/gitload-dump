# gitload-dump

A single-purpose GitHub Actions workflow that downloads an Android ROM/OTA package, extracts its partition images, and publishes the resulting `.img` files as a GitHub Release — no local setup, no build machine needed.

The workflow lives in [`.github/workflows/dump.yml`](.github/workflows/dump.yml) (`Dump OTA Payload`), with helper scripts in [`.github/scripts/`](.github/scripts). It is triggered manually (`workflow_dispatch`) only.

## Supported ROM formats

The extractor detects the archive contents automatically — a `payload.bin` is **not** required:

| What's in the archive | How it is dumped |
| --------------------- | ---------------- |
| `payload.bin` (zip or tar/tgz, root or nested) | [payload-dumper-go](https://github.com/ssut/payload-dumper-go) v2.1.0 |
| Block-based OTA: `*.new.dat` / `*.new.dat.br` + `*.transfer.list` | Built-in `sdat2img` conversion to raw `*.img` |
| Raw or prebuilt images: `*.img`, `*.img.lz4`, `*.img.br`, `*.img.ext4`, `*.img.ext4.lz4` | Extracted (and decompressed) as-is; works for fastboot ROM `.zip`/`.tgz`/`.tar`/`.tar.md5` |
| `super.img` (raw or sparse, optionally `.lz4`/`.br`) | Unsparsed with `simg2img` if needed, then logical partitions unpacked with [lpunpack-go](https://github.com/soe1hom-arch/lpunpack-go) |
| Raw `payload.bin` file (`.bin`) | `payload-dumper-go` |

If an archive contains `payload.bin`, the payload path is used (other files in the archive are ignored). Otherwise, block-OTA partitions and standalone images found in the same archive are extracted together — e.g. an old OTA zip with `boot.img` + `system.new.dat.br` yields both `boot.img` and `system.img`.

## Features

- **Direct ROM download** with `aria2c` (16 connections), falling back to `curl --retry 3` if aria2c fails.
- **Gofile share links** (`https://gofile.io/d/<code>`) are resolved automatically to a direct download URL (guest account + download cookie handled by the workflow).
- **PixelDrain links** (`https://pixeldrain.com/u/<id>`) are resolved via the PixelDrain API to get the real filename and direct download URL.
- **Format auto-detection** for payload OTAs, block-based OTAs, image archives, Samsung-style `.tar.md5`/`.img.lz4`, and `super.img` fastboot ROMs.
- **Automatic device codename detection** from the OTA filename:
  - `*-ota-*` → text before `-ota-`
  - `miui_*Global_*` → text between `miui_` and `Global_`
  - `lineage-*.zip` → the last `-` separated token
  - otherwise: the filename without extension (spaces become `_`)
- **Selective dumping**: pass a comma-separated partition list, or leave it empty to dump every partition/image in the ROM. For `super.img`, names without slot suffix (e.g. `system`) also match `system_a` / `system_b`.
- **Disk space preparation**: removes preinstalled toolchains (`dotnet`, `ghc`, Android SDK, CodeQL) from the runner before downloading the ROM.
- **Release publishing**: creates (or updates) a GitHub Release with a generated table of files, sizes and download links, plus the extraction method used.
- **Concurrency control**: runs are grouped by ROM URL (`cancel-in-progress: false`), so two runs against the same URL queue instead of racing.

## Inputs

| Input | Required | Default | Description |
| ----- | -------- | ------- | ----------- |
| `ota_url` | yes | — | Direct URL to the ROM file (`.zip`, `.tgz`, `.tar.gz`, `.tar`, `.tar.md5`, `.tar.xz`, `.bin`), a Gofile share link (`https://gofile.io/d/<code>`), or a PixelDrain link (`https://pixeldrain.com/u/<id>`). Query strings and SourceForge `/download` suffixes are stripped before deriving the filename. |
| `partitions` | no | `""` | Comma-separated list of partitions to dump (e.g. `system,vendor,boot`). Empty = all partitions. Spaces are removed. |

## Outputs

- Dumped `*.img` files uploaded to a **GitHub Release** tagged `dump-<rom-name-without-extension>` (e.g. `dump-ota_alioth_global`), titled `<device> — <filename>` and marked `--latest`.
- Release notes generated automatically: device, source ROM URL, UTC dump timestamp, extraction method, partition selection, and a table of every dumped image with its size and download link.
- Re-running the same URL overwrites the assets on the existing tag (`gh release upload --clobber`).

## Usage

1. Open the repository's **Actions** tab.
2. Select the **Dump OTA Payload** workflow in the left sidebar.
3. Click **Run workflow**.
4. Fill in `ota_url` with a direct link to the ROM file, a Gofile share link, or a PixelDrain link, and optionally `partitions`.
5. Wait for the run to finish, then grab the images from the **Releases** page.

## Behavior details & limits

- Runner: `ubuntu-latest`, **job timeout is 120 minutes** (includes download + extraction + upload).
- Accepted archive names: `.zip`, `.tgz`, `.tar.gz`, `.tar`, `.tar.md5`, `.tar.xz`, `.bin`. Format is detected from file contents after download.
- Images inside the archive are kept as-is (sparse stays sparse; `.lz4`/`.br` are decompressed; `.img.ext4` is normalized to `.img`).
- `super.img` is unpacked into its logical partitions (output names follow the metadata, e.g. `system_a.img`); the raw `super.img` itself is only included when requested via `partitions=super` or as a fallback if unpacking fails.
- **2 GiB per file limit**: images larger than 2147483648 bytes are not uploaded (GitHub Release asset limit); they are still listed under a "not uploaded" section in the release notes. If nothing fits under the limit, the release is created with notes only.
- `super.img` extraction uses **lpunpack-go v1.0.7**; sparse images use `simg2img` (`android-sdk-libsparse-utils`).
- Gofile resolution relies on Gofile's current web API/token script (`wt.obf.js`); if Gofile changes it, the resolver script may need updating. Password-protected or multi-file links are not supported.
- Not supported: encrypted/proprietary packages such as `.ozip`, `.kdz`, `.ofp`, `.pac`, `.ftf`, or nested archives inside archives.
- Requires `contents: write` permission (provided via the default `GITHUB_TOKEN`).

## Requirements

- A GitHub account with permission to run workflows on this repository.
- A reachable download URL (direct or Gofile share link) to a ROM containing one of the supported formats.

## Notes

No source code to build — everything happens on the runner. If you fork the repository, make sure the workflow file (and `.github/scripts/`) exists on the default branch before dispatching it.
