import json
import os
import tempfile
import unittest

import calls


class TestCallsMeta(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_xdg = os.environ.get("XDG_CONFIG_HOME")
        self._old_home = os.environ.get("HOME")
        os.environ["XDG_CONFIG_HOME"] = self._tmp.name
        os.environ["HOME"] = self._tmp.name

    def tearDown(self):
        for var, old in (("XDG_CONFIG_HOME", self._old_xdg), ("HOME", self._old_home)):
            if old is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = old
        self._tmp.cleanup()

    def test_load_missing_returns_empty(self):
        self.assertEqual(calls.load(), [])

    def test_add_then_load_roundtrip_newest_first(self):
        calls.add("/tmp/a.txt", "первый звонок", 60.0, now=1.0)
        calls.add("/tmp/b.txt", "второй звонок", 120.0, now=2.0)
        items = calls.load()
        self.assertEqual([i["path"] for i in items], ["/tmp/b.txt", "/tmp/a.txt"])

    def test_add_blank_text_is_ignored(self):
        calls.add("/tmp/a.txt", "   ", 60.0)
        self.assertEqual(calls.load(), [])

    def test_capped_at_max_items(self):
        for i in range(calls.MAX_ITEMS + 5):
            calls.add(f"/tmp/{i}.txt", f"звонок {i}", 60.0, now=float(i))
        items = calls.load()
        self.assertEqual(len(items), calls.MAX_ITEMS)

    def test_clear_empties_list(self):
        calls.add("/tmp/a.txt", "текст", 60.0)
        calls.clear()
        self.assertEqual(calls.load(), [])

    def test_label_includes_duration_and_preview(self):
        items = calls.add("/tmp/a.txt", "обсудили план на неделю", 125.0, now=0.0)
        text = calls.label(1, items[0])
        self.assertIn("2 мин", text)
        self.assertIn("обсудили план на неделю", text)

    def test_corrupt_file_returns_empty(self):
        os.makedirs(calls.calls_meta_path().rsplit("/", 1)[0], exist_ok=True)
        with open(calls.calls_meta_path(), "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertEqual(calls.load(), [])

    def test_junk_entries_dropped(self):
        os.makedirs(calls.calls_meta_path().rsplit("/", 1)[0], exist_ok=True)
        with open(calls.calls_meta_path(), "w", encoding="utf-8") as f:
            json.dump(
                [
                    {"ts": 5.0, "duration_sec": 60.0, "path": "/tmp/ok.txt", "preview": "ok"},
                    {"no": "path"},
                    42,
                    {"ts": 6.0, "duration_sec": 60.0, "path": "/tmp/bad.txt", "preview": None},
                    {"ts": 7.0, "duration_sec": 60.0, "preview": "missing_path"},
                ],
                f,
            )
        items = calls.load()
        self.assertEqual([i["path"] for i in items], ["/tmp/ok.txt"])


class TestTranscriptFiles(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = self._tmp.name

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        self._tmp.cleanup()

    def test_start_transcript_creates_empty_file(self):
        path = calls.start_transcript(0.0)
        self.assertTrue(os.path.exists(path))
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "")

    def test_transcript_path_dedupes_on_collision(self):
        os.makedirs(calls.calls_dir(), exist_ok=True)
        first = calls.transcript_path(0.0)
        with open(first, "w", encoding="utf-8"):
            pass
        second = calls.transcript_path(0.0)
        self.assertNotEqual(first, second)
        self.assertTrue(second.endswith("-2.txt"))

    def test_append_chunk_appends_not_overwrites(self):
        path = calls.start_transcript(0.0)
        calls.append_chunk(path, "первая часть")
        calls.append_chunk(path, "вторая часть")
        with open(path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("первая часть", content)
        self.assertIn("вторая часть", content)

    def test_append_chunk_ignores_blank_text(self):
        path = calls.start_transcript(0.0)
        calls.append_chunk(path, "   ")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "")

    def test_append_chunk_writes_one_line_per_call(self):
        path = calls.start_transcript(0.0)
        calls.append_chunk(path, "[00:00] Я: первая")
        calls.append_chunk(path, "[00:05] Собеседник: вторая")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "[00:00] Я: первая\n[00:05] Собеседник: вторая\n")

    def test_finalize_overwrites_with_final_text(self):
        path = calls.start_transcript(0.0)
        calls.append_chunk(path, "черновой кусок")
        calls.finalize(path, "итоговый чистый текст")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "итоговый чистый текст")


class TestPhraseFormatting(unittest.TestCase):
    def test_format_line_without_label(self):
        self.assertEqual(calls.format_line(83, "  привет   мир "), "[01:23] привет мир")

    def test_format_line_with_label(self):
        self.assertEqual(calls.format_line(5, "Привет", "Я"), "[00:05] Я: Привет")

    def test_format_phrase_uses_side_label(self):
        p = calls.Phrase(5.0, 6.0, "system", "Да")
        labels = {"mic": "Я", "system": "Собеседник"}
        self.assertEqual(calls.format_phrase(p, labels), "[00:05] Собеседник: Да")

    def test_format_phrase_without_labels_or_side(self):
        labels = {"mic": "Я"}
        self.assertEqual(
            calls.format_phrase(calls.Phrase(5.0, 6.0, "mic", "Да"), None), "[00:05] Да"
        )
        self.assertEqual(
            calls.format_phrase(calls.Phrase(5.0, 5.0, None, "метка"), labels),
            "[00:05] метка",
        )

    def test_to_phrases_shifts_by_chunk_start_and_keeps_side(self):
        raw = [(0.5, 1.5, " Привет "), (2.0, 3.0, "мир")]
        got = calls.to_phrases(20.0, "mic", raw)
        self.assertEqual(
            got,
            [
                calls.Phrase(20.5, 21.5, "mic", "Привет"),
                calls.Phrase(22.0, 23.0, "mic", "мир"),
            ],
        )

    def test_to_phrases_drops_empty(self):
        raw = [(0.0, 1.0, "  "), (1.0, 2.0, ""), (2.0, 3.0, "Да.")]
        got = calls.to_phrases(0.0, "system", raw)
        self.assertEqual([p.text for p in got], ["Да."])

    def test_to_phrases_end_never_before_start(self):
        got = calls.to_phrases(10.0, None, [(2.0, 1.0, "x")])
        self.assertEqual(got[0].end, 12.0)


class TestDropEcho(unittest.TestCase):
    P = calls.Phrase

    def test_exact_echo_dropped(self):
        sys_p = self.P(10.0, 12.0, "system", "Давай начнём с макетов.")
        mic_p = self.P(10.2, 12.1, "mic", "давай начнём с макетов")
        self.assertEqual(calls.drop_echo([sys_p, mic_p]), [sys_p])

    def test_echo_inside_longer_system_phrase_dropped(self):
        sys_p = self.P(10.0, 18.0, "system", "Привет. Давай начнём с макетов, потом обсудим сроки.")
        mic_p = self.P(12.0, 14.0, "mic", "давай начнём с макетов")
        self.assertEqual(calls.drop_echo([sys_p, mic_p]), [sys_p])

    def test_echo_spanning_two_system_phrases_dropped(self):
        a = self.P(10.0, 12.0, "system", "Давай начнём")
        b = self.P(12.2, 14.0, "system", "с макетов сегодня")
        mic_p = self.P(10.1, 14.0, "mic", "давай начнём с макетов сегодня")
        self.assertEqual(calls.drop_echo([a, b, mic_p]), [a, b])

    def test_own_speech_at_same_time_kept(self):
        sys_p = self.P(10.0, 12.0, "system", "Давай начнём с макетов.")
        mic_p = self.P(10.5, 12.0, "mic", "Подожди, я ещё не открыл файл")
        self.assertEqual(calls.drop_echo([sys_p, mic_p]), [sys_p, mic_p])

    def test_similar_phrase_outside_window_kept(self):
        sys_p = self.P(10.0, 12.0, "system", "Давай начнём с макетов.")
        mic_p = self.P(20.0, 22.0, "mic", "давай начнём с макетов")
        self.assertEqual(calls.drop_echo([sys_p, mic_p]), [sys_p, mic_p])

    def test_window_edge_counts_as_overlap(self):
        sys_p = self.P(10.0, 12.0, "system", "Давай начнём с макетов.")
        mic_p = self.P(13.5, 15.0, "mic", "давай начнём с макетов")
        self.assertEqual(calls.drop_echo([sys_p, mic_p]), [sys_p])

    def test_system_and_unlabeled_phrases_never_dropped(self):
        sys_p = self.P(10.0, 12.0, "system", "да")
        marker = self.P(10.0, 10.0, None, "да")
        self.assertEqual(calls.drop_echo([sys_p, marker]), [sys_p, marker])

    def test_short_reply_during_long_system_phrase_kept(self):
        sys_p = self.P(0.0, 5.0, "system", "Ну так, це правильно")
        mic_p = self.P(1.0, 2.0, "mic", "Так")
        self.assertEqual(calls.drop_echo([sys_p, mic_p]), [sys_p, mic_p])

    def test_scattered_common_words_are_not_echo(self):
        sys_p = self.P(0.0, 5.0, "system", "Да, я тоже думаю, что так лучше")
        mic_p = self.P(1.0, 3.0, "mic", "Да я думаю так")
        self.assertEqual(calls.drop_echo([sys_p, mic_p]), [sys_p, mic_p])

    def test_coverage_ignores_case_and_punctuation(self):
        self.assertEqual(calls.echo_coverage("Да, конечно!", "да конечно"), 1.0)
        self.assertEqual(calls.echo_coverage("", "да"), 0.0)


class TestMergeTurns(unittest.TestCase):
    P = calls.Phrase

    def test_same_side_within_gap_merged(self):
        got = calls.merge_turns(
            [self.P(0.0, 2.0, "mic", "Привет."), self.P(3.0, 4.0, "mic", "Как дела?")]
        )
        self.assertEqual(got, [self.P(0.0, 4.0, "mic", "Привет. Как дела?")])

    def test_gap_at_limit_not_merged(self):
        got = calls.merge_turns(
            [self.P(0.0, 2.0, "mic", "a"), self.P(12.0, 13.0, "mic", "b")]
        )
        self.assertEqual(len(got), 2)

    def test_side_change_ends_turn(self):
        ps = [
            self.P(0.0, 1.0, "mic", "a"),
            self.P(1.5, 2.0, "system", "b"),
            self.P(2.5, 3.0, "mic", "c"),
        ]
        self.assertEqual(calls.merge_turns(ps), ps)

    def test_long_monologue_is_split_into_minute_turns(self):
        ps = [self.P(float(t), float(t) + 4.0, "mic", f"фраза {t}") for t in range(0, 130, 5)]
        got = calls.merge_turns(ps)
        self.assertEqual([p.start for p in got], [0.0, 60.0, 120.0])

    def test_unlabeled_never_merged(self):
        ps = [self.P(0.0, 20.0, None, "a"), self.P(20.0, 40.0, None, "b")]
        self.assertEqual(calls.merge_turns(ps), ps)


class TestAssemble(unittest.TestCase):
    P = calls.Phrase
    LABELS = {"mic": "Я", "system": "Собеседник"}

    def test_two_sides_become_a_dialogue(self):
        ps = [
            self.P(5.0, 8.0, "system", "Да, отлично."),
            self.P(3.0, 4.5, "mic", "Привет, слышно меня?"),
            self.P(8.2, 11.0, "system", "Давай начнём с макетов."),
            self.P(8.5, 11.0, "mic", "давай начнём с макетов"),  # эхо
            self.P(14.0, 16.0, "mic", "Хорошо, открываю файл."),
        ]
        self.assertEqual(
            calls.assemble(ps, self.LABELS),
            "[00:03] Я: Привет, слышно меня?\n"
            "[00:05] Собеседник: Да, отлично. Давай начнём с макетов.\n"
            "[00:14] Я: Хорошо, открываю файл.",
        )

    def test_unlabeled_call_matches_old_format(self):
        ps = [
            self.P(20.0, 40.0, None, "второй  кусок"),
            self.P(0.0, 20.0, None, "первый кусок"),
        ]
        self.assertEqual(calls.assemble(ps), "[00:00] первый кусок\n[00:20] второй кусок")

    def test_blank_phrases_dropped_and_ties_keep_order(self):
        ps = [
            self.P(0.0, 1.0, None, "a"),
            self.P(0.0, 0.0, None, "метка"),
            self.P(1.0, 2.0, None, "  "),
        ]
        self.assertEqual(calls.assemble(ps), "[00:00] a\n[00:00] метка")


if __name__ == "__main__":
    unittest.main()
