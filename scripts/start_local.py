"""Start the local application from the user's Windows session.

Run start-local.cmd outside the agent's execution environment. Existing servers
are preserved. Only local services are started; no model downloads or test runs.
"""

from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser


ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "runs" / "local-server.json"
NODE_RUNTIME = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node.exe"


def code_revision() -> str:
    digest = hashlib.sha256()
    # A config/key change needs a fresh API process; only the digest is stored.
    config_path = ROOT / ".env"
    if config_path.is_file():
        digest.update(config_path.read_bytes())
    for folder in ["agents", "backend", "webapi", "airflow_adapter", "frontend/src"]:
        for path in sorted((ROOT / folder).rglob("*")):
            if path.suffix not in {".py", ".ts", ".tsx", ".css"}:
                continue
            digest.update(path.relative_to(ROOT).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def get_json(url: str, timeout: float = 2):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


def free_port(preferred: int, alternatives: list[int]) -> int:
    for port in [preferred, *alternatives]:
        with socket.socket() as connection:
            try:
                connection.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"No free local port in {[preferred, *alternatives]}")


def node_executable() -> str:
    candidates = [str(NODE_RUNTIME), shutil.which("node")]
    for candidate in candidates:
        if not candidate or not Path(candidate).is_file():
            continue
        version = subprocess.check_output([candidate, "--version"], text=True, timeout=10).strip()
        major, minor = map(int, version.lstrip("v").split(".")[:2])
        if major >= 24 or (major == 22 and minor >= 12):
            return candidate
    raise RuntimeError("Node.js 22.12+ or 24+ is required. See README.md.")


def dependencies() -> tuple[str, str | None]:
    node = node_executable()
    for module in ["fastapi", "uvicorn", "duckdb", "dotenv"]:
        __import__(module)
    if not (ROOT / "frontend/node_modules/vite/bin/vite.js").is_file():
        raise RuntimeError("Frontend dependencies are missing. Run pnpm install in frontend.")
    ollama = shutil.which("ollama")
    fallback = Path.home() / "AppData/Local/Programs/Ollama/ollama.exe"
    if not ollama and fallback.is_file():
        ollama = str(fallback)
    if not ollama and os.getenv("LLM_PROVIDER") != "deepseek":
        raise RuntimeError("Ollama is missing. See README.md.")
    return node, ollama


def main() -> None:
    if os.name != "nt":
        raise RuntimeError("This launcher is for Windows. See README.md for other systems.")
    os.chdir(ROOT)
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", override=False)
    node, ollama = dependencies()
    if "--check" in sys.argv:
        print("Dependencies OK. No services started.", flush=True)
        return

    # Reuse only a previously recorded PipeVerify instance with a responding API.
    revision = code_revision()
    if STATE.is_file():
        try:
            previous = json.loads(STATE.read_text(encoding="utf-8"))
            ui = previous["ui"]
            if previous.get("code_revision") == revision and get_json(ui + "/api/health").get("status") == "ok":
                capabilities = get_json(ui + "/api/capabilities")
                if "demo_text" in capabilities:
                    print("Already running: " + ui + "/projects", flush=True)
                    webbrowser.open(ui + "/projects")
                    return
        except (OSError, ValueError, KeyError):
            pass

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PATH"] = str(Path(node).parent) + os.pathsep + env.get("PATH", "")
    api_port = free_port(8000, list(range(8017, 8027)))
    ui_port = free_port(5173, list(range(5175, 5185)))
    logs = ROOT / "runs" / ("local_" + time.strftime("%Y%m%d_%H%M%S") + "_" + str(os.getpid()))
    logs.mkdir(parents=True, exist_ok=True)
    children: list[subprocess.Popen] = []

    def launch(name: str, args: list[str], cwd: Path = ROOT):
        with (logs / (name + ".log")).open("w", encoding="utf-8") as output:
            process = subprocess.Popen(
                args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT, close_fds=True,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        children.append(process)
        return process

    def wait_json(url: str):
        for _ in range(60):
            if any(process.poll() is not None for process in children):
                raise RuntimeError("A service exited. Logs: " + str(logs))
            try:
                return get_json(url)
            except (OSError, ValueError):
                time.sleep(1)
        raise RuntimeError("Service did not become ready: " + url + "; logs: " + str(logs))

    try:
        if env.get("LLM_PROVIDER") == "deepseek":
            from agents.provider import ProviderConfig
            ProviderConfig.from_env()  # Validate the cloud config without calling the API.
            model_port = None
            print("Using configured DeepSeek model...", flush=True)
        else:
            model_port = prepare_ollama(env, ollama, launch, wait_json)
        env["PIPEVERIFY_API_PROXY"] = f"http://127.0.0.1:{api_port}"

        print("Starting application API...", flush=True)
        launch("api", [sys.executable, "-m", "uvicorn", "webapi.app:app",
                       "--host", "127.0.0.1", "--port", str(api_port)])
        health = wait_json(f"http://127.0.0.1:{api_port}/api/health")
        if health.get("status") != "ok":
            raise RuntimeError("API health check failed.")
        print("Starting website...", flush=True)
        launch("ui", [node, "node_modules/vite/bin/vite.js", "--host", "127.0.0.1",
                      "--port", str(ui_port), "--strictPort"], ROOT / "frontend")
        ui = f"http://127.0.0.1:{ui_port}"
        if wait_json(ui + "/api/health").get("status") != "ok":
            raise RuntimeError("Website API proxy check failed.")
        capabilities = get_json(ui + "/api/capabilities")
        if not capabilities.get("llm_available"):
            raise RuntimeError("Model configuration is unavailable.")
        with urllib.request.urlopen(ui + "/projects", timeout=5) as response:
            if response.status != 200 or 'id="root"' not in response.read().decode("utf-8"):
                raise RuntimeError("Website document check failed.")
        STATE.write_text(json.dumps({
            "ui": ui, "api_port": api_port, "ollama_port": model_port,
            "pids": [process.pid for process in children], "logs": str(logs), "code_revision": revision,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print("Ready: " + ui + "/projects", flush=True)
        print("Logs: " + str(logs), flush=True)
        webbrowser.open(ui + "/projects")
    except BaseException:
        for process in reversed(children):
            if process.poll() is None:
                process.terminate()
        raise


def prepare_ollama(env, ollama, launch, wait_json):
    print("Starting local model service...", flush=True)
    try:
        tags = get_json("http://127.0.0.1:11434/api/tags")
        model_port = 11434
    except (OSError, ValueError):
        model_port = free_port(11434, list(range(11439, 11449)))
        env["OLLAMA_HOST"] = f"127.0.0.1:{model_port}"
        launch("ollama", [ollama, "serve"])
        tags = wait_json(f"http://127.0.0.1:{model_port}/api/tags")
    names = {model["name"] for model in tags["models"]}
    model = "pipeverify-qwen3:4b"
    if model not in names:
        raise RuntimeError(f"Local model {model} is missing; no model was downloaded.")
    env.update(
        LLM_PROVIDER="openai_compatible", LLM_MODEL=model, LLM_API_KEY="ollama",
        LLM_ENDPOINT=f"http://127.0.0.1:{model_port}/v1/chat/completions",
    )
    for key, value in {
        "LLM_MAX_REQUESTS": "12", "LLM_MAX_TOTAL_TOKENS": "90000",
        "LLM_MAX_OUTPUT_TOKENS": "3200", "LLM_TIMEOUT_SECONDS": "600",
        "LLM_MAX_ELAPSED_SECONDS": "1200",
    }.items():
        env.setdefault(key, value)

    return model_port


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("Startup failed: " + str(error), file=sys.stderr, flush=True)
        raise SystemExit(1)
