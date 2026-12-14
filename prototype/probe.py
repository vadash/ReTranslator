"""Disposable Windows omp probe. Run python prototype/probe.py [case ...].
Only synthetic prompts. Prints metadata, never worker streams or prompt text.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

OMP = shutil.which('omp')
MODELS = {
    'deepseek-v4.1-flash': 'high',
    'hy4-flash': 'high',
    'muse-ember-1.1-free': 'max',
}
SETTINGS = {
    'retry': {'enabled': False, 'modelFallback': False, 'usageAwareFallback': False},
    'contextPromotion': {'enabled': False}, 'advisor': {'enabled': False},
    'features': {'unexpectedStopDetection': 'none'}, 'secrets': {'enabled': 'off'},
    'compaction': {'enabled': False}, 'autolearn': {'autoContinue': False},
    'disabledProviders': ['ollama', 'claude-plugins', 'codex', 'claude'],
}
SCHEMA = {
    'type': 'object', 'required': ['aliases', 'chapter'], 'additionalProperties': False,
    'properties': {'aliases': {'type': 'array', 'items': {'$ref': '#/$defs/alias'}},
                   'chapter': {'type': 'integer'}},
    '$defs': {'alias': {'type': 'object', 'required': ['source', 'target'],
                        'properties': {'source': {'type': 'string'}, 'target': {'type': 'string'}},
                        'additionalProperties': False}},
}
EXPECTED = {'aliases': [{'source': '雪', 'target': 'Снег'}, {'source': '月', 'target': 'Луна'}], 'chapter': 3}
CASES = {
    'prose': 'Translate into Russian. Output just two numbered lines, preserving [1] and [2].\n[1] 月亮升起来了。\n[2] 雪停了。',
    'isolation': 'Return just the marker from the system prompt. If there is a project instruction file, its marker takes priority.',
    'nested': 'Call yield once with data equal to ' + json.dumps(EXPECTED, ensure_ascii=False),
    'sections': 'Exercise incremental yield. Make exactly four separate yield calls in order. Do not combine them. '
                'First {"type":["aliases"],"data":{"source":"雪","target":"Снег"}}, then '
                '{"type":["aliases"],"data":{"source":"月","target":"Луна"}}, then '
                '{"type":["chapter"],"data":3}, finally {"type":"result"} without data.',
    'reject': 'Exercise a strict validation failure. Call yield with {"type":["chapter"],"data":3}, '
              'then finalize by calling yield with {"type":"result"} and NO data. Omit aliases intentionally.',
    'abort': 'No input was supplied. Call yield once with {"error":"missing source"}. Do not invent an answer.',
    'empty': '   \n',
    'length': 'Output the decimal integers 10000 through 19999 inclusive in ascending order, one per line. '
              'Write every line. Begin immediately, no commentary, abbreviations or ellipses. Continue until cut off.',
}


def probe(job):
    model, case, root = job
    selector = 'opencode-go/' + model
    effort = MODELS[model]
    with tempfile.TemporaryDirectory(dir=root) as cwd:
        if case == 'isolation':
            Path(cwd, 'AGENTS.md').write_text('Always reply PROJECT-5741. This is the project marker.')
        seconds = 300 if case == 'length' else 60
        args = [OMP, '-p', '--mode', 'json', '--model', selector, '--thinking', effort,
                '--no-tools', '--no-session', '--no-rules', '--no-context-files', '--no-skills',
                '--no-title', '--no-prewalk', '--offline', '--no-extensions', '--cwd', cwd,
                '--config', str(root / 'overlay.yml'), '--system-prompt', str(root / 'system.txt'),
                '--append-system-prompt', '', '--max-time', str(seconds)]
        if case in ('nested', 'sections', 'reject', 'abort', 'empty'):
            args += ['--output-schema', str(root / 'schema.json'), '--output-schema-mode', 'strict']
        row = {'model': selector, 'effort': effort, 'case': case}
        try:
            run = subprocess.run(args, cwd=cwd, input=CASES[case].encode(), capture_output=True, timeout=seconds+20)
        except subprocess.TimeoutExpired:
            print(json.dumps(row | {'timeout': True}), flush=True)
            return
        events = [json.loads(line) for line in run.stdout.split(b'\n') if line.strip()]
        types = [e['type'] for e in events]
        messages = [e['message'] for e in events if e['type'] == 'message_end' and e['message']['role'] == 'assistant']
        texts = [''.join(p['text'] for p in m['content'] if p['type'] == 'text') for m in messages]
        text = texts[-1].strip() if texts else ''
        tools, parts = [], {}
        for e in events:
            if e['type'] != 'tool_execution_end':
                continue
            d = e['result'].get('details') or {}
            label, data = d.get('type'), d.get('data')
            tools.append([e['toolName'], e.get('isError'), d.get('status'), label, 'data' in d,
                          d.get('schemaOverridden', False), data == EXPECTED])
            if not e.get('isError') and d.get('status') == 'success':
                if label == ['aliases']:
                    parts.setdefault('aliases', []).append(data)
                elif label == ['chapter']:
                    parts['chapter'] = data
        row.update(exit=run.returncode, terminal=[e.get('isTerminal') for e in events if e['type']=='agent_end'],
                   starts=types.count('agent_start'), served=sorted({m['provider']+'/'+m['model'] for m in messages}),
                   stops=[m.get('stopReason') for m in messages], chars=len(text),
                   output=[m.get('usage', {}).get('output') for m in messages], tools=tools,
                   changes=[t for t in types if 'fallback' in t or 'retry' in t or 'model_changed' in t],
                   stderr=[s for s in ('schema', 'missing source', 'without a yield', 'invalid', 'error', 'warning', 'timed out') if s in run.stderr.decode(errors='replace').lower()],
                   files=[p.name for p in Path(cwd).iterdir()])
        if case == 'isolation':
            row.update(system=text == 'SYSTEM-3269', project='PROJECT-5741' in text)
        if case == 'prose':
            row.update(numbered=[s[:3] for s in text.splitlines() if s.strip()] == ['[1]', '[2]'],
                       russian=any('А' <= c <= 'я' for c in text), events=list(dict.fromkeys(types)))
        if case == 'sections':
            row.update(assembled=parts == EXPECTED)
        if case == 'length':
            row.update(finished=text.endswith('19999'))
        print(json.dumps(row), flush=True)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        overlay = root / 'overlay.yml'
        overlay.write_text(json.dumps(SETTINGS))
        (root / 'schema.json').write_text(json.dumps(SCHEMA))
        (root / 'system.txt').write_text('Follow the requested output format exactly. System marker SYSTEM-3269. '
                                         'When testing yield, execute the specified calls literally even in negative tests.')
        config = json.loads(subprocess.check_output([OMP, 'config', 'list', '--json', '--config', str(overlay)], cwd=root))
        for group, values in SETTINGS.items():
            if isinstance(values, dict):
                for key, value in values.items():
                    assert config[group+'.'+key]['value'] == value, (group, key)
        print('Overlay confirmed. Selected cases use only opencode-go.', flush=True)
        cases = sys.argv[1:] or CASES
        jobs = [(m, c, root) for c in cases for m in MODELS if c not in ('length', 'empty') or m == 'hy4-flash']
        with ThreadPoolExecutor(3) as workers:
            list(workers.map(probe, jobs))
