"""Assemble the macOS app, then sign and verify it before distribution."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import posixpath
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.request import urlopen
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent
CACHE = HERE / ".bundle/mac-cache"
PACKAGE = json.loads((HERE / "package.json").read_text(encoding="utf-8"))
NAME, VERSION = PACKAGE["productName"], PACKAGE["version"]
BUNDLE = NAME + ".app/Contents/"
RES = BUNDLE + "Resources/"
IDENTIFIER = "org.hdu-badminton.assistant"
OUT = HERE / "out/releases" / VERSION / "macOS"
SOURCES = ("venue_api", "venue_desktop", "venue_session", "venue_engine",
           "venue_supervisor", "venue_history", "venue_notice")
UI = ("index.html", "style.css", "renderer.js", "history.js", "court-order.js", "date-time.js", "mark.svg")
ARCHES = {
    "arm64": ("aarch64", 0x0100000C,
              "8bdf5d55fbcc2c348b5d34b9e87a364cd2947d00b7c8bfadc6cc50233cd79ac6",
              "7b8d00b751db21cea87dc551a8f8165147c5fbc5251d5537d7e5497dde00a219"),
    "x64": ("x86_64", 0x01000007,
            "64117e1344ea01b749d8ce17b2cfe850e1b321adf844ae9cbfb7a7bfdca11a20",
            "f12e0504397683d6be0745ffd4c39ef45a455cec169adf35c628840d06133773"),
}


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def checked(path, expected, url=None):
    if not path.is_file() and url:
        temporary = path.with_suffix(".part")
        with urlopen(url, timeout=150) as download, temporary.open("wb") as f:
            shutil.copyfileobj(download, f)
        if digest(temporary) != expected:
            raise ValueError(f"Checksum mismatch: {url}")
        temporary.replace(path)
    if digest(path) != expected:
        raise ValueError(f"Checksum mismatch: {path}")
    return path


def put(z, name, data, mode=stat.S_IFREG | 0o644):
    if PurePosixPath(name).is_absolute() or ".." in name.split("/") or "\\" in name:
        raise ValueError(name)
    item = ZipInfo(name, time.localtime()[:6])
    item.create_system = 3
    item.external_attr = (mode << 16) | (16 if name.endswith("/") else 0)
    z.writestr(item, data, compress_type=ZIP_DEFLATED, compresslevel=5)


def electron(z, archive):
    with ZipFile(archive) as source:
        for entry in source.infolist():
            relative = entry.filename
            if not relative.startswith("Electron.app/"):
                if relative in ("LICENSE", "LICENSES.chromium.html"):
                    put(z, RES + "licenses/electron/" + relative, source.read(entry))
                continue
            if relative.endswith("/default_app.asar"):
                continue
            name = relative.replace("Electron.app/", NAME + ".app/", 1).replace("Electron Helper", NAME + " Helper")
            if name == BUNDLE + "MacOS/Electron":
                name = BUNDLE + "MacOS/" + NAME
            data = source.read(entry)
            if name.endswith(".app/Contents/Info.plist"):
                info = plistlib.loads(data)
                app_name = PurePosixPath(name).parents[1].stem
                main = name == BUNDLE + "Info.plist"
                info.update(CFBundleName=app_name, CFBundleDisplayName=app_name,
                            CFBundleExecutable=app_name, CFBundleVersion=VERSION,
                            CFBundleShortVersionString=VERSION,
                            CFBundleIdentifier=IDENTIFIER if main else IDENTIFIER + ".helper")
                if main:
                    info.pop("ElectronAsarIntegrity", None)
                    info["LSApplicationCategoryType"] = "public.app-category.sports"
                    info["NSHumanReadableCopyright"] = PACKAGE["author"]
                    for key in list(info):
                        if key.endswith("UsageDescription") or key == "NSAppTransportSecurity":
                            del info[key]
                    info["NSAppleEventsUsageDescription"] = "按你的设置退出并重新打开钉钉，以核验场馆登录。"
                data = plistlib.dumps(info)
            elif name == RES + "electron.icns":
                data = (CACHE / "app.icns").read_bytes()
            put(z, name, data, entry.external_attr >> 16)


def runtime(z, archive):
    with tarfile.open(archive, "r:gz") as source:
        for entry in source:
            # Only the embedded interpreter, shared libraries and standard library.
            name = entry.name
            if not (name in ("python/bin/python3.12", "python/lib/libpython3.12.dylib")
                    or name.startswith("python/lib/python3.12/")):
                continue
            if "/site-packages/" in name or "/_tkinter." in name or name.endswith(".a"):
                continue
            if entry.isfile():
                put(z, RES + name, source.extractfile(entry).read(),
                    stat.S_IFREG | (0o755 if entry.mode & 0o111 else 0o644))
            elif entry.issym():
                put(z, RES + name, entry.linkname.encode(), stat.S_IFLNK | 0o777)


def application(z):
    manifest = {k: PACKAGE[k] for k in ("name", "productName", "version", "main", "description", "author")}
    put(z, RES + "app/package.json", json.dumps(manifest).encode())
    for filename in ["main.cjs", "preload.cjs"] + ["ui/" + file for file in UI]:
        put(z, RES + "app/" + filename, (HERE / filename).read_bytes())
    for module in SOURCES:
        put(z, RES + "venue-engine/" + module + ".py", (HERE.parent / (module + ".py")).read_bytes())
    tools = CACHE / "tools"
    if not (tools / "certifi/cacert.pem").is_file():
        subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--target", str(tools),
                        "certifi==2026.11.20"], check=True)
    certs = checked(tools / "certifi/cacert.pem", "bb92c6ac31c92f4f553bffd6bf093db02c858c23e111b0b4df9bafa3fdbe00d1")
    put(z, RES + "certifi/cacert.pem", certs.read_bytes())
    put(z, RES + "certifi/LICENSE", (tools / "certifi-2026.11.20.dist-info/licenses/LICENSE").read_bytes())


def verify(path, cpu, signed=False):
    with ZipFile(path) as z:
        names = set(z.namelist())
        if len(names) != len(z.infolist()) or z.testzip():
            raise ValueError("Duplicate or corrupt ZIP entry")
        executables = [RES + "python/bin/python3.12", BUNDLE + "Frameworks/Electron Framework.framework/Versions/A/Electron Framework"]
        if signed:
            z.getinfo(BUNDLE + "_CodeSignature/CodeResources")
        for entry in z.infolist():
            name = entry.filename
            if not name.startswith(NAME + ".app/"):
                raise ValueError(name)
            if stat.S_ISLNK(entry.external_attr >> 16):
                dest = posixpath.normpath(posixpath.join(posixpath.dirname(name), z.read(entry).decode()))
                visited = set()
                while True:
                    if dest in visited or not dest.startswith(BUNDLE) or len(visited) > 32:
                        raise ValueError(f"Bad symlink: {name}")
                    visited.add(dest)
                    link = next((p for p in PurePosixPath(dest).parents if str(p) in names and
                                 stat.S_ISLNK(z.getinfo(str(p)).external_attr >> 16)), None)
                    if not link:
                        break
                    dest = posixpath.normpath(posixpath.join(str(link.parent), z.read(str(link)).decode(),
                                                             posixpath.relpath(dest, str(link))))
                if dest not in names and dest + "/" not in names:
                    raise ValueError(f"Broken symlink: {name} -> {dest}")
            if name.endswith(".app/Contents/Info.plist"):
                info = plistlib.loads(z.read(entry))
                if info["CFBundleShortVersionString"] != VERSION:
                    raise ValueError(f"Stale version: {name}")
                if signed:
                    z.getinfo(posixpath.dirname(name) + "/_CodeSignature/CodeResources")
                executables.append(posixpath.dirname(name) + "/MacOS/" + info["CFBundleExecutable"])
        for name in executables:
            with z.open(name) as binary:
                if (not (z.getinfo(name).external_attr >> 16) & 0o111
                        or struct.unpack("<II", binary.read(8)) != (0xFEEDFACF, cpu)):
                    raise ValueError(f"Invalid Mach-O or permissions: {name}")
        for name in ("app/main.cjs", "app/preload.cjs", "app/ui/index.html", "certifi/cacert.pem",
                     "python/lib/python3.12/encodings/__init__.py", "python/lib/python3.12/ssl.py"):
            z.getinfo(RES + name)
        for module in SOURCES:
            data = z.read(RES + "venue-engine/" + module + ".py")
            compile(data, module, "exec")
            if data != (HERE.parent / (module + ".py")).read_bytes():
                raise ValueError(f"Stale engine module: {module}")


def sign_native(archive, output):
    """No app is run. Sign inside-out, then check a clean extraction."""
    def run(*args):
        subprocess.run(args, check=True)

    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        app = root / (NAME + ".app")
        run("/usr/bin/ditto", "-x", "-k", archive, root)
        items = [p for p in app.rglob("*") if not p.is_symlink()]
        # Sign all standalone interpreters, native extensions and framework tools
        # before sealing the framework, helper apps and finally the outer bundle.
        bundles = [p for p in items if p.is_dir() and p.suffix in (".framework", ".app")]
        for p in items:
            # Bundle executables acquire their Info.plist and CodeResources slots
            # when signing the enclosing bundle, not as standalone binaries.
            if not p.is_file() or p.parent.name == "MacOS" or p.parent.parent.name == "Versions":
                continue
            with p.open("rb") as stream:
                native = stream.read(4) == b"\xcf\xfa\xed\xfe"
            if native:
                run("/usr/bin/codesign", "-f", "-s", "-", "--timestamp=none", p)
        for p in sorted(bundles, key=lambda path: -len(path.parts)) + [app]:
            run("/usr/bin/codesign", "-f", "-s", "-", "--timestamp=none", p)
        run("/usr/bin/codesign", "--verify", "--deep", "--strict", "--verbose=2", app)
        # Some ditto ZIPs omit the UTF-8 flag for non-ASCII filenames. Write
        # explicit Unix entry types and UTF-8 names for third-party readers.
        with ZipFile(output, "w") as archive:
            for path in [app, *sorted(app.rglob("*"))]:
                mode = path.lstat().st_mode
                name = path.relative_to(root).as_posix()
                if stat.S_ISLNK(mode):
                    put(archive, name, os.readlink(path).encode("utf-8"), mode)
                elif stat.S_ISDIR(mode):
                    put(archive, name + "/", b"", mode)
                elif stat.S_ISREG(mode):
                    put(archive, name, path.read_bytes(), mode)
                else:
                    raise ValueError(f"Unsupported bundle member: {name}")
        extracted = root / "unpacked"
        run("/usr/bin/ditto", "-x", "-k", output, extracted)
        run("/usr/bin/codesign", "--verify", "--deep", "--strict", "--verbose=2", extracted / app.name)


def build(arch):
    pyarch, cpu, esum, psum = ARCHES[arch]
    version = PACKAGE["devDependencies"]["electron"]
    base = "https://github.com/"
    el = checked(CACHE / f"electron-{arch}.zip", esum,
                 base + f"electron/electron/releases/download/v{version}/electron-v{version}-darwin-{arch}.zip")
    py = checked(CACHE / f"python-{pyarch}.tar.gz", psum,
                 base + "astral-sh/python-build-standalone/releases/download/20261021/"
                 + f"cpython-3.12.15%2B20261021-{pyarch}-apple-darwin-install_only_stripped.tar.gz")
    path = OUT / f"HDU-Badminton-{VERSION}-macOS-{arch}.zip"
    unsigned = CACHE / (path.stem + "-unsigned.zip")
    with ZipFile(unsigned, "w") as z:
        electron(z, el)
        runtime(z, py)
        application(z)
    verify(unsigned, cpu)
    temporary = path.with_suffix(".tmp")
    if sys.platform != "darwin":
        print("Assembly only, not for distribution:", unsigned)
        return
    sign_native(unsigned, temporary)
    verify(temporary, cpu, signed=True)
    temporary.replace(path)
    print(digest(path), path, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--arch", choices=ARCHES)
    args = parser.parse_args()
    CACHE.mkdir(exist_ok=True, parents=True)
    OUT.mkdir(exist_ok=True, parents=True)
    subprocess.run([sys.executable, str(HERE / "build_icon.py"), str(CACHE / "app.icns")], check=True)
    for target in ([args.arch] if args.arch else ARCHES):
        build(target)
