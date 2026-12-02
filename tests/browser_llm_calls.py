"""Start isolated UI test services; never start a model or edit user projects."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agents.models import OrchestrationResult
from agents.provider import CompletionRequest, CompletionResponse, ProviderConfig
from webapi.agent_traces import AgentTraceWriter
from webapi.storage import Store


def main():
    root = Path(__file__).resolve().parents[1]
    directory = root / 'runs/llm_monitor_browser'
    directory.mkdir(exist_ok=True, parents=True)
    ready_file = directory / 'ready.json'
    if ready_file.exists():
        ready_file.unlink()
    data = directory / 'data'
    store = Store(data)
    project = store.create_project('Проверка мониторинга LLM')
    run = store.create_run(project['id'], 'Посчитай количество оплаченных заказов', [], 'mock_uploaded', None, 3)
    saved = OrchestrationResult(status='ready_for_verification', request_id=run['id'])
    store.update_run(run['id'], status='running', phase='analyst', result_json=saved.model_dump_json())
    writer = AgentTraceWriter(data, run['id'])
    call_id = writer.request(CompletionRequest(agent='analyst', system_prompt='Извлеки явные требования пользователя. Верни JSON.',
        user_payload={'text': 'Посчитай количество оплаченных заказов для каждого клиента.', 'sources': ['orders', 'order_items']}),
        ProviderConfig(provider='mock', model='ui-test-fixture'))
    node_dir = next(Path(item) for item in os.environ['PATH'].split(';') if item.endswith('dependencies\\node\\bin'))
    env = dict(os.environ, LLM_PROVIDER='mock', PIPEVERIFY_WEB_DATA_DIR=str(data),
               PIPEVERIFY_API_PROXY='http://127.0.0.1:8041', NODE_PATH=str(node_dir.parent / 'node_modules'))
    fixture = dict(base='http://127.0.0.1:5195', projectId=project['id'], runId=run['id'])
    (directory / 'fixture.json').write_text(json.dumps(fixture), encoding='utf8')
    processes, logs = [], []
    def start(name, args, cwd=root):
        log = (directory / f'{name}.log').open('w', encoding='utf8')
        logs.append(log)
        process = subprocess.Popen(args, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT)
        processes.append(process)
        return process
    def ready(url):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(url, timeout=1).close()
                return
            except OSError:
                time.sleep(.25)
        raise TimeoutError(url)
    try:
        start('api', [sys.executable, '-m', 'uvicorn', 'webapi.app:app', '--host', '127.0.0.1', '--port', '8041'])
        ready('http://127.0.0.1:8041/api/health')
        start('vite', [str(node_dir / 'node.exe'), 'node_modules/vite/bin/vite.js', '--host', '127.0.0.1', '--port', '5195', '--strictPort'], root / 'frontend')
        ready(fixture['base'])
        browser = start('browser', [str(node_dir / 'node.exe'), str(root / 'tests/browser_llm_calls.cjs'), str(directory)])
        deadline = time.monotonic() + 45
        while not ready_file.exists() and browser.poll() is None and time.monotonic() < deadline:
            time.sleep(.1)
        assert ready_file.exists(), 'Browser did not observe the pending request'
        writer.response('analyst', call_id, CompletionResponse(content='{"rule_ids": ["paid_only", "customer_order_count"]}',
                          model='ui-test-fixture', prompt_tokens=42, completion_tokens=12), 1500)
        assert browser.wait(timeout=45) == 0, 'Browser failed; see browser.log'
        print((directory / 'result.json').read_text(encoding='utf8'))
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
        for log in logs:
            log.close()


if __name__ == '__main__':
    main()
