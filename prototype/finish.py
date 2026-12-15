"""Finish the combined-role trial from cached calls; do not extend failed stage attempts."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import time

import combined as c
import cheap
import screen as s

OUT = c.OUT
PRIVATE = c.PRIVATE


def accepted(ch, wf, kind, sections=2):
    return [s.load(PRIVATE/f'w{ch}-{wf}-{kind}{i}.accepted') for i in range(1, sections+1)]


def failure_from_attempts(ch, wf, role):
    rows = []
    for p in sorted(PRIVATE.glob(f'w{ch}-{wf}-{role}-*.json')):
        m = s.load(p)
        rows.append({'file': p.name, 'stops': m.get('stops'), 'errors': m.get('errors'), 'selector': m.get('selector')})
    return rows


start = time.monotonic()
results = {}
jobs = {}
with ThreadPoolExecutor(3) as pool:
    for wf in c.WORKFLOWS:
        record = {}
        for ch in (507, 508):
            draft_sections = accepted(ch, wf, 'draft', 2)
            edited_sections = accepted(ch, wf, 'edit', 2)
            final = cheap.flatten(edited_sections)
            mem_path = PRIVATE/f'w{ch}-{wf}-memory.accepted'
            if mem_path.exists():
                mem = s.load(mem_path)
                mem_status = 'complete'
            else:
                mem = None
                mem_status = 'failed after three structured-output attempts'
            align_path = PRIVATE/f'w{ch}-{wf}-align.accepted'
            if not align_path.exists():
                jobs[(wf, ch)] = pool.submit(c.align_final, wf, ch, c.WORKFLOWS[wf]['align'], c.SOURCE[ch], final)
            record[str(ch)] = {
                'draft_sections': draft_sections,
                'edited_sections': edited_sections,
                'final': final,
                'memory': mem,
                'memory_status': mem_status,
                'memory_attempts': failure_from_attempts(ch, wf, 'memory'),
                'alignment': None,
                'structure': None,
            }
        results[wf] = record
    for (wf, ch), job in jobs.items():
        results[wf][str(ch)]['alignment'] = job.result()
        print(f'{wf} {ch} alignment complete', flush=True)

for wf in c.WORKFLOWS:
    for ch in (507, 508):
        rec = results[wf][str(ch)]
        value = rec['alignment']
        if not isinstance(value, list):
            value = value or s.load(PRIVATE/f'w{ch}-{wf}-align.accepted')
            rec['alignment'] = value['rows']
        rec['structure'] = c.structure_check(c.SOURCE[ch], rec['final'], rec['alignment'])
        s.dump(PRIVATE/f'workflow-{wf}.json', results[wf])
        print(f'{wf} {ch}: paragraphs={len(rec["final"])}; memory={rec["memory_status"]}; structure={rec["structure"]}', flush=True)
s.dump(PRIVATE/'all-results.json', results)

# Build blind plain-text bundle using existing random identifier logic.
rng = s.SystemRandom()
sections_list = [(507, c.SOURCE[507]), (508, c.SOURCE[508])]
versions = {wf: [results[wf]['507']['final'], results[wf]['508']['final']] for wf in c.WORKFLOWS}
cheap.PRIVATE = PRIVATE
head = ('Сопоставь три русских перевода двух последовательных отрывков из глав 507 и 508. '
        'Читай в порядке {order}. Напиши отчёт по-русски. Буквы условны. '
        'Оцени каждый текст самостоятельно, затем сравни их по каждому отрывку. '
        'Совпадающие фрагменты считай равноценными. Проверь преемственность между отрывками 1 и 2: '
        'единство имён и терминов, обращения говорящих, сохранение паузы и точность смысла. '
        'Не додумывай события между отрывками.')
cheap.bundle(OUT/'combined', sections_list, versions, head, rng)

# Summarize attempts including retries.
groups = {}
for path in sorted(PRIVATE.glob('w*.json')):
    m = re.match(r'^w(\d{3})-(ref|mixed|muse)-(draft\d|edit\d|memory|align)-\d+\.json$', path.name)
    if not m:
        continue
    ch, wf, kind = m.groups()
    role = re.sub(r'\d+$', '', kind)
    meta = s.load(path)
    key = (wf, role)
    g = groups.setdefault(key, {'selector': meta.get('selector'), 'effort': meta.get('effort'),
                                'accepted': 0, 'rejected': 0, 'input': 0, 'cacheRead': 0,
                                'output': 0, 'seconds': 0.0})
    g['rejected'] += 1
    g['seconds'] += meta.get('seconds', 0)
    for u in meta.get('usage', []):
        g['input'] += u.get('input') or 0
        g['cacheRead'] += u.get('cacheRead') or 0
        g['output'] += u.get('output') or 0
for (wf, role), g in groups.items():
    g['accepted'] = len(list(PRIVATE.glob(f'w*-{wf}-{role}*.accepted')))
    # An accepted call resolves one failed attempt as the final attempt; count rejected as attempts - accepted.
    g['rejected'] = g['rejected'] - g['accepted']
summary = {
    'wall_seconds_including_resume': round(time.monotonic() - start, 2),
    'groups': [dict(workflow=wf, role=role, **g) for (wf, role), g in sorted(groups.items())],
    'failures': {
        'w508-ref-memory': results['ref']['508']['memory_attempts'],
    },
    'structure': {wf: {ch: results[wf][ch]['structure'] for ch in ('507', '508')} for wf in c.WORKFLOWS},
    'memory_507': {wf: results[wf]['507']['memory'] for wf in c.WORKFLOWS},
}
s.dump(PRIVATE/'summary.json', summary)
print(json.dumps({k: summary[k] for k in ('groups', 'failures', 'structure')}, ensure_ascii=False, indent=2), flush=True)
