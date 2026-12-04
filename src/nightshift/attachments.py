"""Files attached to one task: pictures, videos and text the architect sees with that task's prompts.

Each task keeps its own copies under <home>/attachments/<task id>/, so the originals can move or
change without affecting the night. Videos are sampled into a few still frames when attached,
because no supported architect takes video, and zips are unpacked: their text and code is read,
their pictures are shown, and anything else is listed by name.
"""
import json
import shutil
import subprocess
import zipfile
from pathlib import Path, PurePosixPath

from .errors import NightShiftError

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}
VIDEO_TYPES = {".mp4", ".mov", ".m4v", ".webm"}
TEXT_TYPES = {".md", ".markdown", ".txt", ".log", ".json", ".csv", ".yaml", ".yml"}
ARCHIVE_TYPES = {".zip"}
# Inside a zip, source code counts as text too.
CODE_TYPES = {".py", ".js", ".jsx", ".ts", ".tsx", ".gd", ".cs", ".java", ".kt", ".c", ".cc", ".cpp", ".h", ".hpp",
              ".rs", ".go", ".rb", ".php", ".swift", ".lua", ".sh", ".html", ".css", ".scss", ".xml", ".toml",
              ".ini", ".cfg", ".sql", ".tscn", ".tres", ".gdshader", ".shader", ".glsl", ".vue", ".svelte"}
MAX_FILES = 10
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # The largest image the Claude API accepts.
MAX_VIDEO_BYTES = 500 * 1024 * 1024
MAX_TEXT_BYTES = 64 * 1024
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_TEXT = 256 * 1024  # Text and code read from one zip, all files together.
MAX_ARCHIVE_IMAGES = 12
MAX_ARCHIVE_MEMBERS = 2000
FRAMES = 6
ACCEPTED = sorted({*IMAGE_TYPES, *VIDEO_TYPES, *TEXT_TYPES, *ARCHIVE_TYPES})


def kind_of(name: str) -> str:
    suffix = Path(name).suffix.lower()
    if suffix in IMAGE_TYPES:
        return "image"
    if suffix in VIDEO_TYPES:
        return "video"
    if suffix in TEXT_TYPES:
        return "text"
    if suffix in ARCHIVE_TYPES:
        return "archive"
    raise NightShiftError(f"{Path(name).name}: attach pictures (PNG, JPEG, GIF, WebP), videos (MP4, MOV, WebM), "
                          "text files (.md, .txt, .log, .json, .csv, .yaml) or a .zip.", "configuration")


def folder(home: Path, task_id: str) -> Path:
    return home / "attachments" / task_id


def attach(home: Path, task_id: str, existing: list[dict], source: Path) -> dict:
    """Copy one file in and describe it. Videos become frames now, so a missing ffmpeg shows up
    while you're attaching, not at 3am."""
    source = Path(source).expanduser()
    if not source.is_file():
        raise NightShiftError(f"{source.name}: file not found.", "configuration")
    if len(existing) >= MAX_FILES:
        raise NightShiftError(f"A task can have up to {MAX_FILES} attachments.", "configuration")
    kind = kind_of(source.name)
    size = source.stat().st_size
    limit = {"image": MAX_IMAGE_BYTES, "video": MAX_VIDEO_BYTES, "text": MAX_TEXT_BYTES,
             "archive": MAX_ARCHIVE_BYTES}[kind]
    if size > limit:
        human = f"{limit // (1024 * 1024)} MB" if limit >= 1024 * 1024 else f"{limit // 1024} KB"
        raise NightShiftError(f"{source.name} is too large: {kind} files can be up to {human}.", "configuration")
    if kind == "text":
        try:
            source.read_text(encoding="utf-8")
        except UnicodeError as exc:
            raise NightShiftError(f"{source.name} isn't UTF-8 text.", "configuration") from exc
    target_dir = folder(home, task_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    name = unique_name(source.name, {entry["name"] for entry in existing})
    target = target_dir / name
    shutil.copyfile(source, target)
    entry = {"name": name, "kind": kind, "bytes": size}
    try:
        if kind == "video":
            entry["frames"] = sample_frames(target, target_dir / f"{name}.frames")
        if kind == "archive":
            entry["members"] = unpack(target, target_dir / f"{name}.contents")
    except NightShiftError:
        target.unlink(missing_ok=True)
        shutil.rmtree(target_dir / f"{name}.frames", ignore_errors=True)
        shutil.rmtree(target_dir / f"{name}.contents", ignore_errors=True)
        raise
    return entry


def unique_name(name: str, taken: set[str]) -> str:
    path, number = Path(name), 2
    candidate = path.name
    while candidate in taken:
        candidate = f"{path.stem}-{number}{path.suffix}"
        number += 1
    return candidate


def sample_frames(video: Path, out: Path) -> list[str]:
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise NightShiftError("Videos need ffmpeg to turn them into still frames: brew install ffmpeg", "dependency")
    probe = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(video)],
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    try:
        duration = float(json.loads(probe.stdout)["format"]["duration"])
    except (ValueError, KeyError, TypeError) as exc:
        raise NightShiftError(f"{video.name}: couldn't read the video.", "configuration") from exc
    out.mkdir(exist_ok=True)
    frames = []
    for index in range(FRAMES):
        at = duration * (index + 0.5) / FRAMES
        frame = out / f"frame-{index + 1}.jpg"
        subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", f"{at:.2f}", "-i", str(video), "-frames:v", "1",
                        "-vf", "scale='min(1280,iw)':-2", "-q:v", "4", str(frame)],
                       capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
        if frame.is_file() and 0 < frame.stat().st_size <= MAX_IMAGE_BYTES:
            frames.append({"file": frame.name, "seconds": round(at, 1)})
    if not frames:
        raise NightShiftError(f"{video.name}: couldn't take any frames from the video.", "configuration")
    return frames


def unpack(archive: Path, out: Path) -> list[dict]:
    """Read what an architect can use from a zip without trusting its paths or sizes: members are
    saved under numbered names, never their own, and sizes are checked before anything is read."""
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = [info for info in bundle.infolist() if not info.is_dir()]
            if len(members) > MAX_ARCHIVE_MEMBERS:
                raise NightShiftError(f"{archive.name} has more than {MAX_ARCHIVE_MEMBERS} files.", "configuration")
            out.mkdir(exist_ok=True)
            listed, text_budget, images = [], MAX_ARCHIVE_TEXT, 0
            for number, info in enumerate(members, 1):
                path = PurePosixPath(info.filename)
                if path.is_absolute() or ".." in path.parts or path.parts[0] == "__MACOSX" or path.name.startswith("."):
                    continue
                suffix = path.suffix.lower()
                item = {"path": str(path), "kind": "other", "bytes": info.file_size}
                if suffix in IMAGE_TYPES and info.file_size <= MAX_IMAGE_BYTES and images < MAX_ARCHIVE_IMAGES:
                    item.update(kind="image", file=f"{number:04d}{suffix}")
                    (out / item["file"]).write_bytes(bundle.read(info))
                    images += 1
                elif (suffix in TEXT_TYPES or suffix in CODE_TYPES) and info.file_size <= min(MAX_TEXT_BYTES, text_budget):
                    data = bundle.read(info)
                    try:
                        data.decode("utf-8")
                    except UnicodeError:
                        listed.append(item)
                        continue
                    item.update(kind="text", file=f"{number:04d}.txt")
                    (out / item["file"]).write_bytes(data)
                    text_budget -= info.file_size
                listed.append(item)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, NotImplementedError) as exc:
        # RuntimeError: encrypted members; NotImplementedError: unsupported compression.
        raise NightShiftError(f"{archive.name}: couldn't open the zip ({exc}).", "configuration") from exc
    if not listed:
        raise NightShiftError(f"{archive.name} has no files in it.", "configuration")
    return listed


def detach(home: Path, task_id: str, existing: list[dict], name: str) -> list[dict]:
    remaining = [entry for entry in existing if entry["name"] != name]
    if len(remaining) == len(existing):
        raise NightShiftError(f"No attachment called {name}.", "configuration")
    target_dir = folder(home, task_id)
    (target_dir / name).unlink(missing_ok=True)
    shutil.rmtree(target_dir / f"{name}.frames", ignore_errors=True)
    shutil.rmtree(target_dir / f"{name}.contents", ignore_errors=True)
    return remaining


def remove_all(home: Path, task_id: str) -> None:
    shutil.rmtree(folder(home, task_id), ignore_errors=True)


def for_prompt(home: Path, task_id: str, entries: list[dict]) -> tuple[str, list[tuple[str, Path]]]:
    """The text attachments as brief text, and every picture (video frames included) as
    (label, path) pairs in a stable order."""
    base = folder(home, task_id)
    text, images = [], []
    for entry in entries:
        path = base / entry["name"]
        if entry["kind"] == "text" and path.is_file():
            text.append(f"Attached file {entry['name']}:\n{path.read_text(encoding='utf-8', errors='replace')}")
        elif entry["kind"] == "image" and path.is_file():
            images.append((entry["name"], path))
        elif entry["kind"] == "archive":
            contents, members = base / f"{entry['name']}.contents", entry.get("members", [])
            text.append(f"Attached zip {entry['name']} contains:\n" + "\n".join(
                f"- {member['path']}" + ("" if member["kind"] != "other" else " (not shown)") for member in members))
            for member in members:
                file = contents / member.get("file", "")
                if member["kind"] == "text" and file.is_file():
                    text.append(f"From {entry['name']}, {member['path']}:\n"
                                + file.read_text(encoding="utf-8", errors="replace"))
                elif member["kind"] == "image" and file.is_file():
                    images.append((f"{entry['name']}: {member['path']}", file))
        elif entry["kind"] == "video":
            frames = entry.get("frames", [])
            for number, frame in enumerate(frames, 1):
                image = base / f"{entry['name']}.frames" / frame["file"]
                if image.is_file():
                    images.append((f"{entry['name']}, frame {number} of {len(frames)} at {frame['seconds']}s", image))
    return "\n\n".join(text), images
