"""Package the Windows installer and its WSL application source."""
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(__file__).resolve().parent.parent
archive = root / "dist" / "windows" / "NightShift-Windows-WSL.zip"
archive.parent.mkdir(parents=True, exist_ok=True)

with ZipFile(archive, "w", ZIP_DEFLATED) as package:
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        package.write(root / name, name)
    for name in ("Install-NightShift.ps1", "install-wsl.sh"):
        package.write(root / "packaging" / name, name)
    for source in sorted((root / "src" / "nightshift").rglob("*")):
        if source.is_file() and "__pycache__" not in source.parts:
            package.write(source, source.relative_to(root))
print(archive)
