import hashlib
import os
import platform
import shutil
import tarfile
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .errors import NightShiftError

# GitHub-published digests: https://github.com/cli/cli/releases/expanded_assets/v2.106.0
GH_VERSION = "2.106.0"
GH_ASSETS = {
    ("Linux", "x86_64"): ("linux_amd64.tar.gz", "a476449fa9625413c54a3734eded62e9e480e49f421ff08e7f3b3879c059a033"),
    ("Linux", "aarch64"): ("linux_arm64.tar.gz", "5e8a0c51e1a8345f36bd0b8bb88604b6a5388df16f3ab3e3b9b6d794fa223a67"),
    ("Darwin", "x86_64"): ("macOS_amd64.zip", "f43a04a5ffe0717e2e39d7591cbc50db24c6c38d09d0ea4998be27cd197758e3"),
    ("Darwin", "arm64"): ("macOS_arm64.zip", "22b2b723dfbc69b6022b1b08604ff51c0db5aa8b6774b4ced1a47b8413a995d6"),
}
MAX_DOWNLOAD = 32 * 1024 * 1024
MAX_BINARY = 64 * 1024 * 1024


class ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.hostname not in {
            "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com",
        }:
            raise NightShiftError("GitHub's download redirected to an unexpected host.", "dependency")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def managed_github_cli(home: Path) -> Path:
    return home / "tools" / f"github-cli-{GH_VERSION}" / "bin" / "gh"


def find_github_cli(home: Path | None = None) -> str | None:
    if home is not None:
        binary = managed_github_cli(home)
        if binary.resolve() == binary and binary.is_file() and os.access(binary, os.X_OK):
            return str(binary)
    return shutil.which("gh")


def github_asset() -> tuple[str, str]:
    asset = GH_ASSETS.get((platform.system(), platform.machine()))
    if asset is None:
        raise NightShiftError("A managed GitHub CLI download isn't available for this OS and architecture.", "dependency")
    name, checksum = asset
    return f"https://github.com/cli/cli/releases/download/v{GH_VERSION}/gh_{GH_VERSION}_{name}", checksum


def download_release(url: str, archive: Path, expected: str) -> None:
    request = Request(url, headers={"User-Agent": "NightShift AI"})
    deadline = monotonic() + 150
    digest = hashlib.sha256()
    size = 0
    with build_opener(ReleaseRedirect()).open(request, timeout=15) as response, archive.open("wb") as output:
        while True:
            if monotonic() > deadline:
                raise NightShiftError("GitHub CLI download timed out.", "timeout")
            data = response.read1(128 * 1024)
            if not data:
                break
            size += len(data)
            if size > MAX_DOWNLOAD:
                raise NightShiftError("GitHub CLI download exceeded the expected size limit.", "dependency")
            digest.update(data)
            output.write(data)
    if digest.hexdigest() != expected:
        raise NightShiftError("GitHub CLI download failed its SHA-256 check.", "dependency")


def install_binary(archive: Path, target: Path, zipped: bool) -> None:
    def binary_name(name: str) -> bool:
        return PurePosixPath(name).parts[-2:] == ("bin", "gh")

    if zipped:
        with zipfile.ZipFile(archive) as source:
            files = [entry for entry in source.infolist()
                     if binary_name(entry.filename) and not entry.is_dir()
                     and ((entry.external_attr >> 16) & 0o170000) in {0, 0o100000}
                     and 0 < entry.file_size <= MAX_BINARY]
            if len(files) != 1:
                raise NightShiftError("The GitHub CLI archive did not contain one expected executable.", "dependency")
            with source.open(files[0]) as binary, target.open("wb") as output:
                shutil.copyfileobj(binary, output)
    else:
        with tarfile.open(archive, "r:gz") as source:
            files = [entry for entry in source if binary_name(entry.name) and entry.isfile()
                     and 0 < entry.size <= MAX_BINARY]
            if len(files) != 1:
                raise NightShiftError("The GitHub CLI archive did not contain one expected executable.", "dependency")
            with source.extractfile(files[0]) as binary, target.open("wb") as output:
                shutil.copyfileobj(binary, output)


def install_github_cli(home: Path) -> str:
    if executable := find_github_cli(home):
        return executable
    url, checksum = github_asset()
    target = managed_github_cli(home)
    if target.resolve() != target:
        raise NightShiftError("Choose a NightShift data directory without symlinked tool paths.", "permission")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with tempfile.TemporaryDirectory(prefix="nightshift-gh-", dir=target.parent) as directory:
            archive = Path(directory) / "release"
            binary = Path(directory) / "gh"
            download_release(url, archive, checksum)
            install_binary(archive, binary, url.endswith(".zip"))
            binary.chmod(0o700)
            binary.replace(target)
    except (OSError, tarfile.TarError, zipfile.BadZipFile) as exc:
        raise NightShiftError(f"Unable to install GitHub CLI: {exc}", "dependency") from exc
    return str(target)
