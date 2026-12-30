"""Finds repeated videos with the Video Duplicate Finder CLI (vdf-cli).

vdf-cli is a separate program (AGPL-3.0, https://github.com/0x90d/videoduplicatefinder)
that only reports what looks alike: nothing here deletes files. Its database
stays in the state folder, so a second scan only reads new or changed videos.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import files

VDF_BIN = os.environ.get("VDF_BIN", "vdf-cli")
STOP_TIMEOUT = 15
# What vdf-cli has no flags for. By default it looks at a single frame, which
# misses videos that are dark at that point, and compares lengths up to 20 %
# apart. The retry is for the file that was being read if it gets killed (the
# container restarting): otherwise it would be left out for good.
SETTINGS = {"ThumbnailCount": 3, "PercentDurationDifference": 5, "AlwaysRetryFailedSampling": True}
_PROGRESS_RE = re.compile(r"^\[\s*(\d+)%\] (\d+)/(\d+)")


class DuplicatesError(Exception):
    pass


def _seconds(span):
    """Seconds in a .NET TimeSpan: "[days.]hh:mm:ss[.fraction]"."""
    m = re.fullmatch(r"(?:(\d+)\.)?(\d+):(\d+):(\d+(?:\.\d+)?)", span or "")
    if not m:
        return 0
    days, hours, minutes, seconds = m.groups()
    return int(days or 0) * 86400 + int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _pixels(size):
    m = re.fullmatch(r"(\d+)x(\d+)", size or "")
    return int(m[1]) * int(m[2]) if m else 0


def _is_under(path, parents):
    return any(path == p or p in path.parents for p in parents)


def parse_groups(raw, root, unfinished=()):
    """vdf-cli's JSON as the web UI uses it: paths relative to `root` and the
    best copy of each group first."""
    groups = []
    for group in raw:
        items = []
        for it in group["Items"]:
            path = Path(it["Path"])
            if not path.is_relative_to(root) or _is_under(path, unfinished):
                continue
            items.append({
                "path": path.relative_to(root).as_posix(), "size": it["SizeLong"],
                "similarity": round(it["Similarity"], 1), "duration": _seconds(it["Duration"]),
                "resolution": it.get("FrameSize"), "codec": it.get("Format"),
                "bitrate": round(it.get("BitRateKbs") or 0), "kind": files.media_kind(path.name),
            })
        if len(items) > 1:
            items.sort(key=lambda i: (_pixels(i["resolution"]), i["bitrate"], i["size"]), reverse=True)
            # Something in it only the AI found alike, which is less certain.
            # vdf-cli doesn't flag every file of such a group.
            ai = any("AiMatched" in (it.get("Flags") or "") for it in group["Items"])
            groups.append({"id": group["GroupId"], "ai": ai, "items": items})
    groups.sort(key=lambda g: sum(i["size"] for i in g["items"][1:]), reverse=True)
    return groups


class DuplicateFinder:
    """One scan at a time, on its own thread."""

    def __init__(self, root, state_dir, unfinished=lambda: ()):
        self.root = Path(root)
        self.dir = Path(state_dir) / "duplicates"
        self.unfinished = unfinished  # -> paths still being downloaded under their final name
        self._lock = threading.Lock()
        self._proc = None
        self._cancel = False
        self.state = {"status": "idle", "error": None, "path": "", "percent": 0, "done": 0, "total": 0}

    @property
    def _results(self):
        return self.dir / "results.json"

    def status(self):
        with self._lock:
            return dict(self.state)

    def start(self, rel="", deep=False):
        """`deep` adds vdf-cli's AI pass, on the CPU, for mirrored, cropped or
        edited copies. It downloads about 35 MB the first time."""
        target = files.safe_path(self.root, rel)
        if not target.is_dir():
            raise FileNotFoundError(str(target))
        if not shutil.which(VDF_BIN):
            raise DuplicatesError("vdf-cli no está instalado en este contenedor")
        with self._lock:
            if self.state["status"] in ("running", "cancelling"):
                raise DuplicatesError("Ya hay una búsqueda en marcha")
            self._cancel = False
            root = self.root.resolve()
            self.state = {"status": "running", "error": None, "percent": 0, "done": 0, "total": 0,
                          "path": "" if target == root else target.relative_to(root).as_posix()}
            if deep:
                self.state["deep"] = True
        threading.Thread(target=self._run, args=(target, deep), daemon=True).start()

    def cancel(self):
        with self._lock:
            if self.state["status"] != "running":
                return False
            self.state["status"] = "cancelling"
            self._cancel = True
            proc = self._proc
        if proc:
            threading.Thread(target=self._stop, args=(proc,), daemon=True).start()
        return True

    @staticmethod
    def _stop(proc):
        proc.terminate()
        try:
            proc.wait(STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            if hasattr(os, "killpg"):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)  # with its ffmpeg
                except ProcessLookupError:
                    pass
            else:
                proc.kill()

    def _command(self, target, out, unfinished, deep=False):
        # A scan can take hours on a hard disk: one file at a time, and
        # everything else goes first.
        low = [*(["nice", "-n", "19"] if shutil.which("nice") else []),
               *(["ionice", "-c", "3"] if shutil.which("ionice") else [])]
        return [*low, VDF_BIN, "scan-and-compare", "--include", str(target), "--db", str(self.dir),
                "--settings", str(self.dir / "settings.json"), "--checkpoint-interval", "1",
                "--parallelism", "1", "--matching-parallelism", "1", "--format", "json", "--output", str(out),
                # The default is 94; a copy cropped to 80 % scored 92.8.
                *(["--ai-matching", "--ai-percent", "92"] if deep else []),
                *(a for p in unfinished for a in ("--exclude", str(p)))]

    def _run(self, target, deep):
        out = self.dir / "vdf.json"
        status, error = "done", None
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            out.unlink(missing_ok=True)
            (self.dir / "settings.json").write_text(json.dumps(SETTINGS))
            unfinished = [Path(p).resolve() for p in self.unfinished()]
            # .NET won't start without libicu unless told to do without it. The
            # other two make it keep its log and AI files in the state folder
            # instead of next to the program, where an update would lose them.
            env = {**os.environ, "DOTNET_SYSTEM_GLOBALIZATION_INVARIANT": "1",
                   "DOTNET_RUNNING_IN_CONTAINER": "true", "XDG_STATE_HOME": str(self.dir)}
            proc = subprocess.Popen(self._command(target, out, unfinished, deep), env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                    errors="replace", start_new_session=True)  # text mode also splits on its \r
            with self._lock:
                self._proc = proc
                cancelled = self._cancel
            if cancelled:
                self._stop(proc)
            last = ""
            for line in proc.stderr:
                m = _PROGRESS_RE.match(line)
                if m:
                    with self._lock:
                        self.state.update(percent=int(m[1]), done=int(m[2]), total=int(m[3]))
                    # Progress ends in spaces, not in a line break: an error
                    # may come right behind it.
                    last = line.rpartition("    ")[2].strip() or last
                elif line.strip() and not line.lstrip().startswith("at "):
                    last = line.strip()
                    if "AI components" in last:
                        with self._lock:
                            self.state["downloading"] = "Downloading" in last
            code = proc.wait()
            if self._cancel:
                status = "cancelled"
            elif code or not out.exists():
                raise DuplicatesError(last or f"vdf-cli terminó con código {code}")
            else:
                groups = parse_groups(json.loads(out.read_text(encoding="utf-8")), self.root.resolve(), unfinished)
                self._save({"finished_at": time.time(), "path": self.state["path"], "groups": groups})
        except Exception as e:  # whatever it was, the scan must not stay "running"
            status, error = "error", str(e) or type(e).__name__
        finally:
            with self._lock:
                self._proc = None
                self.state.update(status=status, error=error)
            try:
                out.unlink(missing_ok=True)
            except OSError:
                pass

    def _save(self, data):
        tmp = self._results.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self._results)

    def results(self):
        """The last finished scan, without files that are gone or changed since."""
        try:
            data = json.loads(self._results.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"finished_at": None, "path": "", "groups": []}

        def same(item):
            try:
                return files.safe_path(self.root, item["path"]).stat().st_size == item["size"]
            except (OSError, files.UnsafePath):
                return False

        groups = [{**g, "items": [i for i in g["items"] if same(i)]} for g in data["groups"]]
        return {**data, "groups": [g for g in groups if len(g["items"]) > 1]}
