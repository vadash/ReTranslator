"""Disposable continuity trial. Run python <path>/continuity.py tmp/continuity-seed.json [run directory].
Private UTF-8 seed: terms [chapter, Chinese, Russian], alias (Chinese), tails keyed by
chapter (Russian paragraphs), records [chapter, first, last, required forms, Russian].
Paragraph numbers start at 1 after the chapter heading. Keep seeds and results local.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
from secrets import SystemRandom
import subprocess
import sys
import tempfile
import time

import coverage
import trial

SPANS = [(20, 1, 5), (180, 12, 19), (208, 4, 11), (478, 1, 11)]
LIMIT = 600
ARMS = ['lexicon', 'recent', 'dialogue']
RULE = '''Справка относится к уже переведённым местам. Учитывай знакомые голоса, обращения и переклички реплик. Следуй изменениям в самом оригинале. Не подменяй прозвище именем и не раскрывай скрытых сведений. Не переноси в перевод события из справки.'''
REVIEW = '''Сопоставь три русских перевода четырёх отдельных отрывков. Читай в порядке {order}. Напиши отчёт по-русски. Буквы условны. Оцени каждый текст самостоятельно, затем сравни по каждому отрывку. Совпадающие места равноценны. Не додумывай события между отрывками.

{criteria}

В source.txt после оригиналов дана справка для сверки. Это выбранные места прежнего перевода, местами сокращённые. Они не входят в задание на перевод. Применяй справку только к указанному отрывку. Проверь отдельно для каждого варианта, где видна преемственность и где она нарушена. Укажи прямые свидетельства. Проверь написание и склонение имён и прозвищ, сохранение тайны личности, голос и отношения собеседников, вежливость, титул и переход к обращению по имени, отголоски давних реплик. Различай смену обращения и переход с «вы» на «ты». Воспоминание может воспроизводить прежнюю манеру речи. Различай дословный повтор и изменённую автором формулировку. Не требуй буквального совпадения, если перекличка узнаваема. Укажи, что проверить нельзя. Сначала зафиксируй впечатление от прозы, затем сверку, затем итог.'''


def context(seed, n, source, arm):
    terms = [f'{word} — {ru}' for pos, word, ru in seed['terms']
             if (pos < n or word == seed['alias']) and word in source]
    matches = [r for r in seed['records'] if r[0] < n and all(w in source for w in r[3])]
    excerpts = []
    tail = []

    def render():
        parts = ['\n'.join(terms)]
        parts.extend(f'Глава {r[0]}\n{r[4]}' for r in excerpts)
        if tail:
            parts.append('Конец предыдущей главы\n' + '\n'.join(tail))
        return '\n\n'.join(parts)

    if arm == 'dialogue':
        for record in reversed(matches):
            excerpts.insert(0, record)
            if len(render()) > LIMIT:
                excerpts.pop(0)
    if arm != 'lexicon':
        for line in reversed(seed['tails'][str(n-1)]):
            tail.insert(0, line)
            if len(render()) > LIMIT:
                tail.pop(0)
                break
    text = render()
    assert len(text) <= LIMIT
    return text, terms, excerpts, tail


def prepare(seed):
    book = Path('tmp/witch-cn-full.txt').read_text(encoding='gb18030')
    chapters = {int(n):[p.strip() for p in text.splitlines() if p.strip()]
                for n,text in re.findall(r'(?ms)^第(\d{4})章 (.*?)(?=^第\d{4}章 |\Z)', book)}
    sources, notes, prompts, costs = [], [], {}, []
    for i,(n,first,last) in enumerate(SPANS):
        lines = chapters[n][first:last+1]
        assert len(lines)==last-first+1
        source = '\n'.join(lines)
        sources.append(lines)
        for arm in ARMS:
            text, terms, records, tail = context(seed,n,source,arm)
            if n==20:
                assert seed['alias'] in text and not records
                assert all(ru not in text for pos,word,ru in seed['terms'] if pos>=n and word!=seed['alias'])
            assert all(r[0]<n for r in records)
            prompts[arm,i] = f'<glossary>\n{text}\n</glossary>\n<source>\n{source}\n</source>'
            costs.append(dict(chapter=n,arm=arm,history_chars=len(text),known=sum(p<n for p,_,_ in seed['terms']),
                              glossary_sent=len(terms),examples=[r[0] for r in records],tail_lines=len(tail)))
        note = [f'К отрывку {i+1} (глава {n})',*terms]
        for pos,start,end,_,ru in records:
            note.extend([f'Ранее, глава {pos}', *chapters[pos][start:end+1],ru])
        note.extend(['Конец предыдущей главы',*seed['tails'][str(n-1)]])
        notes.append('\n'.join(note))
    assert [c['examples'] for c in costs if c['arm']=='dialogue']==[[],[3,56],[56,141],[21,37]]
    trial.save(trial.private/'contexts.json',json.dumps(costs,indent=2))
    return sources, notes, prompts


def run(job):
    arm, i = job
    name = f'{arm}-{i+1}'
    path = trial.private/(name+'.txt')
    if not path.exists():
        draft = trial.worker(name,'translation',trial.SELECTOR,trial.BASE+'\n'+RULE+'\n\n'+trial.GUIDANCE,prompts[job])
        trial.save(path,draft)
    draft = path.read_text(encoding='utf-8')
    assert not re.search(r'\[C\d|</?(source|glossary)>',draft)
    lines = [l.strip() for l in draft.splitlines() if l.strip()]
    print('Draft ready',i+1,flush=True)
    for attempt in (1,2):
        try:
            coverage.check((f'check-{name}-{attempt}',i,lines))
            break
        except (AssertionError,KeyError,ValueError):
            if attempt==2:
                raise
            print('Retry coverage',i+1,flush=True)
    return job, '\n'.join(lines)


def bundle():
    folder = out/'review'
    folder.mkdir()
    key = dict(zip(('candidate_'+c for c in rng.sample('ABCDEFGHJLNPQRSTUVWXYZ',3)),ARMS))
    order = rng.sample(list(key),3)
    trial.save(trial.private/'key.json',json.dumps(key))
    def scenes(items):
        return '\n\n'.join(f'Отрывок {i}\n{text}' for i,text in enumerate(items,1))+'\n'
    trial.save(folder/'source.txt',scenes('\n'.join(s) for s in sources)+'\nСправка для сверки\n\n'+'\n\n'.join(notes))
    for label in order:
        trial.save(folder/(label+'.txt'),scenes(drafts[key[label],i] for i in range(len(sources))))
    trial.save(folder/'prompt.txt',REVIEW.format(order=', '.join(label+'.txt' for label in order),criteria=trial.JUDGE.split('\n\n',1)[1]))
    print(folder, sum(p.stat().st_size for p in folder.iterdir()),'bytes')


if __name__=='__main__':
    out = Path(sys.argv[2] if len(sys.argv)>2 else tempfile.mkdtemp(prefix='continuity-',dir='tmp')).resolve()
    trial.private = out/'private'
    trial.private.mkdir(exist_ok=True)
    print(out,flush=True)
    trial.overlay = trial.private/'overlay.yml'
    trial.save(trial.overlay,json.dumps(trial.SETTINGS))
    config = json.loads(subprocess.check_output([trial.OMP,'config','list','--json','--config',str(trial.overlay)],cwd=trial.private))
    for group,values in trial.SETTINGS.items():
        if isinstance(values,dict):
            for k,v in values.items():
                assert config[group+'.'+k]['value']==v
    sources,notes,prompts = prepare(json.loads(Path(sys.argv[1]).read_text(encoding='utf-8-sig')))
    coverage.passages = [dict(enumerate(s)) for s in sources]
    rng = SystemRandom()
    jobs = list(prompts)
    rng.shuffle(jobs)
    start = time.monotonic()
    with ThreadPoolExecutor(4) as pool:
        drafts = dict(pool.map(run,jobs))
    print('Worker wall seconds',round(time.monotonic()-start,2))
    bundle()
