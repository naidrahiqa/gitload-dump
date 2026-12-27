#!/usr/bin/env python3
"""Extract partition images from an Android ROM archive.

Supported inputs:
  - OTA archive (zip/tar) containing payload.bin  -> payload-dumper-go
  - block-based OTA (*.new.dat / *.new.dat.br + *.transfer.list) -> sdat2img
  - raw / sparse / lz4 / brotli partition images (*.img, *.img.lz4, *.img.br,
    *.img.ext4[.lz4], etc.)
  - super.img -> unpacked into logical partitions via lpunpack

Usage:
    extract_rom.py <archive> <output_dir> [comma,separated,partitions]

Logs go to stderr; the extraction method (for release notes) goes to stdout.
"""

import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile

BLOCK_SIZE = 4096
SPARSE_MAGIC = b"\x3a\xff\x26\xed"  # 0xED26FF3A little-endian


def log(*args):
    print(*args, file=sys.stderr, flush=True)


def run(cmd):
    log("$", " ".join(str(c) for c in cmd))
    # Keep stdout reserved for the final method string.
    subprocess.run(cmd, check=True, stdout=sys.stderr)


def is_sparse(path):
    with open(path, "rb") as f:
        return f.read(4) == SPARSE_MAGIC


def decompress_to(kind, src, dst):
    """Decompress src into dst using the CLI matching kind (lz4/br/gz)."""
    if kind == "lz4":
        cmd = ["lz4", "-d", "-c", src]
    elif kind == "br":
        cmd = ["brotli", "-d", "-c", src]
    elif kind == "gz":
        cmd = ["gzip", "-d", "-c", src]
    else:
        raise ValueError(f"unknown compression: {kind}")
    with open(dst, "wb") as out:
        subprocess.run(cmd, stdout=out, check=True)


def parse_image_name(name):
    """Return (partition, compression) for image-like entries, else None."""
    fn = os.path.basename(name)
    if not fn or fn.startswith("._"):
        return None
    comp = None
    lower = fn.lower()
    for ext, kind in ((".lz4", "lz4"), (".br", "br"), (".gz", "gz")):
        if lower.endswith(ext):
            comp = kind
            fn = fn[: -len(ext)]
            lower = lower[: -len(ext)]
            break
    if lower.endswith(".img.ext4"):
        part = fn[: -len(".img.ext4")]
    elif lower.endswith(".img.erofs"):
        part = fn[: -len(".img.erofs")]
    elif lower.endswith(".img"):
        part = fn[: -len(".img")]
    else:
        return None
    if not part:
        return None
    return part, comp


def parse_dat_name(name):
    """Return (partition, kind, compression) for block-OTA entries, else None."""
    fn = os.path.basename(name)
    if not fn or fn.startswith("._"):
        return None
    m = re.match(r"^(.+)\.new\.dat(\.br)?$", fn)
    if m:
        return m.group(1), "new", ("br" if m.group(2) else None)
    m = re.match(r"^(.+)\.transfer\.list$", fn)
    if m:
        return m.group(1), "transfer", None
    return None


def selected(name, wanted):
    if not wanted:
        return True
    if name in wanted:
        return True
    base = name
    for suffix in ("_a", "_b"):
        if name.endswith(suffix):
            base = name[: -len(suffix)]
            break
    if base in wanted:
        return True
    for suffix in ("_a", "_b"):
        if name + suffix in wanted:
            return True
    return False


def parse_rangeset(src):
    nums = [int(x) for x in src.split(",")]
    if len(nums) != nums[0] + 1:
        raise ValueError(f"invalid rangeset: {src}")
    return [(nums[i], nums[i + 1]) for i in range(1, len(nums), 2)]


def sdat2img(transfer_list, new_dat, output):
    """Convert an Android block-based OTA (transfer.list + new.dat) to raw img."""
    with open(transfer_list, "r", encoding="utf-8", errors="replace") as f:
        lines = [line.strip() for line in f if line.strip()]
    if len(lines) < 2:
        raise ValueError("transfer list is too short")
    version = int(lines[0])
    # int(lines[1]) is the expected total block count; not strictly needed.
    idx = 2
    if version >= 2:
        idx += 2  # skip stash entries / max stash blocks
    commands = []
    for line in lines[idx:]:
        parts = line.split()
        if not parts:
            continue
        cmd = parts[0]
        if cmd in ("erase", "new", "zero"):
            if len(parts) >= 2:
                commands.append((cmd, parse_rangeset(parts[1])))
        elif cmd[0].isdigit():
            continue
        else:
            raise ValueError(f"unknown transfer command: {cmd}")

    all_ranges = [r for _, ranges in commands for r in ranges]
    if not all_ranges:
        raise ValueError("transfer list has no block ranges")
    max_file_size = max(end for _, end in all_ranges) * BLOCK_SIZE

    with open(new_dat, "rb") as data, open(output, "wb") as out:
        for cmd, ranges in commands:
            if cmd != "new":
                continue
            for begin, end in ranges:
                remaining = (end - begin) * BLOCK_SIZE
                if remaining <= 0:
                    continue
                out.seek(begin * BLOCK_SIZE)
                while remaining > 0:
                    chunk = data.read(min(remaining, 4 * 1024 * 1024))
                    if not chunk:
                        raise ValueError("new.dat is shorter than transfer list expects")
                    out.write(chunk)
                    remaining -= len(chunk)
        if out.tell() < max_file_size:
            out.truncate(max_file_size)
    log(f"      -> {os.path.basename(output)} ({os.path.getsize(output):,} bytes)")


def copy_stream(src, dst, chunk=4 * 1024 * 1024):
    with open(dst, "wb") as out:
        shutil.copyfileobj(src, out, chunk)


class Extractor:
    def __init__(self, out_dir, work_dir, wanted):
        self.out = out_dir
        self.work = work_dir
        self.wanted = wanted
        self.dat_parts = set()
        self.super_files = []
        self.image_count = 0
        self.has_payload = False
        self.payload_path = None

    # --- extraction helpers ------------------------------------------------
    def save_dat_stream(self, src, part, filename):
        d = os.path.join(self.work, "dat", part)
        os.makedirs(d, exist_ok=True)
        dest = os.path.join(d, filename)
        copy_stream(src, dest)
        self.dat_parts.add(part)
        log(f"      + {part}/{filename}")

    def save_super_stream(self, src, comp):
        dest = os.path.join(self.work, "super.img")
        if comp is None:
            copy_stream(src, dest)
        else:
            comp_tmp = os.path.join(self.work, "tmp_compressed")
            copy_stream(src, comp_tmp)
            partial = dest + ".partial"
            decompress_to(comp, comp_tmp, partial)
            os.replace(partial, dest)
            os.remove(comp_tmp)
        self.super_files.append(dest)
        log(f"      + super.img ({os.path.getsize(dest):,} bytes)")

    def save_image_stream(self, src, part, comp):
        dest = os.path.join(self.out, part + ".img")
        if comp is None:
            partial = dest + ".partial"
            copy_stream(src, partial)
            os.replace(partial, dest)
        else:
            comp_tmp = os.path.join(self.work, "tmp_compressed")
            copy_stream(src, comp_tmp)
            partial = dest + ".partial"
            decompress_to(comp, comp_tmp, partial)
            os.replace(partial, dest)
            os.remove(comp_tmp)
        self.image_count += 1
        log(f"      -> {part}.img ({os.path.getsize(dest):,} bytes)")

    # --- archive backends --------------------------------------------------
    def process_zip(self, archive):
        with zipfile.ZipFile(archive) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            payload_info = next(
                (i for i in infos if os.path.basename(i.filename) == "payload.bin"),
                None,
            )
            if payload_info is not None:
                if payload_info.filename == "payload.bin":
                    return self.run_payload(archive)
                dest = os.path.join(self.work, "payload.bin")
                log(f"[*] Mengekstrak {payload_info.filename}...")
                with zf.open(payload_info) as src:
                    copy_stream(src, dest)
                return self.run_payload(dest)

            log("[*] Tidak ada payload.bin; memproses partisi berupa image / block OTA...")
            for info in infos:
                name = info.filename
                if name.startswith("__MACOSX/") or os.path.basename(name).startswith("._"):
                    continue
                dat = parse_dat_name(name)
                if dat is not None:
                    part, kind, _ = dat
                    if not selected(part, self.wanted):
                        continue
                    fname = os.path.basename(name)
                    with zf.open(info) as src:
                        self.save_dat_stream(src, part, fname)
                    continue
                img = parse_image_name(name)
                if img is None:
                    continue
                part, comp = img
                if part != "super" and not selected(part, self.wanted):
                    continue
                with zf.open(info) as src:
                    if part == "super":
                        self.save_super_stream(src, comp)
                    else:
                        self.save_image_stream(src, part, comp)

    def process_tar(self, archive):
        try:
            tf = tarfile.open(archive, mode="r|*")
        except tarfile.TarError:
            raise SystemExit(f"Format arsip tidak dikenali: {archive}")
        with tf:
            for member in tf:
                if not member.isfile():
                    continue
                name = member.name
                if name.startswith("__MACOSX/") or os.path.basename(name).startswith("._"):
                    continue
                if os.path.basename(name) == "payload.bin":
                    dest = os.path.join(self.work, "payload.bin")
                    log(f"[*] Mengekstrak {name}...")
                    src = tf.extractfile(member)
                    if src is not None:
                        with src:
                            copy_stream(src, dest)
                        self.has_payload = True
                        self.payload_path = dest
                    continue
                dat = parse_dat_name(name)
                if dat is not None:
                    part, kind, _ = dat
                    if not selected(part, self.wanted):
                        continue
                    src = tf.extractfile(member)
                    if src is not None:
                        with src:
                            self.save_dat_stream(src, part, os.path.basename(name))
                    continue
                img = parse_image_name(name)
                if img is None:
                    continue
                part, comp = img
                if part != "super" and not selected(part, self.wanted):
                    continue
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src:
                    if part == "super":
                        self.save_super_stream(src, comp)
                    else:
                        self.save_image_stream(src, part, comp)

    # --- format handlers ---------------------------------------------------
    def run_payload(self, payload_input):
        os.makedirs(self.out, exist_ok=True)
        cmd = ["payload-dumper-go", "-o", self.out]
        if self.wanted:
            cmd += ["-p", ",".join(self.wanted)]
        cmd.append(payload_input)
        run(cmd)
        return "payload.bin (payload-dumper-go)"

    def finalize(self):
        methods = []

        if self.has_payload:
            # payload takes precedence over anything else found in the archive
            for fn in os.listdir(self.out):
                path = os.path.join(self.out, fn)
                if os.path.isfile(path) or os.path.islink(path):
                    os.remove(path)
            method = self.run_payload(self.payload_path)
            return method

        if self.dat_parts:
            log("[*] Mengonversi block OTA (.new.dat + .transfer.list) -> .img...")
            for part in sorted(self.dat_parts):
                d = os.path.join(self.work, "dat", part)
                transfer = os.path.join(d, part + ".transfer.list")
                new_dat = os.path.join(d, part + ".new.dat")
                new_br = new_dat + ".br"
                if not os.path.exists(transfer):
                    log(f"[!] {part}: transfer.list tidak ditemukan, dilewati")
                    continue
                if not os.path.exists(new_dat) and os.path.exists(new_br):
                    log(f"      decompress {part}.new.dat.br ...")
                    decompress_to("br", new_br, new_dat)
                    os.remove(new_br)
                if not os.path.exists(new_dat):
                    log(f"[!] {part}: new.dat tidak ditemukan, dilewati")
                    continue
                log(f"      sdat2img {part} ...")
                sdat2img(transfer, new_dat, os.path.join(self.out, part + ".img"))
                shutil.rmtree(d, ignore_errors=True)
            methods.append("block OTA (.new.dat + sdat2img)")

        if self.super_files:
            for super_path in self.super_files:
                log("[*] Memproses super.img ...")
                self.unpack_super(super_path, methods)

        if self.image_count:
            methods.append("image archive")

        if not methods:
            raise SystemExit(
                "Tidak ditemukan payload.bin, partisi block OTA, maupun file .img "
                "yang bisa diekstrak dari arsip ini."
            )
        return " + ".join(dict.fromkeys(methods))

    def unpack_super(self, super_path, methods):
        if self.wanted and "super" in self.wanted:
            dest = os.path.join(self.out, "super.img")
            shutil.copyfile(super_path, dest)
            log(f"      -> super.img ({os.path.getsize(dest):,} bytes)")
            methods.append("super.img")
            if [w for w in self.wanted if w != "super"] == []:
                return

        raw = super_path
        if is_sparse(super_path):
            raw = os.path.join(self.work, "super_raw.img")
            log("[*] super.img sparse -> raw (simg2img)...")
            run(["simg2img", super_path, raw])

        lp_out = os.path.join(self.work, "super_parts")
        os.makedirs(lp_out, exist_ok=True)
        ok = True
        try:
            run(["lpunpack", raw, lp_out])
        except subprocess.CalledProcessError as e:
            log(f"[!] lpunpack gagal ({e}); menyimpan super.img apa adanya")
            ok = False

        extracted = sorted(
            f for f in os.listdir(lp_out) if f.endswith(".img")
        ) if os.path.isdir(lp_out) else []
        kept = 0
        for fn in extracted:
            part = fn[: -len(".img")]
            if not selected(part, self.wanted):
                try:
                    os.remove(os.path.join(lp_out, fn))
                except OSError:
                    pass
                continue
            dest = os.path.join(self.out, fn)
            if os.path.exists(dest):
                os.remove(dest)
            shutil.move(os.path.join(lp_out, fn), dest)
            kept += 1
            log(f"      -> {fn} ({os.path.getsize(dest):,} bytes)")

        if raw != super_path and os.path.exists(raw):
            os.remove(raw)

        if kept > 0:
            methods.append("super.img (lpunpack)")
        elif ok and not self.wanted:
            log("[!] super.img tidak berisi partisi logis; menyimpan super.img apa adanya")
            dest = os.path.join(self.out, "super.img")
            shutil.copyfile(super_path, dest)
            methods.append("super.img")
        elif ok and self.wanted and "super" not in self.wanted:
            log("[!] Tidak ada partisi logis di super.img yang cocok dengan filter")
        else:
            log("[!] Menyimpan super.img apa adanya sebagai fallback")
            dest = os.path.join(self.out, "super.img")
            shutil.copyfile(super_path, dest)
            methods.append("super.img")


def detect_archive(path):
    with open(path, "rb") as f:
        head = f.read(512)
    if head[:4] == b"CrAU":
        return "payload"
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08") or zipfile.is_zipfile(path):
        return "zip"
    if (
        head[:2] == b"\x1f\x8b"
        or head[:6] == b"\xfd7zXZ\x00"
        or head[:3] == b"BZh"
        or head[257:262] == b"ustar"
    ):
        return "tar"
    if tarfile.is_tarfile(path):
        return "tar"
    return None


def main():
    if len(sys.argv) < 3:
        log(__doc__)
        sys.exit(2)
    archive = sys.argv[1]
    out_dir = sys.argv[2]
    wanted_raw = sys.argv[3] if len(sys.argv) > 3 else ""
    wanted = [p.strip() for p in wanted_raw.split(",") if p.strip()]

    if not os.path.isfile(archive):
        raise SystemExit(f"File ROM tidak ditemukan: {archive}")

    kind = detect_archive(archive)
    if kind is None:
        raise SystemExit(
            "Format arsip tidak dikenali (didukung: .zip, .tgz/.tar.gz, .tar, .tar.md5, payload.bin)"
        )

    os.makedirs(out_dir, exist_ok=True)
    for entry in os.listdir(out_dir):
        p = os.path.join(out_dir, entry)
        if os.path.isfile(p) or os.path.islink(p):
            os.remove(p)

    work_dir = os.path.join(os.path.dirname(os.path.abspath(archive)), "work")
    if os.path.exists(work_dir):
        shutil.rmtree(work_dir)
    os.makedirs(work_dir)

    extractor = Extractor(out_dir, work_dir, wanted)
    try:
        if kind == "payload":
            method = extractor.run_payload(archive)
        elif kind == "zip":
            method = extractor.process_zip(archive) or extractor.finalize()
        else:
            extractor.process_tar(archive)
            method = extractor.finalize()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    if not any(f.endswith(".img") for f in os.listdir(out_dir)):
        raise SystemExit("Tidak ada file .img yang dihasilkan.")
    print(method)


if __name__ == "__main__":
    main()
