"""Disposable plain-text replay. From the fixture checkout run python tmp/continuity-checks-prototype/prototype/checks.py.
Needs the private workflow, finals and continuity fixtures and the worker from the workflow prototype (8a0f1be).
Results are cached locally. No translation, memory or branch receives any edits from the checker.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path('tmp/workflow-prototype/prototype').resolve()))
import trial

out = Path('tmp/continuity-checks-trial').resolve()
trial.private = out/'private'
trial.private.mkdir(parents=True, exist_ok=True)
trial.overlay = trial.private/'overlay.yml'
trial.save(trial.overlay, json.dumps(trial.SETTINGS))
config = json.loads(subprocess.check_output([trial.OMP, 'config', 'list', '--json', '--config', str(trial.overlay)], cwd=trial.private))
for group, values in trial.SETTINGS.items():
    if isinstance(values, dict):
        for k, v in values.items():
            assert config[group+'.'+k]['value'] == v


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def workflow(name):
    return load(Path('tmp/workflow-trial/private', name))


def finals(name):
    return load(Path('tmp/finals-trial/private', name))


book = Path('tmp/witch-cn-full.txt').read_text(encoding='gb18030')
chapters = {int(n): [p.strip() for p in text.splitlines() if p.strip()]
            for n, text in re.findall(r'(?ms)^第(\d{4})章 (.*?)(?=^第\d{4}章 |\Z)', book)
            if int(n) in {1, 21, 56, 83, 180, 209, 210, 248, 478, 542, 613, 885}}


def discover(paras, mode):
    known, seen, links = set(), {}, []
    pattern = r'([\u4e00-\u9fff]{2})王国'
    if mode == 'scan':
        known.update(re.findall(pattern, '\n'.join(paras)))
    for i, p in enumerate(paras, 1):
        new = set(re.findall(pattern, p)) - known
        if mode == 'backlink':
            for stem in new:
                first = next((j for j in range(1, i) if stem in paras[j-1]), None)
                if first:
                    seen[stem] = first
        known.update(new)
        for stem in sorted(known):
            if (stem+'王国' if mode == 'exact' else stem) in p:
                if stem in seen:
                    links.append((stem, seen[stem], i))
                else:
                    seen[stem] = i
    return links


modes = ('exact', 'incremental', 'backlink', 'scan')
places = {1: [20, 22, 34, 37, 39], 83: [1, 7, 19, 26], 248: [8, 42]}
trace = []
for n, offsets in places.items():
    paras = chapters[n][1:]
    for mode in modes:
        start = time.perf_counter()
        for _ in range(100):
            links = discover(paras, mode)
        micros = (time.perf_counter()-start)*10000
        trace.append(f'{n} {mode} {micros:.1f} µs per chapter  {links}')
        print(trace[-1], flush=True)
trial.save(out/'discovery.txt', '\n'.join(trace))


def call(name, role, instructions, prompt):
    dest = trial.private/(name+'.txt')
    if dest.exists():
        assert (trial.private/(name+'.input')).read_text(encoding='utf8') == instructions+'\n'+prompt
        return dest.read_text(encoding='utf8')
    trial.save(trial.private/(name+'.input'), instructions+'\n'+prompt)
    selector = trial.SELECTOR if role == 'draft' else 'opencode-go/hy4-flash'
    for attempt in (1, 2):
        try:
            text = trial.worker(f'{name}-{attempt}', role, selector, instructions, prompt)
            trial.save(dest, text)
            print(name, 'complete', flush=True)
            return text
        except AssertionError:
            if attempt == 2:
                raise


def source(n, offsets):
    return '\n'.join(chapters[n][i] for i in offsets)


def fresh(n, offsets):
    prompt = '<source>\n'+source(n, offsets)+'\n</source>'
    return call(f'draft-{n}-{offsets[0]}', 'draft', trial.BASE+'\n'+trial.GUIDANCE, prompt)


check = '''Сверь только преемственность русского текста по оригиналу и приложенной справке. Сопоставь обозначения одного места, имена даже при паузе внутри слова, устойчивые термины и обращения конкретного говорящего к конкретному собеседнику. Отдельно проверяй титул, имя и ты/вы. Различай двух и более адресатов, разных говорящих, допустимое склонение, смену обращения по просьбе и разные понятия. Не додумывай события в пропусках. Не редактируй текст. На каждое расхождение дай одну короткую строку по-русски с двумя точными цитатами и причиной. При нехватке данных пометь сомнение. При отсутствии расхождений ответь только «Нет расхождений».'''


def review(name, prior, cn, ru):
    prompt = f'Справка\n{prior}\n\nОригинал\n{cn}\n\nПеревод\n{ru}'
    result = call(name, 'continuity', check, prompt)
    trial.save(out/(name+'.txt'), prompt+'\n\nПроверка\n'+result+'\n')
    return name, result


def replay():
    assert not workflow('1-history.json')['block']
    rows = workflow('1-revision-check.accepted')['rows']
    lines = workflow('1-revision.accepted')
    selected = [lines[t-1] for j in places[1] for t in rows[j]['target']]
    yield 'kingdom', '', source(1, places[1]), '\n'.join(selected)
    history = workflow('478-history.json')
    prior = next(r[4] for r in history['records'] if r[0] == 21 and 'ты' in r[4])
    directed = []

    def compare(label, before, after):
        def register(text):
            forms = set(re.findall(r'\b(?:ты|тебе|тебя|тобой|вы|вам|вас|вами)\b', text.lower()))
            return {'ты' if w.startswith('т') else 'вы' for w in forms}
        a, b = register(before), register(after)
        verdict = 'unclear' if len(a) != 1 or len(b) != 1 else 'review' if a != b else 'same'
        directed.append(f'{label}   {verdict}\n{before}\n{after}\n')
        print(label, verdict, flush=True)

    seed = load(Path('tmp/continuity-seed.json'))
    name = next(ru for pos, cn, ru in seed['terms'] if pos < 478 and cn == chapters[478][4].strip('“。”').replace('…', ''))
    assert name in history['block'] and all(r[0] < 478 for r in history['records'])
    def spelling(line):
        joined = re.sub(r'(?<=[а-яё])\s*(?:…+|\.{3})\s*(?=[а-яё])', '', line, flags=re.I)
        return bool(re.search(r'\b'+re.escape(name)+r'\b', joined, re.I))

    for arm in ('revision', 'targeted'):
        lines = workflow(f'478-{arm}.accepted')[:4]
        compare(f'478 {arm} Anna → Roland', prior.splitlines()[0], lines[1])
        print(arm, 'name across the pause matches:', spelling(lines[3]), flush=True)
        yield 'return-'+arm, history['block'], source(478, range(1, 5)), '\n'.join(lines)
        if arm == 'targeted':
            # Local positive control derived from the earlier glossary, never the chapter 478 seed.
            pieces = re.split(r'(…+|\.{3})', lines[3])
            left = re.search(r'[А-Яа-яёЁ]+$', pieces[0])[0]
            assert name.startswith(left)
            for spacing in ('', ' '):
                control = pieces[0]+pieces[1]+spacing+name[len(left):]+'.'
                assert spelling(control)
                yield 'pause-'+('space' if spacing else 'joined'), history['block'], source(478, range(1, 5)), '\n'.join(lines[:3]+[control])
    for arm, last, idx in [('revision', 41, 15), ('direct', 42, 13)]:
        old = sum(finals(f'209-{arm}-final.json'), [])
        current = sum(finals(f'210-{arm}-final.json'), [])
        history = finals(f'210-{arm}-history.json')['block']
        assert old[last] not in history and old[last-14] in history
        compare(f'210 {arm} May → Carter', old[last], current[4])
        compare(f'210 {arm} Carter → May', old[last-15], current[idx+1])
        yield f'pair-{arm}', 'Глава 209, Мэй → Картер\n'+old[last], source(210, [3]), 'Мэй → Картер\n'+'\n'.join(current[3:5])
        cn = source(210, [1, 2, 3, 4, 11, 12])
        ru = '\n'.join(current[1:6]+current[idx:idx+2])
        for kind, context in [('selected', history), ('directed', history+'\nГлава 209, Мэй → Картер\n'+old[last])]:
            yield f'boundary-{arm}-{kind}', context, cn, ru
    trial.save(out/'pairs.txt', '\n'.join(directed))
    other = seed['records'][0]
    assert other[0] < 21
    yield 'unrelated', 'Глава 3, Баров → Роланд\n'+other[4], source(21, [24, 25]), prior
    yield 'attributed', 'Глава 3, Баров → Роланд\n'+other[4], source(21, [24, 25]), 'Анна → Роланд\n'+prior
    material = sum(finals('613-revision-final.json'), [])
    yield 'terms', '', source(613, [10, 12, 19, 22, 25, 27, 29, 30, 35, 44]), '\n'.join(material[i] for i in [13, 17, 26, 32, 36, 38, 40, 41, 47, 57])
    forms = workflow('56-seed.accepted')['dialogue'][0]['forms']
    match = [w in source(180, range(12, 20)) for w in forms]
    assert any(match) and not all(match) and all(r[0] != 56 for r in workflow('180-history.json')['records'])
    print('Earlier dialogue excluded by all-forms filter', match, flush=True)


with ThreadPoolExecutor(3) as pool:
    spans = {83: [[1], [7], [19], [26]], 248: [[8], [42]], 542: [list(range(1, 9))], 885: [list(range(33, 39))]}
    drafts = {n: [pool.submit(fresh, n, part) for part in parts] for n, parts in spans.items()}
    checks = [pool.submit(review, *case) for case in replay()]
    for n, parts in spans.items():
        ru = '\n'.join(job.result() for job in drafts[n])
        checks.append(pool.submit(review, f'fresh-{n}', '', source(n, sum(parts, [])), ru))
    results = [job.result() for job in checks]

trial.save(out/'review.txt', '\n\n'.join(name+'\n'+result for name, result in results))
for name, result in results:
    print(name, result)
for role in ('draft', 'continuity'):
    rows = [row for row in map(load, trial.private.glob('*.json')) if row['role'] == role]
    print(role, len(rows), 'calls', sum(len(r['errors']) for r in rows), 'errors', round(sum(r['seconds'] for r in rows), 2), 'summed seconds',
          {k:sum(u[k] or 0 for r in rows for u in r['usage']) for k in ('input', 'cacheRead', 'output')})
