"""主機だけで動かす認証の自動復旧。GitHub側の認証が切れたときだけ、専用プロファイルから取り直して渡す。

Cookieの値は画面にもログにも出さない。判定(decide)は通信から分離する。
"""
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

REPO = "kanazawa18-19/sales-qa-bot"
SECRET = "NOTEBOOKLM_STORAGE_JSON"
NOTEBOOK_ID = "ff4df3ed-ae9a-4684-a8d1-8b00a8833ba0"
# 通常のChromeで取るとログインがこのMacに縛られ(DBSC)、GitHubでは約2時間で切れる。付属Chromiumの専用プロファイルを使う。
HOME = Path.home() / ".notebooklm-sales-qa-unbound-20261225"
STORAGE = HOME / "profiles/default/storage_state.json"
STATE = Path.home() / "Library/Application Support/sales-qa-bot/auth-recover.json"
RETRY_AFTER_FAILURE = 6 * 3600  # 失敗のたびにChromeを開き続けない
AUTH_STAGES = ("stage=GOOGLE_AUTH_REFRESH", "stage=NOTEBOOKLM_REACH_CHECK")


def seconds(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def decide(runs, secret_updated_at, last_failure, now):
    """今のSecretで直近2回続けて失敗したときだけ復旧する。1回だけの失敗は通信の揺れとみなす。"""
    done = [r for r in runs if r["status"] == "completed" and r["conclusion"] in ("success", "failure", "timed_out")
            and seconds(r["created_at"]) > seconds(secret_updated_at)]
    done.sort(key=lambda r: r["created_at"], reverse=True)
    if len(done) < 2 or any(r["conclusion"] != "failure" for r in done[:2]):
        return "healthy"
    if last_failure and 0 <= now - last_failure < RETRY_AFTER_FAILURE:
        return "cooldown"
    return "recover"


def log(text):
    print(dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S ") + text, flush=True)


def run(args, timeout=60, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=True, **kwargs).stdout


def api(path):
    return json.loads(run(["gh", "api", f"repos/{REPO}/{path}"]))


def notebooklm(*args):
    return ["uvx", "--from", "notebooklm-py[browser]==0.8.7", "--with", "playwright==1.66.1", "notebooklm", *args]


def notify(text):
    try:
        run(["osascript", "-e", "on run a", "-e", 'display notification (item 1 of a) with title "Sales QA Bot"',
             "-e", "end run", text], timeout=15)
    except Exception:
        log("NOTIFY_FAILED")


def recover():
    started = time.time()
    stage = "LOGIN"
    try:
        run(notebooklm("login", "--browser", "chromium", "--browser-timeout", "90"), timeout=240,
            env={**os.environ, "NOTEBOOKLM_HOME": str(HOME)})
        if STORAGE.stat().st_mtime < started - 1:
            raise RuntimeError
        stage = "VERIFY"
        with tempfile.TemporaryDirectory() as directory:
            # 検査でCookieが更新されても、検査に使った最新のものをそのまま渡す。
            path = Path(directory) / "storage.json"
            shutil.copyfile(STORAGE, path)
            path.chmod(0o600)
            check = json.loads(run(notebooklm("--storage", str(path), "auth", "check", "--test", "--json"), timeout=90))
            if check.get("status") != "ok":
                raise RuntimeError
            if NOTEBOOK_ID not in run(notebooklm("--storage", str(path), "list", "--json"), timeout=90):
                raise RuntimeError
            stage = "SECRET_SAVE"
            with path.open() as storage:
                subprocess.run(["gh", "secret", "set", SECRET, "--repo", REPO], stdin=storage,
                               capture_output=True, timeout=60, check=True)
        stage = "REFRESH_REQUEST"
        run(["gh", "workflow", "run", "auth-refresh.yml", "--repo", REPO, "--ref", "main"])
        return None
    except Exception:
        return stage  # 例外本文は認証情報を含み得るため残さない


def main():
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    try:
        runs = api("actions/workflows/auth-refresh.yml/runs?branch=main&per_page=30")["workflow_runs"]
        action = decide(runs, api(f"actions/secrets/{SECRET}")["updated_at"], state.get("last_failure"), time.time())
        if action == "recover":
            latest = next(r for r in runs if r["status"] == "completed" and r["conclusion"] == "failure")
            text = run(["gh", "run", "view", str(latest["id"]), "--repo", REPO, "--log-failed"])
            if not any(value in text for value in AUTH_STAGES):
                action = "not_auth_failure"
    except Exception:
        log("CHECK_FAILED")
        return 1
    log("CHECK " + action)
    if action != "recover":
        return 0
    failed = recover()
    state = {"last_failure": time.time()} if failed else {"last_recovered": time.time()}
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state))
    if failed:
        log("RECOVER_FAILED stage=" + failed)
        notify("NotebookLMの自動復旧に失敗しました。再ログインが必要な可能性があります。6時間後に再試行します。")
        return 1
    log("RECOVER_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
