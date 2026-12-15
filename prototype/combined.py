"""Disposable combined-role trial. Run from the fixture checkout:
python tmp/combined-roles-prototype/prototype/combined.py
Uses fresh chapters 507-508, approved selectors through omp, and caches locally.
The bundle is plain text; identities stay in the private key. No prose is edited automatically.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import re
import subprocess
import sys
import time

import cheap
import coverage
import screen as s
import trial

OUT = Path('tmp/combined-roles-trial').resolve()
PRIVATE = OUT/'private'
PRIVATE.mkdir(parents=True, exist_ok=True)
s.private = trial.private = PRIVATE
trial.overlay = PRIVATE/'overlay.yml'
trial.save(trial.overlay, json.dumps(trial.SETTINGS))
config = json.loads(subprocess.check_output([trial.OMP, 'config', 'list', '--json', '--config', str(trial.overlay)], cwd=PRIVATE))
for group, values in trial.SETTINGS.items():
    if isinstance(values, dict):
        for k, v in values.items():
            assert config[group+'.'+k]['value'] == v

# Fixed source excerpts, excluding chapter headings.
book = Path('tmp/witch-cn-full.txt').read_text(encoding='gb18030')
chapters = {int(n): [p.strip() for p in text.splitlines() if p.strip()]
            for n, text in re.findall(r'(?ms)^第(\d{4})章 (.*?)(?=^第\d{4}章 |\Z)', book)}
SOURCE = {
    507: chapters[507][19:],    # body paragraphs 19-37, 19 paragraphs
    508: chapters[508][1:23],   # body paragraphs 1-22, 22 paragraphs
}
assert len(SOURCE[507]) == 19 and len(SOURCE[508]) == 22
PARTS = {
    507: [SOURCE[507][:9], SOURCE[507][9:]],
    508: [SOURCE[508][:12], SOURCE[508][12:]],
}
assert [len(p) for p in PARTS[507]] == [9, 10]
assert [len(p) for p in PARTS[508]] == [12, 10]

SELECTORS = {'smart': cheap.SMART, 'hy4': cheap.HY4, 'muse': cheap.MUSE}
WORKFLOWS = {
    'ref':   {'draft':'smart', 'edit':'smart', 'memory':'hy4',  'align':'hy4'},
    'mixed': {'draft':'smart', 'edit':'muse',  'memory':'muse', 'align':'muse'},
    'muse':  {'draft':'muse',  'edit':'muse',  'memory':'muse', 'align':'muse'},
}
SEED = s.load(Path('tmp/continuity-seed.json'))

MEM_SYSTEM = cheap.MEMORY


def context_block(hist, n, src):
    hist.setdefault('tails', {}).setdefault(str(n-1), [])
    block, terms, records, tail = cheap.context_of(hist, n, src)
    return block


def prose_call(wf, n, kind, i, selector, system, prompt):
    # kind is draft or edit. The call name includes workflow and section.
    return s.call(f'w{n}-{wf}', f'{kind}{i}', SELECTORS[selector], system, prompt)


def draft_parts(wf, n, selector, block):
    done = []
    for i, part in enumerate(PARTS[n], 1):
        prior = '\n'.join(sum(done, [])[-5:])
        extra = f'<previous>\n{prior}\n</previous>\n' if prior else ''
        prompt = cheap.prompt_context(block) + extra + '<source>\n' + '\n'.join(part) + '\n</source>'
        out = prose_call(wf, n, 'draft', i, selector, cheap.DRAFT, prompt)
        done.append(out)
        print(f'{wf} {n} draft section {i} complete ({len(out)} paragraphs)', flush=True)
    return done


def edit_parts(wf, n, selector, block, draft_parts_, processes=2):
    jobs = []
    for i, part in enumerate(PARTS[n], 1):
        request = cheap.prompt_context(block) + '<source>\n' + cheap.marked(PARTS[n], i-1) + '\n</source>\n<draft>\n' + cheap.marked(draft_parts_, i-1) + '\n</draft>'
        jobs.append((i, request))
    def run(job):
        i, request = job
        out = prose_call(wf, n, 'edit', i, selector, cheap.EDIT, request)
        print(f'{wf} {n} edit section {i} complete ({len(out)} paragraphs)', flush=True)
        return out
    with ThreadPoolExecutor(processes) as pool:
        futures = [pool.submit(run, job) for job in jobs]
        return [f.result() for f in futures]


def extract_memory(wf, n, selector, block, src, ru):
    def check(data):
        assert all(1 <= r['first'] <= r['last'] <= len(ru) for r in data['dialogue'])
    return s.call(f'w{n}-{wf}', 'memory', SELECTORS[selector], MEM_SYSTEM,
                  cheap.prompt_context(block) + s.numbered(src, ru),
                  s.obj(**s.fields), check)


def align_final(wf, n, selector, src, ru):
    def check(data):
        assert [r['source'] for r in data['rows']] == list(range(1, len(src)+1))
        for r in data['rows']:
            assert all(1 <= t <= len(ru) for t in r['target'])
            assert r['target'] or r['missing'].strip()
    return s.call(f'w{n}-{wf}', 'align', SELECTORS[selector], coverage.CHECK,
                  s.numbered(src, ru), coverage.SCHEMA, check)['rows']


def update_hist(hist, n, src, ru, mem):
    known = {w for _, w, _ in hist['terms']}
    text = '\n'.join(src)
    for term in mem['terms']:
        w = term['cn']
        if w and w in text and w not in known and term['ru'].strip():
            hist['terms'].append([n, w, term['ru']])
            known.add(w)
    hist['records'].extend(s.examples(n, src, ru, mem))
    hist['tails'][str(n)] = ru


def structure_check(src, ru, rows):
    """Review signals only: coverage gaps, grading order and hidden duplication."""
    missing = [{'source': r['source'], 'missing': r['missing']} for r in rows if r['missing'].strip()]
    covered = set()
    owners = {}
    max_seen = 0
    backwards = []
    for r in rows:
        for t in r['target']:
            owners.setdefault(t, []).append(r['source'])
        if r['target']:
            if min(r['target']) < max_seen:
                backwards.append(r['source'])
            max_seen = max(max_seen, max(r['target']))
            covered.update(r['target'])
    # Adjacent source rows may share a target paragraph through a legitimate merge.
    overlaps = sorted(t for t, srcs in owners.items() if max(srcs) - min(srcs) > 1)
    unclaimed = sorted(set(range(1, len(ru)+1)) - covered)
    return {
        'source_paragraphs': len(src),
        'russian_paragraphs': len(ru),
        'missing': missing,
        'unclaimed_targets': unclaimed,
        'overlapping_targets': overlaps,
        'backwards_source_rows': backwards,
        'flag': bool(missing or unclaimed or overlaps or backwards),
    }


def replay_500():
    # The accepted reference edit from the earlier role trial contains the known duplicated ending.
    old = s.load(Path('tmp/cheap-trial/private/500-edit-smart-s0.accepted')) + \
          s.load(Path('tmp/cheap-trial/private/500-edit-smart-s1.accepted'))
    rows = s.load(Path('tmp/cheap-trial/private/500-align-hy4.accepted'))['rows']
    src = chapters[500][1:33]  # fixed excerpt: 32 body paragraphs
    return structure_check(src, old, rows)


def run_workflow(wf, n):
    hist = deepcopy(SEED)
    hist['terms'] = [t for t in hist['terms'] if t[0] < 507 or t[1] == hist['alias']]
    hist['records'] = [r for r in hist['records'] if r[0] < 507]
    hist['tails'] = {}
    record = {}
    for ch in (507, 508):
        src = SOURCE[ch]
        block = context_block(hist, ch, src)
        s.dump(PRIVATE/f'w{ch}-{wf}-block.json', {'block': block})
        draft_sections = draft_parts(wf, ch, WORKFLOWS[wf]['draft'], block)
        edited_sections = edit_parts(wf, ch, WORKFLOWS[wf]['edit'], block, draft_sections)
        final = cheap.flatten(edited_sections)
        mem = extract_memory(wf, ch, WORKFLOWS[wf]['memory'], block, src, final)
        rows = align_final(wf, ch, WORKFLOWS[wf]['align'], src, final)
        check = structure_check(src, final, rows)
        record[str(ch)] = {
            'draft_sections': draft_sections,
            'edited_sections': edited_sections,
            'final': final,
            'memory': mem,
            'alignment': rows,
            'structure': check,
        }
        update_hist(hist, ch, src, final, mem)
        print(f'{wf} {ch} final: {len(final)} paragraphs; structural flag={check["flag"]}; missing={len(check["missing"])}; backwards={check["backwards_source_rows"]}; overlaps={check["overlapping_targets"]}', flush=True)
    return wf, record


if __name__ == '__main__':
    start = time.monotonic()
    print('Replay chapter 500 known failure:', json.dumps(replay_500(), ensure_ascii=False), flush=True)
    print('Excerpt lengths:', {n: [sum(len(p) for p in part) for part in PARTS[n]] for n in PARTS}, flush=True)
    results = {}
    with ThreadPoolExecutor(3) as pool:
        jobs = [pool.submit(run_workflow, wf, None) for wf in WORKFLOWS]
        for job in jobs:
            wf, record = job.result()
            results[wf] = record
            s.dump(PRIVATE/f'workflow-{wf}.json', record)
    s.dump(PRIVATE/'all-results.json', results)

    # Plain blind bundle. Fresh candidate labels and order.
    rng = s.SystemRandom()
    sections_list = [(507, SOURCE[507]), (508, SOURCE[508])]
    versions = {wf: [results[wf]['507']['final'], results[wf]['508']['final']] for wf in WORKFLOWS}
    # Use cheap.bundle with all local state pointed at this trial.
    cheap.PRIVATE = PRIVATE
    head = ('Сопоставь три русских перевода двух последовательных отрывков из глав 507 и 508. '
            'Читай в порядке {order}. Напиши отчёт по-русски. Буквы условны. '
            'Оцени каждый текст самостоятельно, затем сравни их по каждому отрывку. '
            'Совпадающие фрагменты считай равноценными. Проверь преемственность между отрывками 1 и 2: '
            'единство имён и терминов, обращения говорящих, сохранение паузы и точность смысла. '
            'Не додумывай события между отрывками.')
    cheap.bundle(OUT/'combined', sections_list, versions, head, rng)

    # Aggregate usage and failure counts.
    groups = {}
    for path in sorted(PRIVATE.glob('*.json')):
        if not re.match(r'^w\d{3}-(ref|mixed|muse)-(draft\d|edit\d|memory|align)-\d+\.json$', path.name):
            continue
        meta = s.load(path)
        kind = re.match(r'^w\d{3}-(ref|mixed|muse)-(draft\d|edit\d|memory|align)-\d+', path.name).group(2)
        role = re.sub(r'\d+$', '', kind)
        key = (role, WORKFLOWS.get(path.name.split('-')[1], {}).get({'draft':'draft','edit':'edit','memory':'memory','align':'align'}[role], '?'), meta.get('selector'))
        # Simpler key by workflow and role.
        wf = path.name.split('-')[1]
        key = (wf, role, meta.get('selector'))
        g = groups.setdefault(key, {'selector': meta.get('selector'), 'effort': meta.get('effort'), 'attempts': 0,
                                    'input': 0, 'cacheRead': 0, 'output': 0, 'seconds': 0.0})
        g['attempts'] += 1
        g['seconds'] += meta.get('seconds', 0)
        for u in meta.get('usage', []):
            g['input'] += u.get('input') or 0
            g['cacheRead'] += u.get('cacheRead') or 0
            g['output'] += u.get('output') or 0
    # Accepted count from accepted files.
    for key, g in groups.items():
        wf, role, selector = key
        pattern = {'draft':'draft*', 'edit':'edit*', 'memory':'memory', 'align':'align'}[role]
        g['accepted'] = len([p for p in PRIVATE.glob(f'w*-{wf}-{pattern}.accepted')])
    summary = {'wall_seconds': round(time.monotonic()-start, 2),
               'groups': [dict(workflow=wf, role=role, **g) for (wf, role, selector), g in sorted(groups.items())]}
    s.dump(PRIVATE/'summary.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
