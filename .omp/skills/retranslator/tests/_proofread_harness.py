import json
import sqlite3
import subprocess
from contextlib import closing
from xml.etree import ElementTree

from retranslator import store
from retranslator.omp_client import OmpClient

LENGTH = object()


def structured_stream(data):
    message = {
        "role": "assistant",
        "provider": "opencode-go",
        "model": "deepseek-v4.1-flash",
        "stopReason": "toolUse",
        "content": [{"type": "text", "text": ""}],
        "usage": {"output": 17},
    }
    events = [
        {"type": "message_end", "message": message},
        {
            "type": "tool_execution_end",
            "toolName": "yield",
            "isError": False,
            "result": {
                "details": {
                    "status": "success",
                    "type": "result",
                    "data": data,
                    "schemaOverridden": False,
                }
            },
        },
        {"type": "agent_end", "isTerminal": True},
    ]
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode("utf-8")


def stream(
    text,
    *,
    data=None,
    wrong_identity=False,
    provider="opencode-go",
    model="deepseek-v4.1-flash",
    stop_reason=None,
    output_tokens=12,
):
    message = {
        "role": "assistant",
        "provider": "wrong" if wrong_identity else provider,
        "model": model,
        "stopReason": stop_reason or ("toolUse" if data is not None else "stop"),
        "content": [{"type": "text", "text": text}],
    }
    if output_tokens is not None:
        message["usage"] = {"output": output_tokens}
    events = [{"type": "message_end", "message": message}]
    if data is not None:
        events.append(
            {
                "type": "tool_execution_end",
                "toolName": "yield",
                "isError": False,
                "result": {"details": {"status": "success", "data": data}},
            }
        )
    events.append({"type": "agent_end", "isTerminal": True})
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode()


def empty_memory(**overrides):
    data = {
        "terms": [],
        "aliases": [],
        "character_facts": [],
        "dialogue_records": [],
        "chapter_entities": [],
        "summary_l0": "",
    }
    data.update(overrides)
    return data


def write_book(tmp_path, chapters, *, name="novel.txt"):
    if isinstance(chapters, tuple) and chapters and isinstance(chapters[0], str):
        chapters = (chapters,)
    book = tmp_path / name
    book.write_text(
        "\n\n".join(
            f"Chapter {number}\n\n" + "\n\n".join(paragraphs)
            for number, paragraphs in enumerate(chapters, 1)
        ),
        encoding="utf-8",
    )
    return book


def read_row(paths, table, where="", params=()):
    with closing(store.open_readonly(paths.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(f"SELECT * FROM {table} {where}", params).fetchone()


def query_rows(paths, sql, params=()):
    with closing(store.open_readonly(paths.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()


def execute(paths, sql, params=()):
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(sql, params)


def install_worker(monkeypatch, worker):
    import retranslator.runner as runner_module

    real_client = OmpClient

    def factory(*args, **kwargs):
        kwargs.setdefault("subprocess_runner", worker)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(runner_module, "OmpClient", factory)


class FakeWorker:
    output_tokens = 12

    def __init__(self, *, wrong_identity_kinds=()):
        self.wrong_identity_kinds = set(wrong_identity_kinds)
        self.models = []
        self.draft_models = []
        self.proofread_models = []
        self.alignment_models = []
        self.memory_models = []
        self.focused_review_models = []
        self.repair_models = []
        self.draft_roots = []
        self.proofread_roots = []
        self.alignment_roots = []
        self.memory_roots = []
        self.focused_review_roots = []
        self.repair_roots = []

    def _before_call(self, argv):
        pass

    def _after_proofread(self, root):
        pass

    def _record(self, kind, root, model_selector):
        self.models.append(model_selector)
        if kind == "memory":
            self.memory_models.append(model_selector)
            self.memory_roots.append(root)
        elif kind == "alignment":
            self.alignment_models.append(model_selector)
            self.alignment_roots.append(root)
        elif kind == "proofread":
            self.proofread_models.append(model_selector)
            self.proofread_roots.append(root)
        elif kind == "focused_review":
            self.focused_review_models.append(model_selector)
            self.focused_review_roots.append(root)
        elif kind == "repair":
            self.repair_models.append(model_selector)
            self.repair_roots.append(root)
        else:
            self.draft_models.append(model_selector)
            self.draft_roots.append(root)

    def __call__(self, argv, **kwargs):
        self._before_call(argv)
        root = ElementTree.fromstring(kwargs["input"])
        model_selector = argv[argv.index("--model") + 1]
        provider, _, model_part = model_selector.partition("/")
        model_name = model_part.split(":", 1)[0]
        if "--output-schema" in argv:
            if root.tag == "memory_request":
                kind = "memory"
            elif root.tag == "focused_review_request":
                kind = "focused_review"
            elif root.tag == "repair_request":
                kind = "repair"
            else:
                kind = "alignment"
        elif root.tag == "proofreading_request":
            kind = "proofread"
        else:
            kind = "draft"
        self._record(kind, root, model_selector)
        if kind == "proofread":
            self._after_proofread(root)
        return subprocess.CompletedProcess(
            argv,
            0,
            self._output_for(kind, root, provider, model_name),
            b"",
        )

    @staticmethod
    def _alignment_data(root, missing_source_quotes=()):
        source = root.findall("./source_paragraphs/paragraph")
        target = root.findall("./target_paragraphs/paragraph")
        rows = [
            {"source_seq": index, "target_seqs": [min(index, len(target))]}
            for index in range(1, len(source) + 1)
        ]
        return {"alignments": rows, "missing_source_quotes": list(missing_source_quotes)}

    def _memory_data(self, root):
        raise NotImplementedError

    def _focused_review_data(self, root):
        return {"decisions": []}

    def _repair_data(self, root):
        return {
            "action": "KEEP",
            "reason": "Already correct",
            "replacement_paragraphs": [],
            "alters_memory": False,
        }

    def _proofread_action(self, root):
        raise NotImplementedError

    def _draft_text(self, root):
        raise NotImplementedError

    @staticmethod
    def _default_proofread_text(root):
        paragraphs = [
            node.text or "" for node in root.findall("./draft_chapter/target_draft/paragraph")
        ]
        heading = root.find("./draft_chapter/draft_heading")
        if heading is not None and (heading.text or "").strip():
            paragraphs.insert(0, heading.text)
        return "\n\n".join(paragraphs)

    def _output_for(self, kind, root, provider, model_name):
        wrong = kind in self.wrong_identity_kinds
        if kind == "alignment":
            return stream(
                "",
                data=self._alignment_data(root),
                wrong_identity=wrong,
                provider=provider,
                model=model_name,
                output_tokens=self.output_tokens,
            )
        if kind == "memory":
            return stream(
                "",
                data=self._memory_data(root),
                wrong_identity=wrong,
                provider=provider,
                model=model_name,
                output_tokens=self.output_tokens,
            )
        if kind == "focused_review":
            return stream(
                "",
                data=self._focused_review_data(root),
                wrong_identity=wrong,
                provider=provider,
                model=model_name,
                output_tokens=self.output_tokens,
            )
        if kind == "repair":
            return stream(
                "",
                data=self._repair_data(root),
                wrong_identity=wrong,
                provider=provider,
                model=model_name,
                output_tokens=self.output_tokens,
            )
        if kind == "proofread":
            action = self._proofread_action(root)
            if action is LENGTH:
                return stream(
                    "",
                    wrong_identity=wrong,
                    provider=provider,
                    model=model_name,
                    stop_reason="length",
                    output_tokens=self.output_tokens,
                )
            if action is None:
                text = self._default_proofread_text(root)
            elif isinstance(action, (list, tuple)):
                text = "\n\n".join(action)
            else:
                text = str(action)
            return stream(
                text,
                wrong_identity=wrong,
                provider=provider,
                model=model_name,
                output_tokens=self.output_tokens,
            )
        return stream(
            self._draft_text(root),
            wrong_identity=wrong,
            provider=provider,
            model=model_name,
            output_tokens=self.output_tokens,
        )
