import codecs
import hashlib
import json
from contextlib import closing
from pathlib import Path
from typing import Literal

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from retranslator.constants import SECTION_KINDS
from retranslator.store import open_readonly

_SURROGATE_CATEGORIES: tuple[Literal["Cs"], ...] = ("Cs",)


@pytest.mark.parametrize(
    ("encoding", "text"),
    [
        ("utf-8-sig", "Глава 1\n你好, world."),
        ("utf-16", "Глава 1\n你好, world."),
        ("utf-8", "Глава 1\n你好, world."),
        ("gb18030", "第一章 启程\n𠮷看见𠀀，价格是€。"),
        ("cp1251", "Глава первая. Это была история о том, как он вернулся домой."),
        ("koi8-r", "Глава первая. Это была история о том, как он вернулся домой."),
        ("cp866", "Глава первая. Это была история о том, как он вернулся домой."),
    ],
)
def test_encoding_preserves_known_text_without_statistical_fallback(encoding, text):
    from retranslator.prepare import probe_encoding

    raw = text.encode(encoding)
    if encoding == "gb18030":
        with pytest.raises(UnicodeDecodeError):
            raw.decode("gbk")
    result = probe_encoding(raw)
    assert (result.encoding, result.text, result.charset_normalizer_used) == (encoding, text, False)
    assert result.margin > 0
    report = json.loads(result.to_report_json())
    assert report["encoding"] == encoding
    assert report["candidates"]
    assert report["manual_override"] is False


@pytest.mark.parametrize(
    "bom,encoding", [(codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be")]
)
def test_utf16_both_byte_orders(bom, encoding):
    from retranslator.prepare import probe_encoding

    text = "第一章\nГлава первая"
    result = probe_encoding(bom + text.encode(encoding))
    assert (result.encoding, result.text, result.charset_normalizer_used) == ("utf-16", text, False)


@pytest.mark.parametrize("encoding", ["cp1251", "cp866", "koi8-r"])
@pytest.mark.parametrize(
    "text",
    [
        "Надменный помещик Чичиков прибыл в губернский город, чтобы скупать души умерших крестьян.",
        "Она взяла книгу, села у окна и начала читать. Никто не знал, что произойдёт дальше.",
    ],
)
def test_ordinary_russian_prose_keeps_its_encoding(encoding, text):
    from retranslator.prepare import probe_encoding

    result = probe_encoding(text.encode(encoding))
    assert (result.encoding, result.text, result.charset_normalizer_used) == (encoding, text, False)


def test_cp1251_wins_even_when_gb18030_strict_decode_succeeds():
    from retranslator.prepare import probe_encoding

    text = "была зима"
    raw = text.encode("cp1251")
    raw.decode("gb18030")
    result = probe_encoding(raw)
    assert (result.encoding, result.text, result.charset_normalizer_used) == ("cp1251", text, False)
    assert result.margin > 0


def test_ambiguous_legacy_bytes_use_statistical_tie_breaker():
    from retranslator.prepare import probe_encoding

    result = probe_encoding(b"\xb0")
    assert result.charset_normalizer_used is True
    assert result.margin == 0
    assert result.text == b"\xb0".decode(result.encoding)


def test_manual_encoding_is_strict_and_reported():
    from retranslator.prepare import probe_encoding

    result = probe_encoding("Глава".encode("cp1251"), manual_encoding="cp1251")
    assert (result.encoding, result.text, result.manual_override) == ("cp1251", "Глава", True)
    assert result.charset_normalizer_used is False
    with pytest.raises(LookupError):
        probe_encoding(b"story", manual_encoding="not-a-codec")
    with pytest.raises(UnicodeDecodeError):
        probe_encoding(b"\xff", manual_encoding="utf-8")


def test_multivolume_headings_have_book_local_identity():
    from retranslator.prepare import clean_and_split

    result = clean_and_split(
        "第一卷 启程\n第一章 序幕\n天亮了。\n第二章 出发\n他出门。\n"
        "第二卷 远行\n第一章 归来\n他回家。"
    )
    assert [
        (chapter.chapter_num, chapter.volume_heading, chapter.original_heading)
        for chapter in result.chapters
    ] == [
        (1, "第一卷 启程", "第一章 序幕"),
        (2, "第一卷 启程", "第二章 出发"),
        (3, "第二卷 远行", "第一章 归来"),
    ]
    assert [chapter.paragraphs[0].text for chapter in result.chapters] == [
        "天亮了。",
        "他出门。",
        "他回家。",
    ]


def test_cleanup_removes_front_matter_and_noise_but_preserves_story():
    from retranslator.prepare import clean_and_split

    result = clean_and_split(
        "内容简介\n这是宣传介绍。\n目录\n第一章 出发\n第二章 回家\n"
        "第一章 出发\n亲爱的朋友，\n请读我的信。\n你的朋友\n\n"
        "请收藏本站，最新章节！\n上一章 下一章 返回目录\nhttps://spam.example/book\n"
        "本书由某站整理\nPS: 请投票。\n继续推广。\n\n"
        "他想，这就是命运吧。\n[Note: possibly narrator]\n***\n"
        "第二章 回家\n他回家了。\n译者注：这是评论。\n\n故事继续。",
        auto=True,
    )
    assert [chapter.original_heading for chapter in result.chapters] == [
        "第一章 出发",
        "第二章 回家",
    ]
    assert [paragraph.text for chapter in result.chapters for paragraph in chapter.paragraphs] == [
        "亲爱的朋友，",
        "请读我的信。",
        "你的朋友",
        "他想，这就是命运吧。",
        "[Note: possibly narrator]",
        "***",
        "他回家了。",
        "故事继续。",
    ]
    assert {item.category for item in result.excluded} >= {
        "synopsis",
        "toc",
        "advertisement",
        "navigation",
        "download",
        "commentary",
    }
    assert result.retained_ambiguous[0].chapter_num == 1
    assert result.retained_ambiguous[0].para_seq == 5
    assert result.retained_ambiguous[0].retained is True
    assert result.chapters[0].paragraphs[-1].is_scene_break is True


def test_title_and_author_do_not_block_synopsis_and_toc_cleanup():
    from retranslator.prepare import clean_and_split

    result = clean_and_split(
        "远行\n作者：某某\n类型：冒险\n内容简介\n这是宣传介绍。\n目录\n"
        "第一章 出发\n第二章 回家\n第一章 出发\n他出门了。\n第二章 回家\n他回家了。"
    )
    assert [
        (chapter.original_heading, [p.text for p in chapter.paragraphs])
        for chapter in result.chapters
    ] == [
        ("第一章 出发", ["他出门了。"]),
        ("第二章 回家", ["他回家了。"]),
    ]
    assert {item.category for item in result.excluded} >= {"front_matter", "synopsis", "toc"}


@pytest.mark.parametrize(
    "preamble,heading,volume",
    [
        ("远行\n作者：某某", "第一章 出发", None),
        ("Title\nAuthor: Someone", "Chapter 1", None),
        ("Title: The Journey\nAuthor: Someone", "Chapter 1", None),
        ("Title\nAuthor: Someone", "Chapter 1", "Volume 1"),
        (
            "书名：远行\n类型：冒险\n分类：奇幻\n标签：远行\n状态：完结\n字数：10000",
            "第一章 出发",
            None,
        ),
        ("Title: The Journey\nGenre: Adventure\nStatus: Complete", "Chapter 1", None),
        ("Название: Путь\nАвтор: Кто-то\nЖанр: Приключения", "Глава 1", None),
        ("Название: «Путь»\nАвтор: Кто-то", "Глава 1", None),
        ('Title: "The Journey"\nAuthor: Someone', "Chapter 1", None),
        ("Title: Who Are You?\nAuthor: Someone", "Chapter 1", None),
    ],
)
def test_metadata_preamble_before_first_heading_is_excluded(preamble, heading, volume):
    from retranslator.prepare import clean_and_split

    source_heading = f"{volume}\n{heading}" if volume else heading
    result = clean_and_split(f"{preamble}\n{source_heading}\nThe story begins.")

    assert [
        (
            chapter.chapter_num,
            chapter.original_heading,
            chapter.volume_heading,
            [p.text for p in chapter.paragraphs],
        )
        for chapter in result.chapters
    ] == [
        (1, heading, volume, ["The story begins."]),
    ]
    assert [(item.category, item.line_start, item.line_end) for item in result.excluded] == [
        ("front_matter", 1, len(preamble.splitlines()))
    ]


@pytest.mark.parametrize(
    "preamble",
    [
        "He woke before dawn.\nThe streets were quiet.",
        "“Come home,” she said.",
        "Author: Someone\nHe woke before dawn.",
        "“Come home,” she said.\nAuthor: Someone",
        (
            "The road stretched into the distance, past the empty fields and the old watchtower, "
            "where he had promised to return before winter covered every trace of his journey.\n"
            "Author: Someone"
        ),
        "Title\nAuthor: Someone\n“Come home,” she said.",
    ],
)
@pytest.mark.parametrize("volume", [None, "Volume 1"])
def test_unheaded_narrative_before_first_heading_is_preserved(preamble, volume):
    from retranslator.prepare import clean_and_split

    source_heading = f"{volume}\nChapter 1" if volume else "Chapter 1"
    result = clean_and_split(f"{preamble}\n{source_heading}\nThe story continues.")

    assert [
        (chapter.chapter_num, chapter.original_heading, [p.text for p in chapter.paragraphs])
        for chapter in result.chapters
    ] == [
        (1, "", preamble.splitlines()),
        (2, "Chapter 1", ["The story continues."]),
    ]
    assert result.excluded == ()


@pytest.mark.parametrize(
    "line",
    [
        "Глава семьи вошёл в комнату.",
        "Book 1 was my favorite.",
    ],
)
def test_heading_like_narration_remains_story_prose(line):
    from retranslator.prepare import clean_and_split

    (chapter,) = clean_and_split(f"Before.\n{line}\nAfter.").chapters
    assert (
        chapter.original_heading,
        chapter.volume_heading,
        [p.text for p in chapter.paragraphs],
    ) == ("", None, ["Before.", line, "After."])


@pytest.mark.parametrize(
    "heading",
    [
        "Chapter 1: Dawn",
        "Глава 1. Начало",
        "Глава I",
        "Chapter One",
        "Глава первая",
        "第一章 序幕",
    ],
)
def test_numbered_chapter_headings_keep_their_titles(heading):
    from retranslator.prepare import clean_and_split

    (chapter,) = clean_and_split(f"{heading}\nThe story begins.").chapters
    assert (chapter.original_heading, chapter.section_kind) == (heading, "chapter")


@pytest.mark.parametrize(
    "heading",
    [
        "Book 1: Awakening",
        "Volume 2 — The Journey",
        "Part Three",
        "Том второй",
        "Часть первая",
        "第一卷 启程",
    ],
)
def test_numbered_volume_headings_keep_their_titles(heading):
    from retranslator.prepare import clean_and_split

    (chapter,) = clean_and_split(f"{heading}\nChapter 1\nThe story begins.").chapters
    assert (chapter.volume_heading, chapter.original_heading) == (heading, "Chapter 1")


@pytest.mark.parametrize(
    "synopsis,commentary,download",
    [
        (
            "Synopsis: A promotional blurb",
            "Author's Note: Please subscribe",
            "Downloaded from site",
        ),
        ("Аннотация: Рекламный текст", "Примечание переводчика: Комментарий", "Скачано с сайта"),
    ],
)
def test_multilingual_noise_does_not_leak_into_story(synopsis, commentary, download):
    from retranslator.prepare import clean_and_split

    result = clean_and_split(
        f"{synopsis}\nMore promotional text.\nChapter 1\nDear friend,\n"
        f"I will return.\nYour sister\n\n{commentary}\n\n{download}\nThe story resumes."
    )
    assert [p.text for c in result.chapters for p in c.paragraphs] == [
        "Dear friend,",
        "I will return.",
        "Your sister",
        "The story resumes.",
    ]


def test_ambiguous_cleanup_requires_decision_without_auto():
    from retranslator.prepare import clean_and_split

    with pytest.raises(ValueError, match="Ambiguous passage.*--auto"):
        clean_and_split("A story.\n(注：可能是故事旁白。)")


@pytest.mark.parametrize(
    "heading,kind",
    [
        ("Prologue", "prologue"),
        ("序章", "prologue"),
        ("Пролог", "prologue"),
        ("Epilogue", "epilogue"),
        ("后记", "epilogue"),
        ("Эпилог", "epilogue"),
        ("番外 小故事", "extra"),
        ("Extra: A day", "extra"),
        ("Chapter 1: Home", "chapter"),
        ("Глава первая", "chapter"),
    ],
)
def test_section_kinds_preserve_original_headings(heading, kind):
    from retranslator.prepare import clean_and_split

    (chapter,) = clean_and_split(heading + "\nThe story begins.").chapters
    assert (chapter.original_heading, chapter.section_kind) == (heading, kind)


@pytest.mark.parametrize("scene", ["***", "* * *", "---", "———", "===", "◇◇◇"])
def test_scene_breaks_stay_separate_from_adjacent_prose(scene):
    from retranslator.prepare import clean_and_split

    (chapter,) = clean_and_split("Before.\n" + scene + "\nAfter.").chapters
    assert [(p.text, p.is_scene_break) for p in chapter.paragraphs] == [
        ("Before.", False),
        (scene, True),
        ("After.", False),
    ]
    assert chapter.section_kind == "logical_section"


@settings(max_examples=80, deadline=None, derandomize=True)
@example("\ufeff你好，Привет! e\u0301\x00\x07\t\r\n***\rAfter.")
@given(st.text(alphabet=st.characters(blacklist_categories=_SURROGATE_CATEGORIES)))
def test_unicode_normalization_is_clean_and_idempotent(text):
    from retranslator.prepare import normalize_unicode_text

    result = normalize_unicode_text(text)
    assert normalize_unicode_text(result) == result
    assert not any(ord(char) < 32 and char not in "\n\t" for char in result)
    assert "\r" not in result and "\ufeff" not in result


def test_unicode_cleanup_preserves_tab_and_composes_text():
    from retranslator.prepare import normalize_unicode_text

    assert normalize_unicode_text("\ufeffe\u0301\x00\x01\tX\r\nY\rZ") == "é\tX\nY\nZ"


@settings(max_examples=70, deadline=None, derandomize=True)
@example(["第一章 出发", "你好。", "\x00Привет!\r\n", "* * *", "---", "———", "===", "◇◇◇"])
@example(["PS: Please subscribe", "Promotional text."])
@given(
    st.lists(
        st.text(alphabet=st.characters(blacklist_categories=_SURROGATE_CATEGORIES), max_size=60),
        max_size=12,
    )
)
def test_arbitrary_story_has_contiguous_immutable_paragraph_identity(lines):

    from retranslator.prepare import clean_and_split

    text = "A story begins.\r\n" + "\n".join(lines) + "\n***\nThe story ends."
    book = clean_and_split(text, auto=True)
    assert [c.chapter_num for c in book.chapters] == list(range(1, len(book.chapters) + 1))
    identities = []
    for chapter in book.chapters:
        assert chapter.section_kind in SECTION_KINDS
        assert [p.seq for p in chapter.paragraphs] == list(range(1, len(chapter.paragraphs) + 1))
        assert all(p.text.strip() for p in chapter.paragraphs)
        identities.extend((chapter.chapter_num, p.seq) for p in chapter.paragraphs)
    assert len(identities) == len(set(identities))
    assert any(p.text == "***" and p.is_scene_break for c in book.chapters for p in c.paragraphs)


def test_prepare_persists_complete_source_without_touching_original(tmp_path, monkeypatch):
    from retranslator.prepare import prepare_book

    monkeypatch.chdir(tmp_path)
    source = Path("novel.txt")
    raw = "第一卷 启程\r\n第一章 序幕\r\n你好。\r\n***\r\n再见。".encode("utf-8-sig")
    source.write_bytes(raw)
    before_stat = source.stat()
    before_hash = hashlib.sha256(raw).hexdigest()
    summary = prepare_book(
        source,
        title="Novel",
        author="Author",
        source_lang="zh",
        translation_model="draft",
        editor_model="editor",
        cheap_model="cheap",
    )
    assert source.read_bytes() == raw
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before_hash
    assert source.stat().st_mtime_ns == before_stat.st_mtime_ns
    assert Path.cwd() == tmp_path
    assert summary.book_path == tmp_path / "novel.txt"
    assert summary.workspace_dir == tmp_path / "novel.retranslator"
    assert (summary.chosen_encoding, summary.chapter_count, summary.paragraph_count) == (
        "utf-8-sig",
        1,
        3,
    )
    with closing(open_readonly(summary.db_path)) as conn:
        assert conn.execute(
            "SELECT title, author, source_lang, target_lang, translation_model, editor_model, "
            "cheap_model, run_state, sample_status, content_version, published_version FROM book_meta"
        ).fetchone() == (
            "Novel",
            "Author",
            "zh",
            "ru",
            "draft",
            "editor",
            "cheap",
            "idle",
            "none",
            0,
            0,
        )
        assert json.loads(
            conn.execute("SELECT encoding_report_json FROM book_meta").fetchone()[0]
        ) == (summary.encoding_report)
        assert conn.execute(
            "SELECT chapter_num, original_heading, volume_heading, section_kind FROM chapters"
        ).fetchall() == [(1, "第一章 序幕", "第一卷 启程", "chapter")]
        assert conn.execute(
            "SELECT chapter_num, seq, text, is_scene_break FROM source_paragraphs ORDER BY seq"
        ).fetchall() == [(1, 1, "你好。", 0), (1, 2, "***", 1), (1, 3, "再见。", 0)]
    assert "utf-8-sig" in summary.format_summary()


@pytest.mark.parametrize(
    "script",
    [
        'def preprocess(text):\n    return text.replace("REMOVE", "KEEP")\n',
        (
            "from retranslator.prepare import clean_and_split\n"
            "def prepare(text, *, auto=False):\n"
            '    return clean_and_split(text.replace("REMOVE", "KEEP"), auto=auto)\n'
        ),
    ],
)
def test_existing_workspace_custom_prepare_is_applied(tmp_path, script):
    from retranslator.prepare import prepare_book

    source = tmp_path / "novel.txt"
    source.write_text("Chapter 1\nREMOVE", encoding="utf-8")
    workspace = tmp_path / "novel.retranslator"
    workspace.mkdir()
    (workspace / "prepare.py").write_text(script, encoding="utf-8")
    summary = prepare_book(source)
    assert summary.used_custom_prepare is True
    with closing(open_readonly(summary.db_path)) as conn:
        assert conn.execute("SELECT text FROM source_paragraphs").fetchall() == [("KEEP",)]


def test_custom_preprocessor_and_parser_are_applied_in_sequence(tmp_path):
    from retranslator.prepare import prepare_book

    source = tmp_path / "novel.txt"
    source.write_text("Old story.", encoding="utf-8")
    workspace = tmp_path / "novel.retranslator"
    workspace.mkdir()
    (workspace / "prepare.py").write_text(
        "from retranslator.prepare import clean_and_split\n"
        'def preprocess(text):\n    return text.replace("Old", "New")\n'
        "def prepare(text, *, auto=False):\n"
        '    return clean_and_split("Chapter 7\\n" + text, auto=auto)\n',
        encoding="utf-8",
    )
    summary = prepare_book(source, auto=True)
    with closing(open_readonly(summary.db_path)) as conn:
        assert conn.execute("SELECT chapter_num, original_heading FROM chapters").fetchall() == [
            (1, "Chapter 7")
        ]
        assert conn.execute("SELECT text FROM source_paragraphs").fetchall() == [("New story.",)]


def test_invalid_custom_paragraph_identity_never_creates_database(tmp_path):
    from retranslator.prepare import prepare_book

    source = tmp_path / "novel.txt"
    source.write_text("Story.", encoding="utf-8")
    workspace = tmp_path / "novel.retranslator"
    workspace.mkdir()
    (workspace / "prepare.py").write_text(
        "from retranslator.prepare import PreparedBook, PreparedChapter, PreparedParagraph\n"
        "def prepare(text, *, auto=False):\n"
        '    return PreparedBook((PreparedChapter(1, "", None, "logical_section",\n'
        "        (PreparedParagraph(0, text, False),)),), (), ())\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="1-based"):
        prepare_book(source)
    assert not (workspace / "book.db").exists()


@pytest.mark.parametrize("text", ["", "\x00\r\n  ", "请收藏本站\n上一章", "Chapter 1\n***"])
def test_storyless_input_is_rejected_before_database_creation(tmp_path, text):
    from retranslator.prepare import prepare_book

    source = tmp_path / "empty.txt"
    source.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="(?i)(empty|no story|no prose)"):
        prepare_book(source, auto=True)
    assert not (tmp_path / "empty.retranslator" / "book.db").exists()


def test_prepared_source_cannot_be_silently_replaced(tmp_path):
    from retranslator.prepare import prepare_book

    source = tmp_path / "novel.txt"
    source.write_text("Chapter 1\nOriginal story.", encoding="utf-8")
    summary = prepare_book(source)
    before = summary.db_path.read_bytes()
    source.write_text("Chapter 1\nChanged story.", encoding="utf-8")
    with pytest.raises(ValueError, match="(?i)(already|immutable|exists)"):
        prepare_book(source)
    assert summary.db_path.read_bytes() == before
