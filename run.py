"""One-command launcher for QUANT PILOT: `python run.py`

* creates .env from .env.example on first run (Demo Mode on)
* installs Python deps into .venv and npm deps if missing
* starts the FastAPI backend and the Vite frontend, waits until both respond
* Ctrl+C stops both
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FRONTEND = ROOT / "frontend"
VENV = ROOT / ".venv"
PY = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def npm_executable() -> str:
    """Find npm even when its installation directory is missing from PATH."""
    names = ("npm.cmd", "npm") if os.name == "nt" else ("npm",)
    for name in names:
        found = shutil.which(name)
        if found:
            npm_dir = str(Path(found).resolve().parent)
            os.environ["PATH"] = npm_dir + os.pathsep + os.environ.get("PATH", "")
            return found

    if os.name == "nt":
        candidates = (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs" / "npm.cmd",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "nodejs" / "npm.cmd",
            Path(os.environ.get("APPDATA", "")) / "npm" / "npm.cmd",
        )
        for candidate in candidates:
            if candidate.is_file():
                os.environ["PATH"] = str(candidate.parent) + os.pathsep + os.environ.get("PATH", "")
                return str(candidate)
    raise FileNotFoundError("npm was not found. Install Node.js or add its installation directory to PATH.")


def env_port() -> int:
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("API_PORT="):
            return int(line.split("=", 1)[1].split("#")[0].strip())
    return 8766


def ensure_setup() -> None:
    if not (ROOT / ".env").exists():
        shutil.copy(ROOT / ".env.example", ROOT / ".env")
        print("• Created .env from .env.example (Demo Mode on)")
    if not PY.exists():
        print("• Creating Python virtualenv…")
        subprocess.check_call([sys.executable, "-m", "venv", str(VENV)])
        subprocess.check_call([str(PY), "-m", "pip", "install", "-q", "-r", str(ROOT / "requirements.txt")])
    if not (FRONTEND / "node_modules").exists():
        print("• Installing frontend packages (first run)…")
        subprocess.check_call([npm_executable(), "install", "--no-audit", "--no-fund"], cwd=FRONTEND)


def wait_for(url: str, timeout: float = 90) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status < 500:
                    return True
        except Exception:  # noqa: BLE001 - still booting
            time.sleep(0.8)
    return False


def main() -> int:
    ensure_setup()
    port = env_port()
    frontend_port = int(os.getenv("QP_FRONTEND_PORT", "5174"))
    api_url = f"http://127.0.0.1:{port}/api/health"
    web_url = f"http://127.0.0.1:{frontend_port}/"
    api_already_running = wait_for(api_url, timeout=1)
    web_already_running = wait_for(web_url, timeout=1)
    npm = None if web_already_running else npm_executable()
    env = {**os.environ, "QP_API": f"http://127.0.0.1:{port}", "PYTHONUNBUFFERED": "1"}
    backend = None
    frontend = None

    if not api_already_running:
        backend = subprocess.Popen(
            [str(PY), "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=ROOT,
            env=env,
        )
    if not web_already_running:
        frontend = subprocess.Popen(
            [npm, "run", "dev", "--", "--host", "127.0.0.1", "--port", str(frontend_port), "--strictPort"],
            cwd=FRONTEND,
            env=env,
        )

    ok_api = wait_for(api_url)
    ok_web = wait_for(web_url)
    print("\n" + "=" * 64)
    print("  QUANT PILOT")
    print("=" * 64)
    print(f"  App      : http://localhost:{frontend_port}        {'OK' if ok_web else 'NOT RESPONDING'}")
    print(f"  API      : http://127.0.0.1:{port}/api/health   {'OK' if ok_api else 'NOT RESPONDING'}")
    print("  Restart  : python run.py   (or: npm run start)")
    print("-" * 64)
    print("  Quick start")
    print(f"  1. Open http://localhost:{frontend_port}; Agent Constellation opens by default")
    print("  2. Click 'Broker' to choose the built-in paper account or a broker's paper account")
    print("  3. Click any agent orb in the Constellation to inspect it")
    print("  4. Settings: tune AEGIS rules; connect MT5 (Windows) for demo orders")
    print("  5. Add ANTHROPIC_API_KEY to .env to let Claude run the Analyst")
    print("-" * 64)
    print("  Educational use only. Not financial advice. Trading involves risk of loss.")
    print("=" * 64 + "\n")
    try:
        owned_processes = [p for p in (backend, frontend) if p is not None]
        while owned_processes and all(p.poll() is None for p in owned_processes):
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for p in (frontend, backend):
            if p is not None and p.poll() is None:
                if os.name == "nt":
                    subprocess.call(["taskkill", "/F", "/T", "/PID", str(p.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    p.send_signal(signal.SIGINT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
