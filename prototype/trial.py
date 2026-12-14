"""Disposable. From the fixture repo run python <path>/trial.py tmp/guidance-aliases.json.
Supply a private JSON object mapping source forms to Russian spellings. Keep tmp local.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
from secrets import SystemRandom
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
SOURCE = Path('tmp/witch-cn-chapters-0001-0003.txt')
SPANS = [(1, 2, 10), (1, 34, 37), (2, 58, 68)]
SELECTOR = 'opencode-go/deepseek-v4.1-flash'
OMP = shutil.which('omp')
SETTINGS = {
    'retry': {'enabled': False, 'modelFallback': False, 'usageAwareFallback': False},
    'contextPromotion': {'enabled': False}, 'advisor': {'enabled': False},
    'features': {'unexpectedStopDetection': 'none'}, 'secrets': {'enabled': 'off'},
    'compaction': {'enabled': False}, 'autolearn': {'autoContinue': False},
    'disabledProviders': ['ollama', 'claude-plugins', 'codex', 'claude'],
}
BASE = '''Переведи художественный отрывок с китайского на естественный литературный русский. Передай смысл, все детали, образы, голос автора и персонажей, тон, неоднозначность и намеренные повторы. Сохрани силу грубых выражений. Не добавляй сведений, пояснений или оценок от себя. Идиомы передавай по смыслу. Можно перестраивать предложения без потерь.
Оформляй прямую речь по правилам русской пунктуации. В диалоге ставь длинное тире, для цитат используй «ёлочки» и вложенные „лапки“. Пиши ё последовательно. Выбирай обращения, титулы, ты и вы по отношениям, положению и речи персонажей. Соблюдай словарь с учётом склонения. Для китайских имён используй систему Палладия, для западных имён в фэнтези восстанавливай правдоподобное звучание.
Переводи только содержимое <source>. На каждый исходный абзац выведи одну строку с его исходной меткой в начале, в том же порядке. Верни только перевод с метками без заголовков, разметки и комментариев.'''
GUIDANCE = '''Проверь про себя, как фраза звучит по-русски. Освободи её от калек и канцелярита, если они чужды говорящему. В обычной речи «он кивнул» звучит естественнее, чем «он произвёл кивок», а в указе «настоящим повелеваю» уместно. Сохраняй ритм и нарочитые шероховатости. Испуганное «Я… я не знаю» не приглаживай до «Не знаю». Следи за интонацией реплик и дистанцией между собеседниками. Не меняй имя на «юношу» ради разнообразия и не объясняй намёк за автора.'''
JUDGE = '''Сопоставь два русских перевода трёх отдельных отрывков. Сначала прочти {first}, затем {second}. Напиши отчёт по-русски. Буквы условны. Оцени каждый текст самостоятельно, затем сравни их по каждому отрывку. Совпадающие фрагменты считай равноценными. Не додумывай события между отрывками.

Сначала оцени русскую прозу без опоры на оригинал. Насколько естественны синтаксис, ритм и диалог? Как звучат рассказчик и разные персонажи? Убедительны ли обращения, переходы между регистрами и повторы? Где прерывается погружение? Приведи точные цитаты удачных и слабых мест, укажи букву и отрывок. Сама по себе буквальность, длина или красочность преимущества не даёт.

Затем независимо сверь каждый вариант с source.txt. Проверь детали, пропуски, домыслы, объяснения от переводчика, смену говорящего, неоднозначность, повторы, образы, термины и связность. Укажи китайскую цитату, её смысл по-русски, соответствующую русскую цитату или место пропуска, суть расхождения и его последствия. Если чтение спорно, укажи альтернативу. Допустимую перестройку фразы и личный вкус отдели от фактической ошибки.

Критическая ошибка меняет смысл на противоположный, добавляет событие, теряет сцену или преждевременно раскрывает личность. Крупная ошибка меняет мотивацию, говорящего, существенную деталь или систематически искажает голос. Мелкая ошибка затрагивает отдельную формулировку, точность или пунктуацию. Обоснуй тяжесть каждого замечания примерами. В конце дай аргументированное попарное сравнение, общий порядок с возможностью ничьей, степень уверенности и причины, по которым даже лучший вариант может оказаться непригодным. Обойдись без баллов.'''


def save(path, value):
    path.write_text(value, encoding='utf-8', newline='\n')


def read_passages():
    lines = SOURCE.read_text(encoding='utf-8-sig').splitlines()
    passages = []
    for chapter, start, end in SPANS:
        heading = next(i for i, line in enumerate(lines, 1) if line.startswith(f'第{chapter:04}章'))
        passages.append({f'[C{chapter:04}_P{i-heading:03}]': lines[i-1].strip() for i in range(start, end+1)})
    return passages


def translate(job):
    r, arm, scene = job
    passage = passages[scene]
    source = '\n'.join(f'{tag} {text}' for tag, text in passage.items())
    glossary = '\n'.join(f'{cn} — {ru}' for cn, ru in aliases.items() if cn in source)
    prompt = f'<glossary>\n{glossary}\n</glossary>\n<source>\n{source}\n</source>'
    assert source.strip() and all(passage.values())
    row = dict(role='translation', selector=SELECTOR, effort='high', pair=r, scene=scene+1, arm=arm)
    with tempfile.TemporaryDirectory() as cwd:
        system = Path(cwd, 'system.txt')
        save(system, BASE + ('\n\n' + GUIDANCE if arm == 'compact' else ''))
        args = [OMP, '-p', '--mode', 'json', '--model', SELECTOR, '--thinking', 'high',
                '--no-tools', '--no-session', '--no-rules', '--no-context-files', '--no-skills',
                '--no-title', '--no-prewalk', '--offline', '--no-extensions', '--cwd', cwd,
                '--config', str(overlay), '--system-prompt', str(system),
                '--append-system-prompt', '', '--max-time', '240']
        start = time.monotonic()
        run = subprocess.run(args, cwd=cwd, input=prompt.encode(), capture_output=True, timeout=260)
        row.update(seconds=round(time.monotonic()-start, 2), exit=run.returncode)
    events = [json.loads(line) for line in run.stdout.split(b'\n') if line.strip()]
    types = [e['type'] for e in events]
    messages = [e['message'] for e in events if e['type']=='message_end' and e['message']['role']=='assistant']
    row.update(served=[m['provider']+'/'+m['model'] for m in messages], stops=[m.get('stopReason') for m in messages],
               terminal=[e.get('isTerminal') for e in events if e['type']=='agent_end'],
               changes=[t for t in types if 'fallback' in t or 'retry' in t or 'model_change' in t],
               usage=[{k:m.get('usage', {}).get(k) for k in ('input','output','cacheRead','cacheWrite','totalTokens')} for m in messages])
    if row['changes'] or any(s != SELECTOR for s in row['served']):
        raise RuntimeError('Unexpected worker identity or retry event')
    good = (run.returncode==0 and row['terminal']==[True] and types.count('agent_start')==1
            and row['stops']==['stop'] and not any(t.startswith('tool_execution') for t in types))
    text = ''.join(p['text'] for p in messages[0]['content'] if p['type']=='text').strip() if good else ''
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    good = (good and re.findall(r'\[C\d+_P\d+\]', text)==list(passage) and len(lines)==len(passage)
            and all(line.startswith(tag) and re.search('[а-яё]', line[len(tag):], re.I) for tag,line in zip(passage,lines)))
    row['accepted'] = bool(good)
    name = f'{r}-{arm}-{scene+1}'
    save(private/(name+'.json'), json.dumps(row))
    if not good:
        save(private/(name+'.txt'), text)
        raise RuntimeError(f'Completion or coverage failed in pair {r}, scene {scene+1}')
    clean = [line[len(tag):].strip() for tag,line in zip(passage, lines)]
    save(private/(name+'.txt'), '\n'.join(clean))
    print(f'Accepted pair {r}, scene {scene+1}', flush=True)
    return job, clean


def bundle(folder, scenes):
    folder.mkdir()
    for key, extracts in scenes.items():
        content = '\n\n'.join(f'Отрывок {i}\n'+ '\n'.join(lines) for i, lines in enumerate(extracts, 1))
        save(folder/(key+'.txt'), content+'\n')
    first, second = list(scenes)[1:]
    save(folder/'prompt.txt', JUDGE.format(first=first+'.txt', second=second+'.txt'))
    return sum(p.stat().st_size for p in folder.iterdir())


if __name__ == '__main__':
    passages = read_passages()
    aliases = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8-sig'))
    out = Path(tempfile.mkdtemp(prefix='blind-', dir='tmp')).resolve()
    private = out/'private'
    private.mkdir()
    print(out, flush=True)
    overlay = private/'overlay.yml'
    save(overlay, json.dumps(SETTINGS))
    config = json.loads(subprocess.check_output([OMP, 'config', 'list', '--json', '--config', str(overlay)], cwd=private))
    for group, values in SETTINGS.items():
        if isinstance(values, dict):
            for k,v in values.items():
                assert config[group+'.'+k]['value']==v
    rng = SystemRandom()
    arms = ['ordinary', 'compact']
    jobs = [(r, arm, i) for r in (1, 2) for arm in arms for i in range(3)]
    rng.shuffle(jobs)
    start = time.monotonic()
    with ThreadPoolExecutor(3) as pool:
        drafts = dict(pool.map(translate, jobs))
    print('Worker wall seconds', round(time.monotonic()-start, 2))
    labels = rng.sample('ABCDEFGHJKLMNPQRSTUVWXYZ', 4)
    key, reviews = {}, []
    for r in (1, 2):
        pair = f'pair-{r}'
        key[pair] = {'candidate_'+labels.pop():arm for arm in arms}
        scenes = {'source':[list(p.values()) for p in passages]}
        for label in rng.sample(list(key[pair]), 2):
            scenes[label] = [drafts[r,key[pair][label],i] for i in range(3)]
        print(pair, bundle(out/pair, scenes), 'bytes')
        reviews.append(scenes)
    save(private/'key.json', json.dumps(key))
    template = (HERE/'reader.html').read_text(encoding='utf-8')
    save(out/'read.html', template.replace('/*BUNDLES*/[]', json.dumps(reviews, ensure_ascii=False).replace('<','\\u003c')))
