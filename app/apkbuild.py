"""Changelog → Gateway app: does the hosted APK match the app code, and build a new one if not.

"Matches" is exact: the git trees of what goes into the APK (gateway/lib,
gateway/android, pubspec.yaml and pubspec.lock; not its README or tests) it was
built from, against the same in the latest code (the branch's upstream, as
one-tap updates use). The APK is built by the repository's "Gateway app" GitHub workflow, not on
this machine (no Flutter or Android SDK needed here):

1. a successful run whose `gateway/` tree is the latest one already exists (CI
   builds on every push that changes the app): its APK is used;
2. otherwise the workflow is started (workflow_dispatch) and waited for;
3. the run's `getsms-gateway-apk` artifact is downloaded and becomes the APK
   served at /app, with what it was built from, and the changelog records it.

Needs SMS_GITHUB_TOKEN: a fine-grained token for the repository with Actions read
and write (artifact downloads need a token even on a public repository).
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import tempfile
import threading
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import httpx

from . import apk, system
from .config import get_settings

log = logging.getLogger("getsms.apkbuild")
APP_DIR = "gateway"
# What goes into the APK: a change elsewhere (README, tests) needs no new build.
APP_PATHS = ("gateway/lib", "gateway/android", "gateway/pubspec.yaml", "gateway/pubspec.lock")
ARTIFACT = "getsms-gateway-apk"
POLL_SECONDS = 15
TIMEOUT_SECONDS = 45 * 60
_lock = threading.Lock()
sleep = time.sleep  # tests replace it


class BuildError(RuntimeError):
    pass


# --- what the latest code is ----------------------------------------------------------------------
def _code_ref(fetch: bool) -> str:
    try:
        ref = system._git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    except system.UpdateError:
        return "HEAD"
    if fetch:
        try:
            system._git("fetch", "--quiet", timeout=180)
        except system.UpdateError as exc:
            log.warning("fetch failed: %s", exc)
    return ref


def _tree(rev: str) -> str | None:
    """A fingerprint of the app's code at rev: the git object ids of APP_PATHS (None: no app there)."""
    ids = []
    for p in APP_PATHS:
        try:
            ids.append(f"{p}:{system._git('rev-parse', f'{rev}:{p}')}")
        except system.UpdateError:
            ids.append(f"{p}:-")
    if all(i.endswith(":-") for i in ids):
        return None
    return hashlib.sha256("\n".join(ids).encode()).hexdigest()[:40]


def _app_commits(old: str | None, new: str) -> list[dict]:
    """Commits that changed the app since `old` (the last one when old is unknown)."""
    span = [f"{old}..{new}"] if old else ["-1", new]
    try:
        out = system._git("log", "--max-count=50", "--format=%h%x02%s%x02%cI", *span, "--", *APP_PATHS)
    except system.UpdateError:
        return []
    return [dict(zip(("commit", "subject", "date"), line.split("\x02"), strict=False))
            for line in out.splitlines() if line.count("\x02") == 2]


def status(fetch: bool = True) -> dict:
    s = get_settings()
    a = apk.info()
    out: dict = {"apk": a, "github": {"configured": bool(s.github_token), "repo": s.github_repo},
                 "build": _read_state()}
    if not system.version().get("commit"):
        return out | {"needs_build": None, "reason": "not running from a git checkout", "changes": []}
    ref = _code_ref(fetch)
    latest_tree, latest_commit = _tree(ref), system._git("rev-parse", "--short", ref)
    out["code"] = {"ref": ref, "commit": latest_commit, "tree": latest_tree}
    if latest_tree is None:
        return out | {"needs_build": None, "reason": f"no {APP_DIR}/ folder in {ref}", "changes": []}
    built = (a or {}).get("gateway_tree")
    if a is None:
        return out | {"needs_build": True, "reason": "no APK here yet", "changes": _app_commits(None, ref)}
    if not built:
        return out | {"needs_build": None, "reason": "uploaded by hand: which code it was built from is unknown",
                      "changes": _app_commits(None, ref)}
    if built == latest_tree and a.get("signing") != "release":
        return out | {"needs_build": True, "changes": [],
                      "reason": "built from the latest code, but signed with a temporary key: phones cannot "
                                "update it in place. Set the release key (scripts/setup_signing_key.sh) "
                                "and build again"}
    if built == latest_tree:
        return out | {"needs_build": False, "reason": "built from the latest app code", "changes": []}
    return out | {"needs_build": True, "reason": "the app code changed since this APK was built",
                  "changes": _app_commits(a.get("commit"), ref)}


# --- build state (one build at a time, kept on disk so a restart shows the last one) -----------------
def _state_path() -> Path:
    return apk._dir() / "build.json"


def _read_state() -> dict | None:
    try:
        return json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return None


def _set_state(**kw) -> None:  # noqa: ANN003
    st = (_read_state() or {}) | kw | {"updated_at": datetime.now(UTC).isoformat(timespec="seconds")}
    _state_path().write_text(json.dumps(st))


# --- GitHub ----------------------------------------------------------------------------------------------
def _client() -> httpx.Client:
    s = get_settings()
    return httpx.Client(base_url="https://api.github.com", timeout=60, follow_redirects=True,
                        headers={"Authorization": f"Bearer {s.github_token}", "Accept": "application/vnd.github+json",
                                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "get.sms"})


def _gh(c: httpx.Client, method: str, path: str, **kw) -> httpx.Response:  # noqa: ANN003
    r = c.request(method, path, **kw)
    if r.status_code in (401, 403):
        raise BuildError(f"GitHub refused ({r.status_code}): check SMS_GITHUB_TOKEN has Actions read and write "
                         f"on {get_settings().github_repo}")
    if r.status_code >= 400:
        raise BuildError(f"GitHub {method} {path.split('?')[0]}: HTTP {r.status_code}")
    return r


def _runs(c: httpx.Client, **params) -> list[dict]:  # noqa: ANN003
    s = get_settings()
    r = _gh(c, "GET", f"/repos/{s.github_repo}/actions/workflows/{s.apk_workflow}/runs",
            params={"per_page": 20, **params})
    return r.json().get("workflow_runs", [])


def _matching_run(c: httpx.Client, branch: str, tree: str) -> dict | None:
    """A successful run that built exactly this app code."""
    for run in _runs(c, branch=branch, status="success"):
        if _tree(run["head_sha"]) == tree:
            return run
    return None


def _download_apk(c: httpx.Client, run: dict) -> tuple[Path, str]:
    """The run's APK in a temp file, and how CI signed it: release, debug or unknown (older runs)."""
    s = get_settings()
    arts = _gh(c, "GET", f"/repos/{s.github_repo}/actions/runs/{run['id']}/artifacts").json().get("artifacts", [])
    art = next((a for a in arts if a.get("name") == ARTIFACT and not a.get("expired")), None)
    if art is None:
        raise BuildError(f"run #{run.get('run_number')} has no {ARTIFACT} (expired, or the build step failed)")
    data = _gh(c, "GET", f"/repos/{s.github_repo}/actions/artifacts/{art['id']}/zip").content
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            name = next((n for n in z.namelist() if n.endswith(".apk")), None)
            if name is None:
                raise BuildError("the artifact holds no .apk")
            sig = next((n for n in z.namelist() if n.endswith("signing.txt")), None)
            signing = z.read(sig).decode(errors="replace").strip() if sig else "unknown"
            fd, tmp = tempfile.mkstemp(dir=apk._dir(), suffix=".part")
            with open(fd, "wb") as fh:
                fh.write(z.read(name))
    except zipfile.BadZipFile as exc:
        raise BuildError("the artifact download is not a zip") from exc
    return Path(tmp), signing if signing in ("release", "debug") else "unknown"


# --- the build ----------------------------------------------------------------------------------------
def start(by: str | None) -> dict:
    """Start a build in the background; the console follows it with status()."""
    if not get_settings().github_token:
        raise BuildError("set SMS_GITHUB_TOKEN in .env (a GitHub token with Actions read and write), then restart")
    if not _lock.acquire(blocking=False):
        raise BuildError("a build is already running")
    _set_state(state="starting", message="Looking for a build of the latest app code…", run_url=None,
               started_at=datetime.now(UTC).isoformat(timespec="seconds"), by=by, error=None)
    threading.Thread(target=_run_build, args=(by,), daemon=True).start()
    return _read_state() or {}


def _run_build(by: str | None) -> None:
    try:
        run_build(by)
    except Exception as exc:  # noqa: BLE001 - shown in the console, kept in the changelog
        log.exception("APK build failed")
        _set_state(state="failed", message=str(exc)[:500], error=str(exc)[:500])
        system.record({"kind": "apk", "status": "failed", "how": "console", "by": by, "from": None, "to": None,
                       "error": f"Gateway app build: {str(exc)[:900]}", "changes": []})
    finally:
        _lock.release()


def run_build(by: str | None, client: httpx.Client | None = None) -> dict:
    before = apk.info() or {}
    ref = _code_ref(fetch=True)
    branch = ref.split("/", 1)[1] if "/" in ref else system._git("rev-parse", "--abbrev-ref", "HEAD")
    tree = _tree(ref)
    if tree is None:
        raise BuildError(f"no {APP_DIR}/ folder in {ref}")
    s = get_settings()
    c = client or _client()
    tmp: Path | None = None
    signing = "unknown"
    run = _matching_run(c, branch, tree)
    if run is not None:
        _set_state(state="downloading", message=f"Using run #{run['run_number']}, which built this code already",
                   run_url=run.get("html_url"))
        tmp, signing = _download_apk(c, run)
        if signing != "release":  # built before the release key existed: build it again, signed if it can be
            tmp.unlink(missing_ok=True)
            tmp, run = None, None
    if run is None:
        started = time.time()
        _gh(c, "POST", f"/repos/{s.github_repo}/actions/workflows/{s.apk_workflow}/dispatches", json={"ref": branch})
        _set_state(state="queued", message="GitHub Actions is starting the build…")
        while True:
            if time.time() - started > TIMEOUT_SECONDS:
                raise BuildError("the build took over 45 minutes; check it on GitHub")
            sleep(POLL_SECONDS)
            runs = [r for r in _runs(c, branch=branch, event="workflow_dispatch")
                    if _created(r) >= started - 120]
            if not runs:
                continue
            run = runs[0]
            if run.get("status") != "completed":
                _set_state(state="building", run_url=run.get("html_url"),
                           message=f"Building on GitHub (run #{run['run_number']}, {run.get('status')})… "
                                   "usually 5–10 minutes")
                continue
            if run.get("conclusion") != "success":
                raise BuildError(f"the build failed on GitHub (run #{run['run_number']}: {run.get('conclusion')})")
            break
        _set_state(state="downloading", message=f"Downloading the APK from run #{run['run_number']}…",
                   run_url=run.get("html_url"))
        tmp, signing = _download_apk(c, run)
    assert tmp is not None
    try:
        new = apk._install(tmp, f"GitHub Actions run #{run['run_number']}", by,
                           {"commit": run["head_sha"][:7], "gateway_tree": _tree(run["head_sha"]) or tree,
                            "run_url": run.get("html_url"), "run_number": run.get("run_number"),
                            "signing": signing})
    finally:
        tmp.unlink(missing_ok=True)
    changes = _app_commits(before.get("commit"), run["head_sha"])
    system.record({"kind": "apk", "status": "updated", "how": "console", "by": by,
                   "from": before.get("commit"), "to": run["head_sha"][:7], "changes": changes,
                   "steps": [f"run #{run['run_number']}", f"{new.get('size', 0) // 1048576} MB"]})
    _set_state(state="done", message=f"New APK from run #{run['run_number']} is on the download page",
               run_url=run.get("html_url"), error=None)
    return new


def _created(run: dict) -> float:
    try:
        return datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return 0.0
