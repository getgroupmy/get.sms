"""Changelog → Gateway app: is the APK built from the latest app code, and building a new one.

Against a throwaway git remote (as test_system) and a fake GitHub API."""
import io
import json
import subprocess
import zipfile

import httpx
import pytest

from app import apk, apkbuild, system
from tests.conftest import ADMIN
from tests.test_apk import fake_apk


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    remote, work, dev = tmp_path / "remote.git", tmp_path / "work", tmp_path / "dev"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(dev)], check=True, capture_output=True)
    git(dev, "config", "user.email", "t@example.com")
    git(dev, "config", "user.name", "t")
    (dev / "app").mkdir()
    (dev / "app" / "main.py").write_text("OK = 1\n")
    (dev / "gateway" / "lib").mkdir(parents=True)
    (dev / "gateway" / "lib" / "engine.dart").write_text("// v1\n")
    (dev / "gateway" / "README.md").write_text("docs\n")
    git(dev, "add", ".")
    git(dev, "commit", "-qm", "first")
    git(dev, "push", "-q", "-u", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True)
    monkeypatch.setattr(system, "ROOT", work)
    monkeypatch.setattr(system, "_log_path", lambda: tmp_path / "changelog.jsonl")
    monkeypatch.setattr(apkbuild, "sleep", lambda s: None)
    apk.remove()
    apkbuild._state_path().unlink(missing_ok=True)

    def push(path, text, subject):
        (dev / path).write_text(text)
        git(dev, "commit", "-qam", subject)
        git(dev, "push", "-q")
        return git(dev, "rev-parse", "HEAD")
    return work, push, git(dev, "rev-parse", "HEAD")


def push_run(sha: str) -> dict:
    """A successful CI run from a push, as GitHub lists it."""
    return {"id": 1, "run_number": 5, "head_sha": sha, "status": "completed", "conclusion": "success",
            "html_url": "u", "event": "push", "created_at": "2026-01-01T00:00:00Z"}


def artifact_zip(signing: str | None = "release") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("getsms-gateway.apk", fake_apk())
        if signing:
            z.writestr("signing.txt", signing + "\n")
    return buf.getvalue()


class FakeGitHub:
    """Runs the test gives it; a dispatch adds a run that completes on the next look."""

    def __init__(self, runs=(), dispatch_sha=None, conclusion="success", signing=None):
        self.runs = list(runs)
        self.signing = signing or {}  # run id -> what signing.txt says (default release)
        self.calls = []
        self.dispatch_sha = dispatch_sha
        self.conclusion = conclusion

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.calls.append((req.method, req.url.path))
        p = req.url.path
        if req.method == "POST" and p.endswith("/dispatches"):
            assert json.loads(req.content) == {"ref": "main"}
            self.runs.insert(0, {"id": 99, "run_number": 12, "head_sha": self.dispatch_sha, "status": "in_progress",
                                 "conclusion": None, "html_url": "https://github.test/run/99",
                                 "created_at": "2099-01-01T00:00:00Z", "event": "workflow_dispatch", "_new": True})
            return httpx.Response(204)
        if p.endswith("/runs"):
            event, status = req.url.params.get("event"), req.url.params.get("status")
            out = []
            for r in self.runs:
                if r.get("_new") and r["status"] != "completed" and status is None:
                    out.append(dict(r))
                    r["status"], r["conclusion"] = "completed", self.conclusion  # done on the next look
                    continue
                if event and r.get("event") != event:
                    continue
                if status == "success" and r.get("conclusion") != "success":
                    continue
                out.append(r)
            return httpx.Response(200, json={"workflow_runs": out})
        if p.endswith("/artifacts"):
            run_id = int(p.split("/runs/")[1].split("/")[0])
            return httpx.Response(200, json={"artifacts": [{"id": run_id, "name": "getsms-gateway-apk",
                                                            "expired": False}]})
        if p.endswith("/zip"):
            art_id = int(p.split("/artifacts/")[1].split("/")[0])
            return httpx.Response(200, content=artifact_zip(self.signing.get(art_id, "release")))
        return httpx.Response(404)

    def client(self):
        return httpx.Client(base_url="https://api.github.test", transport=httpx.MockTransport(self.handler))


def test_status_follows_the_app_code(repo):
    work, push, first = repo
    s = apkbuild.status()
    assert s["needs_build"] is True and s["reason"] == "no APK here yet"
    gh = FakeGitHub(runs=[push_run(first)])
    apkbuild.run_build("owner", client=gh.client())
    assert apkbuild.status()["needs_build"] is False
    push("app/main.py", "OK = 2\n", "Server only change")
    assert apkbuild.status()["needs_build"] is False, "a server change needs no new APK"
    push("gateway/README.md", "more docs\n", "App docs only")
    assert apkbuild.status()["needs_build"] is False, "the app's README is not in the APK"
    push("gateway/lib/engine.dart", "// v2\n", "Faster polling in the app")
    s = apkbuild.status()
    assert s["needs_build"] is True and [c["subject"] for c in s["changes"]] == ["Faster polling in the app"]


def test_reuses_a_build_of_the_same_code(repo):
    work, push, first = repo
    gh = FakeGitHub(runs=[push_run(first)])
    a = apkbuild.run_build("owner", client=gh.client())
    assert ("POST", "/repos/getgroupmy/get.sms/actions/workflows/gateway.yml/dispatches") not in gh.calls
    assert a["commit"] == first[:7] and a["run_number"] == 5 and a["source"] == "GitHub Actions run #5"
    assert apk.path().read_bytes() == fake_apk()


def test_builds_when_the_code_changed(repo):
    work, push, first = repo
    new = push("gateway/lib/engine.dart", "// v2\n", "New app feature")
    gh = FakeGitHub(runs=[push_run(first)],
                    dispatch_sha=new)
    a = apkbuild.run_build("owner", client=gh.client())
    assert ("POST", "/repos/getgroupmy/get.sms/actions/workflows/gateway.yml/dispatches") in gh.calls
    assert a["commit"] == new[:7] and a["run_number"] == 12
    e = system.changelog()[0]
    assert e["kind"] == "apk" and e["to"] == new[:7] and e["changes"][0]["subject"] == "New app feature"
    assert apkbuild.status()["needs_build"] is False
    assert system.note_startup()["how"] == "first recorded version", "an APK entry is not a server version"


def test_failed_build_keeps_the_old_apk(repo):
    work, push, first = repo
    apk._install(_tmp_apk(), "upload", "owner")
    before = apk.path().read_bytes()
    new = push("gateway/lib/engine.dart", "// broken\n", "Broken app")
    gh = FakeGitHub(dispatch_sha=new, conclusion="failure")
    with pytest.raises(apkbuild.BuildError, match="failed on GitHub"):
        apkbuild.run_build("owner", client=gh.client())
    assert apk.path().read_bytes() == before


def test_hand_upload_is_unknown(repo):
    apk._install(_tmp_apk(), "upload", "owner")
    s = apkbuild.status()
    assert s["needs_build"] is None and "by hand" in s["reason"]


def test_build_needs_a_token_and_an_owner(repo, client):
    r = client.post("/admin/api/apk/build", headers=ADMIN)
    assert r.status_code == 409 and "SMS_GITHUB_TOKEN" in r.json()["detail"]
    s = client.get("/admin/api/apk/build", headers=ADMIN).json()
    assert s["github"]["configured"] is False and s["needs_build"] is True


def _tmp_apk():
    import tempfile
    from pathlib import Path
    fd, name = tempfile.mkstemp(dir=apk._dir(), suffix=".part")
    with open(fd, "wb") as fh:
        fh.write(fake_apk())
    return Path(name)


def test_a_debug_signed_build_is_built_again(repo):
    """CI builds from before the release key: not reused, a new (signed) build is made."""
    work, push, first = repo
    gh = FakeGitHub(runs=[push_run(first)], dispatch_sha=first, signing={1: "debug"})
    a = apkbuild.run_build("owner", client=gh.client())
    assert ("POST", "/repos/getgroupmy/get.sms/actions/workflows/gateway.yml/dispatches") in gh.calls
    assert a["run_number"] == 12 and a["signing"] == "release"
    assert apkbuild.status()["needs_build"] is False


def test_temporary_key_asks_for_a_signed_build(repo):
    work, push, first = repo
    gh = FakeGitHub(runs=[push_run(first)], dispatch_sha=first, signing={1: "debug", 99: "debug"})
    a = apkbuild.run_build("owner", client=gh.client())
    assert a["signing"] == "debug", "with no release key the new build is debug too, and it is used"
    s = apkbuild.status()
    assert s["needs_build"] is True and "temporary key" in s["reason"]


def test_older_runs_without_signing_txt_count_as_unknown(repo):
    work, push, first = repo
    gh = FakeGitHub(runs=[push_run(first)], dispatch_sha=first, signing={1: None})
    a = apkbuild.run_build("owner", client=gh.client())
    assert a["run_number"] == 12, "not known to be release-signed: built again"
