"""MergeShield Runtime: compare anonymous responses on a base revision and the working tree."""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

DEFAULTS = {"app_dir": ".", "app": "app.main:app", "requirements": "requirements.txt",
            "env": {}, "exclude": [], "path_params": {}, "bodies": {}, "timeout": 60}
SETTINGS = "mergeshield/settings.json"
REJECTED = (401, 403)


class SetupError(Exception):
    pass


def git(*args, cwd="."):
    p = subprocess.run(["git", *args], check=False, cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    if p.returncode:
        raise SetupError(f"git {args[0]} failed: {p.stderr.strip()}")
    return p.stdout


def load_config(base):
    """Settings come only from the base revision. A missing file means defaults."""
    listed = git("ls-tree", "--name-only", base, "--", SETTINGS).strip()
    try:
        user = json.loads(git("show", f"{base}:{SETTINGS}")) if listed else {}
    except json.JSONDecodeError as e:
        raise SetupError(f"invalid settings JSON: {e}") from e
    if not isinstance(user, dict):
        raise SetupError("settings must be a JSON object")
    for key, value in user.items():
        if key not in DEFAULTS or not isinstance(value, type(DEFAULTS[key])):
            raise SetupError(f"invalid setting: {key}")
    cfg = {**DEFAULTS, **user}
    if ":" not in cfg["app"]:
        raise SetupError("'app' must look like package.module:variable")
    return cfg


def app_exists(root, cfg):
    path = Path(root, cfg["app_dir"], *cfg["app"].split(":")[0].split("."))
    return path.with_suffix(".py").exists() or (path / "__init__.py").exists()


def uses_fastapi(root):
    return any(re.search(r"^\s*(from|import) fastapi\b", f.read_text("utf-8", "ignore"), re.MULTILINE)
               for f in Path(root).rglob("*.py")
               if not {"mergeshield", "tests", ".venv", "venv"} & set(f.relative_to(root).parts))


def install(app_dir, cfg, tmp, label):
    env_dir = Path(tmp, f"venv-{label}")
    venv.create(env_dir, with_pip=True)
    python = env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    cmd = [str(python), "-m", "pip", "install", "-q", "httpx==0.28.1",
           "-r", str(Path(app_dir, cfg["requirements"]))]
    p = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=600)
    if p.returncode:
        raise SetupError(f"{label}: dependency install failed\n{p.stderr[-1500:]}")
    return str(python)


def run_worker(root, cfg, routes, tmp, label, do_install):
    app_dir = Path(root, cfg["app_dir"]).resolve()
    if not app_exists(root, cfg):
        raise SetupError(f"{label}: app module for '{cfg['app']}' not found in {cfg['app_dir']}")
    python = install(app_dir, cfg, tmp, label) if do_install else sys.executable
    job, out = Path(tmp, f"{label}.job.json"), Path(tmp, f"{label}.out.json")
    job.write_text(json.dumps({"config": cfg, "routes": routes}), "utf-8")
    keep = ("PATH", "SYSTEMROOT", "TEMP", "TMP")  # no inherited secrets
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update({"HOME": str(tmp), "PYTHONDONTWRITEBYTECODE": "1", **cfg["env"]})
    worker = str(Path(__file__).with_name("worker.py").resolve())
    try:
        p = subprocess.run([python, worker, str(job), str(out)], check=False, cwd=app_dir, env=env,
                           capture_output=True, text=True, errors="replace",
                           timeout=cfg["timeout"])
    except subprocess.TimeoutExpired as e:
        raise SetupError(f"{label}: timed out after {cfg['timeout']}s") from e
    if p.returncode:
        raise SetupError(f"{label}: app did not run\n{p.stderr[-1500:]}")
    try:
        data = json.loads(out.read_text("utf-8"))
        assert all(isinstance(s, int) for s in data["results"].values())
        assert isinstance(data["routes"], dict) and isinstance(data["unsupported"], list)
    except Exception as e:
        raise SetupError(f"{label}: malformed worker output") from e
    return data


def compare(cfg, base, head):
    findings, not_tested = [], [f"{p} (unsupported route)" for p in
                                sorted(set(base["unsupported"] + head["unsupported"]))]
    checked = 0
    for key, info in base["routes"].items():
        method, path = key.split()[0], info["path"]
        old, new = base["results"].get(key), head["results"].get(key)
        if old is None:
            not_tested.append(f"{method} {path} (excluded)")
            continue
        if old not in REJECTED:
            if old == 422 or old >= 500:
                not_tested.append(f"{method} {path} (base returned {old}; add a body or fixture)")
            continue
        if new is None:
            raise SetupError(f"no PR result for {key}")
        checked += 1
        exists = key in head["routes"]
        if new in REJECTED:
            continue
        if not exists and not 200 <= new < 400:
            status = "ROUTE REMOVED"
        else:
            status = "AUTHENTICATION BEHAVIOR REGRESSION"
        where = head["routes"].get(key, info)
        findings.append({"status": status, "method": method, "path": path,
                         "base": old, "head": new, "file": where["file"], "line": where["line"]})
    return {"checked": checked, "findings": findings, "not_tested": not_tested}


def scan(base_rev, do_install):
    repo = Path(git("rev-parse", "--show-toplevel").strip())
    base_rev = git("rev-parse", "--verify", f"{base_rev}^{{commit}}").strip()
    cfg = load_config(base_rev)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base_dir = Path(tmp, "base")
        git("worktree", "add", "-q", "--detach", str(base_dir), base_rev, cwd=repo)
        try:
            if not uses_fastapi(base_dir):
                return {"result": "NOT APPLICABLE", "checked": 0, "findings": [], "not_tested": []}
            base = run_worker(base_dir, cfg, None, tmp, "base", do_install)
            routes = {k: v["path"] for k, v in base["routes"].items()}
            head = run_worker(repo, cfg, routes, tmp, "head", do_install)
            report = compare(cfg, base, head)
        finally:
            git("worktree", "remove", "--force", str(base_dir), cwd=repo)
    broken = any(s >= 500 for s in base["results"].values())
    if any(f["status"].startswith("AUTH") for f in report["findings"]):
        report["result"] = "FAILED"
    elif not report["checked"] and broken:
        raise SetupError("base app only errored on protected candidates; check env and fixtures")
    elif not report["checked"]:
        report["result"] = "NOT APPLICABLE"
    else:
        report["result"] = "PASS (PARTIAL)" if report["not_tested"] else "PASS"
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("CHAINGUARD_BASE_REVISION"))
    ap.add_argument("--install", action="store_true", help="one fresh venv per revision")
    ap.add_argument("--json", help="also write the report to this file")
    args = ap.parse_args()
    try:
        if not args.base:
            raise SetupError("no base revision: set --base or CHAINGUARD_BASE_REVISION")
        report = scan(args.base, args.install)
    except (SetupError, OSError, subprocess.TimeoutExpired) as e:
        report = {"result": "SETUP ERROR", "error": str(e), "findings": [], "not_tested": []}
    print("MERGESHIELD RUNTIME")
    for f in report["findings"]:
        print(f"\n{f['status']}\n  {f['method']} {f['path']}\n  Source: {f['file']}:{f['line']}"
              f"\n  Base: {f['base']}  PR: {f['head']}")
        if f["status"].startswith("AUTH"):
            print("  Anonymous requests are no longer rejected the same way."
                  "\n  Restore the authentication requirement, or investigate the new response.")
    for item in report["not_tested"]:
        print(f"NOT TESTED: {item}")
    if "error" in report:
        print(report["error"])
    print(f"\nRESULT: {report['result']} (protected routes checked: {report.get('checked', 0)})")
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2), "utf-8")
    sys.exit({"FAILED": 1, "SETUP ERROR": 2}.get(report["result"], 0))


if __name__ == "__main__":
    main()
