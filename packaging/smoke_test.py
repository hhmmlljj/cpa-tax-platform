"""Start the frozen desktop app and drive it like a new user would.

    python packaging/smoke_test.py <path to app executable>

Signs up, downloads the year's filing package (PDF/CSV) and a backup, then
clicks Quit and checks that the app stopped. Exits non-zero on any failure.
"""

import os
import subprocess
import sys
import tempfile
import time

import httpx

PORT = 8799
BASE = f"http://127.0.0.1:{PORT}"


def wait_up(proc: subprocess.Popen, seconds: int = 90) -> None:
    for _ in range(seconds * 2):
        if proc.poll() is not None:
            raise SystemExit(f"app exited early with code {proc.returncode}")
        try:
            if httpx.get(f"{BASE}/health", timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise SystemExit("app did not start")


def main(exe: str) -> None:
    data = tempfile.mkdtemp(prefix="cpa-smoke-")
    env = {**os.environ, "CPA_TAX_DATA_DIR": data}
    proc = subprocess.Popen([exe, "--no-browser", "--port", str(PORT)], env=env)
    try:
        wait_up(proc)
        again = subprocess.run([exe, "--no-browser"], env=env, timeout=60)   # second launch reuses the first
        assert again.returncode == 0 and proc.poll() is None
        c = httpx.Client(base_url=BASE, follow_redirects=True, timeout=30)
        assert "Set up your business" in c.get("/app").text     # first start goes straight to setup
        r = c.post("/app/signup", data={
            "business_name": "Smoke Test LLC", "owner_name": "Owner", "email": "owner@smoke.test",
            "password": "correct-horse", "state": "TX", "entity_type": "single_member_llc",
            "ein": "12-3456789", "deposit_schedule": "monthly"})
        assert r.status_code == 200 and "Getting started" in c.get("/app").text, r.text[:300]
        assert c.get("/app/static/app.css").status_code == 200
        z = c.get("/app/taxes/2026/all.zip")
        assert z.status_code == 200 and z.content[:2] == b"PK", z.status_code
        b = c.get("/app/settings/backup")
        assert b.status_code == 200 and b.content[:2] == b"PK"
        assert "has stopped" in c.post("/app/quit").text
        proc.wait(timeout=30)
        for name in ("cpa_tax.db", "field.key"):
            assert os.path.exists(os.path.join(data, name)), name
        print(f"smoke test passed: filings zip {len(z.content)} bytes, backup {len(b.content)} bytes")
    finally:
        if proc.poll() is None:
            proc.kill()
            log = os.path.join(data, "app.log")
            if os.path.exists(log):
                with open(log) as f:
                    print(f.read())


if __name__ == "__main__":
    main(sys.argv[1])
