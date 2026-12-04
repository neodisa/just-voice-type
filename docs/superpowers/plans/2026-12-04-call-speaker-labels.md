# Call Speaker Labels Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** With automatic system-audio capture, a call transcript reads as a dialogue: `[MM:SS] Я: …` / `[MM:SS] Собеседник: …`, with the other party's echo in the microphone track removed.

**Architecture:** Each call chunk is split into phrases using the timings the speech model already returns (Parakeet sentences, Whisper segments). Phrases carry their side (`"mic"` / `"system"`) and absolute time; pure functions in `calls.py` drop echo, glue consecutive phrases of one side into turns and format labeled lines. The worker in `voice_type.py` only routes data. Manual-device and mic-only calls keep today's format.

**Tech Stack:** Python 3.13, `unittest`, `difflib`, mlx-whisper / parakeet-mlx / faster-whisper.

**Spec:** `docs/superpowers/specs/2026-12-04-call-speaker-labels-design.md`

**Run tests:** from the repo root, `.venv/bin/python -m unittest discover -s tests` (baseline on 04.12.2026: 529 tests, OK). One module: `.venv/bin/python -m unittest tests.test_calls -v`.

---

## File Structure

| File | Change |
|---|---|
| `calls.py` | `Phrase`, labeled `format_line`, `format_phrase`, `to_phrases`, `echo_coverage`, `drop_echo`, `merge_turns`, new `assemble`; `append_chunk` writes one line per call |
| `voice_type.py` | `_phrases_or_whole`, `transcribe_phrases` on the three transcribers, `call_labels`, `transcribe_call_chunk`; worker and control-loop wiring |
| `system_audio.py` | `CombinedCallCapture`: injectable `system_factory`, re-anchor of the system timeline after `restart_stream` |
| `i18n.py` | `call.speaker.me`, `call.speaker.them` |
| `README.md` | Call Mode text about labels |
| `tests/test_calls.py`, `tests/test_transcriber.py`, `tests/test_voice_type.py`, `tests/test_system_audio.py` | new tests |

---

### Task 1: `Phrase`, labeled lines, `to_phrases`

**Files:**
- Modify: `calls.py` (imports at the top; `format_line` at ~line 79)
- Test: `tests/test_calls.py`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_calls.py`, before `if __name__ == "__main__":`:

```python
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
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_calls -v`
Expected: the new tests ERROR with `AttributeError: module 'calls' has no attribute 'Phrase'` (and `format_line() takes 2 positional arguments but 3 were given`).

- [ ] **Step 3: Implement**

In `calls.py`, replace the import block

```python
import json
import os
import sys
import tempfile
import time
from typing import Any, Optional
```

with

```python
import difflib
import json
import os
import re
import sys
import tempfile
import time
from typing import Any, NamedTuple, Optional
```

Add after the constants (`LABEL_LEN = 60`):

```python


class Phrase(NamedTuple):
    """Одна фраза звонка на общей шкале времени."""

    start: float  # секунды от начала звонка
    end: float
    side: Optional[str]  # "mic" | "system" | None (метка или звонок без подписей)
    text: str
```

Replace the whole `format_line` function with:

```python
def format_line(sec: "Optional[float]", text: str, label: "Optional[str]" = None) -> str:
    """Одна реплика транскрипта: «[MM:SS] текст» или «[MM:SS] Я: текст»
    (пробелы схлопнуты)."""
    clean = " ".join((text or "").split())
    if label:
        return f"[{format_timestamp(sec)}] {label}: {clean}"
    return f"[{format_timestamp(sec)}] {clean}"


def format_phrase(p: Phrase, labels: "Optional[dict[str, str]]" = None) -> str:
    """Строка транскрипта для фразы; подпись — по стороне, если она есть в `labels`."""
    label = labels.get(p.side) if labels and p.side else None
    return format_line(p.start, p.text, label)


def to_phrases(ts: float, side: "Optional[str]", raw) -> "list[Phrase]":
    """(start, end, text) относительно начала куска → Phrase на шкале звонка.

    `ts` — начало куска в звонке. Пустые фразы выбрасываются."""
    out = []
    for start, end, text in raw:
        clean = " ".join((text or "").split())
        if not clean:
            continue
        s = float(start)
        out.append(Phrase(ts + s, ts + max(s, float(end)), side, clean))
    return out
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_calls -v`
Expected: all tests PASS.

- [ ] **Step 5: Commit**

```bash
git add calls.py tests/test_calls.py
git commit -m "feat: call phrases with side and labeled transcript lines"
```

---

### Task 2: Echo removal

**Files:**
- Modify: `calls.py` (after `to_phrases`)
- Test: `tests/test_calls.py`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_calls.py`, before `if __name__ == "__main__":`:

```python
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

    def test_coverage_ignores_case_and_punctuation(self):
        self.assertEqual(calls.echo_coverage("Да, конечно!", "да конечно"), 1.0)
        self.assertEqual(calls.echo_coverage("", "да"), 0.0)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_calls -v`
Expected: the `TestDropEcho` tests ERROR with `AttributeError: module 'calls' has no attribute 'drop_echo'`.

- [ ] **Step 3: Implement**

In `calls.py`, add after the `Phrase` class:

```python
# эхо собеседника в микрофоне (звонок через динамики): фраза «Я», которая по
# времени (± окно) совпадает с фразой собеседника и почти дословно её повторяет
ECHO_WINDOW_SEC = 1.5
ECHO_THRESHOLD = 0.6
_WORD_RE = re.compile(r"\w+")
```

Add after `to_phrases`:

```python
def _words(text: str) -> "list[str]":
    return _WORD_RE.findall((text or "").lower())


def echo_coverage(mic_text: str, system_text: str) -> float:
    """Доля слов фразы микрофона, найденных (по порядку) в тексте собеседника.

    Не симметричная похожесть: дорожки режутся на фразы по-разному, и эхо
    бывает куском длинной фразы собеседника или захватывает две его фразы."""
    mic_words = _words(mic_text)
    if not mic_words:
        return 0.0
    sm = difflib.SequenceMatcher(None, mic_words, _words(system_text), autojunk=False)
    matched = sum(block.size for block in sm.get_matching_blocks())
    return matched / len(mic_words)


def drop_echo(
    phrases: "list[Phrase]",
    window: float = ECHO_WINDOW_SEC,
    threshold: float = ECHO_THRESHOLD,
) -> "list[Phrase]":
    """Выбросить из дорожки микрофона эхо собеседника.

    Фраза «mic» удаляется, если фразы «system», пересекающиеся с ней по
    времени (с запасом `window` секунд), покрывают не меньше `threshold`
    её слов. Фразы собеседника и фразы без стороны не трогаются никогда."""
    system = [p for p in phrases if p.side == "system"]
    out = []
    for p in phrases:
        if p.side == "mic":
            near = [
                s.text
                for s in system
                if s.start - window <= p.end and s.end + window >= p.start
            ]
            if near and echo_coverage(p.text, " ".join(near)) >= threshold:
                continue
        out.append(p)
    return out
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_calls -v`
Expected: all tests PASS.

- [ ] **Step 5: Commit**

```bash
git add calls.py tests/test_calls.py
git commit -m "feat: drop the other party's echo from the call mic track"
```

---

### Task 3: Turns, new `assemble`, one line per live append

The new `assemble` takes `Phrase` objects, so the two places in the worker that still append `(ts, text)` tuples switch to `Phrase` in this same task. Calls stay unlabeled until Task 7.

**Files:**
- Modify: `calls.py` (`assemble` at ~line 85, `append_chunk` at ~line 97)
- Modify: `voice_type.py:2382` and `voice_type.py:2424` (the two `call_lines.setdefault(...).append(...)` lines)
- Test: `tests/test_calls.py`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_calls.py`, before `if __name__ == "__main__":`:

```python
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
```

And inside the existing `class TestTranscriptFiles`, add:

```python
    def test_append_chunk_writes_one_line_per_call(self):
        path = calls.start_transcript(0.0)
        calls.append_chunk(path, "[00:00] Я: первая")
        calls.append_chunk(path, "[00:05] Собеседник: вторая")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "[00:00] Я: первая\n[00:05] Собеседник: вторая\n")
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_calls -v`
Expected: `TestMergeTurns` / `TestAssemble` ERROR (`no attribute 'merge_turns'`, `'Phrase' object` errors in the old `assemble`), `test_append_chunk_writes_one_line_per_call` FAILS (`' '` instead of `'\n'`).

- [ ] **Step 3: Implement in `calls.py`**

Add to the constants after `_WORD_RE = re.compile(r"\w+")`:

```python
# подряд идущие фразы одной стороны с паузой меньше этой — одна реплика
TURN_GAP_SEC = 10.0
```

Replace the whole `assemble` function with:

```python
def merge_turns(phrases: "list[Phrase]", max_gap: float = TURN_GAP_SEC) -> "list[Phrase]":
    """Склеить подряд идущие фразы одной стороны в одну реплику.

    Фразы без стороны (метки пропуска, звонок без подписей) не склеиваются
    и обрывают реплику."""
    out: "list[Phrase]" = []
    for p in phrases:
        prev = out[-1] if out else None
        if (
            prev is not None
            and p.side is not None
            and p.side == prev.side
            and p.start - prev.end < max_gap
        ):
            out[-1] = Phrase(prev.start, max(prev.end, p.end), prev.side, f"{prev.text} {p.text}")
        else:
            out.append(p)
    return out


def assemble(phrases: "list[Phrase]", labels: "Optional[dict[str, str]]" = None) -> str:
    """Собрать транскрипт из фраз: выбросить пустые, отсортировать по времени
    (стабильно — при равном start порядок поступления сохраняется), убрать
    эхо собеседника из микрофона, склеить реплики, отформатировать построчно.

    Фразы двух дорожек звонка (микрофон и системный звук) распознаются
    отдельно и приходят вперемешку, поэтому хронологию восстанавливаем здесь.
    Звонок без подписей (все фразы без стороны) собирается как раньше."""
    items = [p for p in phrases if p.text and p.text.strip()]
    items.sort(key=lambda p: p.start)
    items = merge_turns(drop_echo(items))
    return "\n".join(format_phrase(p, labels) for p in items)
```

In `append_chunk`, replace

```python
            f.write(text.strip() + " ")
```

with

```python
            f.write(text.strip() + "\n")
```

- [ ] **Step 4: Switch the worker to `Phrase` in `voice_type.py`**

Replace (marker job, ~line 2382):

```python
                call_lines.setdefault(m_sid, []).append((m_ts, marker))
```

with

```python
                call_lines.setdefault(m_sid, []).append(calls.Phrase(m_ts, m_ts, None, marker))
```

Replace (call chunk, ~line 2424):

```python
                            call_lines.setdefault(sid, []).append((ts, text))
```

with

```python
                            call_lines.setdefault(sid, []).append(calls.Phrase(ts, ts, None, text))
```

- [ ] **Step 5: Run the full suite**

Run: `.venv/bin/python -m unittest discover -s tests`
Expected: OK, 529 + new tests.

- [ ] **Step 6: Commit**

```bash
git add calls.py voice_type.py tests/test_calls.py
git commit -m "feat: call turns and dialogue assembly; one line per live append"
```

---

### Task 4: `transcribe_phrases` on the three transcribers

**Files:**
- Modify: `voice_type.py` (`MLXTranscriber` ~line 760, `FasterWhisperTranscriber` ~line 817, `ParakeetTranscriber` ~line 863)
- Test: `tests/test_transcriber.py`

- [ ] **Step 1: Write the failing tests**

At the top of `tests/test_transcriber.py`, after `import wave`, add:

```python
import types
import unittest.mock as um
```

Append before the end of the file (or before `if __name__ == "__main__":` if present):

```python
class TestTranscribePhrases(unittest.TestCase):
    """Фразы со временем внутри куска — для подписей «Я / Собеседник»."""

    def _parakeet(self, result):
        tr = voice_type.ParakeetTranscriber.__new__(voice_type.ParakeetTranscriber)
        tr._model = types.SimpleNamespace(
            preprocessor_config=None,
            generate=lambda mel: [result] if result is not None else [],
        )
        tr.language = None
        tr.last_language = None
        return tr

    def test_parakeet_uses_sentences(self):
        sent = lambda text, s, e: types.SimpleNamespace(text=text, start=s, end=e)
        result = types.SimpleNamespace(
            text="Привет. Как дела?",
            sentences=[sent(" Привет.", 0.2, 0.9), sent(" Как дела?", 1.4, 2.3)],
        )
        tr = self._parakeet(result)
        with um.patch("parakeet_mlx.audio.get_logmel", lambda a, cfg: a):
            got = tr.transcribe_phrases(np.zeros(48000, dtype=np.float32), language="ru")
        self.assertEqual(got, [(0.2, 0.9, "Привет."), (1.4, 2.3, "Как дела?")])
        self.assertEqual(tr.last_language, "ru")

    def test_parakeet_text_without_sentences_is_one_phrase(self):
        tr = self._parakeet(types.SimpleNamespace(text=" Привет ", sentences=[]))
        with um.patch("parakeet_mlx.audio.get_logmel", lambda a, cfg: a):
            got = tr.transcribe_phrases(np.zeros(32000, dtype=np.float32))
        self.assertEqual(got, [(0.0, 2.0, "Привет")])

    def test_parakeet_nothing_heard(self):
        tr = self._parakeet(None)
        with um.patch("parakeet_mlx.audio.get_logmel", lambda a, cfg: a):
            self.assertEqual(tr.transcribe_phrases(np.zeros(16000, dtype=np.float32)), [])

    def _mlx(self, result, seen):
        tr = voice_type.MLXTranscriber.__new__(voice_type.MLXTranscriber)

        def fake(audio, **kw):
            seen.update(kw)
            return result

        tr._transcribe = fake
        tr.model = "m"
        tr.language = None
        tr.last_language = None
        return tr

    def test_mlx_whisper_uses_segments(self):
        seen = {}
        tr = self._mlx(
            {
                "text": " Привет. Пока.",
                "language": "ru",
                "segments": [
                    {"start": 0.0, "end": 1.0, "text": " Привет."},
                    {"start": 1.5, "end": 2.0, "text": " Пока."},
                ],
            },
            seen,
        )
        got = tr.transcribe_phrases(np.zeros(32000, dtype=np.float32), initial_prompt="Figma")
        self.assertEqual(got, [(0.0, 1.0, "Привет."), (1.5, 2.0, "Пока.")])
        self.assertEqual(seen["initial_prompt"], "Figma")
        self.assertFalse(seen["condition_on_previous_text"])
        self.assertEqual(tr.last_language, "ru")

    def test_mlx_whisper_transcribe_still_returns_text(self):
        tr = self._mlx({"text": " Привет. ", "segments": []}, {})
        self.assertEqual(tr.transcribe(np.zeros(16000, dtype=np.float32)), "Привет.")

    def test_faster_whisper_uses_segments(self):
        tr = voice_type.FasterWhisperTranscriber.__new__(voice_type.FasterWhisperTranscriber)
        seg = lambda s, e, t: types.SimpleNamespace(start=s, end=e, text=t)
        tr._model = types.SimpleNamespace(
            transcribe=lambda audio, **kw: (
                iter([seg(0.0, 1.0, " Привет."), seg(1.2, 2.0, " Пока.")]),
                types.SimpleNamespace(language="ru"),
            )
        )
        tr.language = None
        tr.last_language = None
        audio = np.zeros(32000, dtype=np.float32)
        self.assertEqual(
            tr.transcribe_phrases(audio), [(0.0, 1.0, "Привет."), (1.2, 2.0, "Пока.")]
        )
        self.assertEqual(tr.transcribe(audio), "Привет. Пока.")
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_transcriber -v`
Expected: the new tests ERROR with `AttributeError: ... has no attribute 'transcribe_phrases'`. `test_mlx_whisper_transcribe_still_returns_text` passes already.

- [ ] **Step 3: Add the shared helper**

In `voice_type.py`, directly above `class MLXTranscriber:`, add:

```python
def _phrases_or_whole(phrases, text, audio) -> "list[tuple[float, float, str]]":
    """Нормализовать фразы бэкенда в (start, end, text). Если таймингов нет,
    а текст есть — одна фраза на весь кусок."""
    out = []
    for start, end, t in phrases:
        clean = (t or "").strip()
        if clean:
            out.append((float(start), float(end), clean))
    if not out and (text or "").strip():
        out = [(0.0, len(audio) / float(SAMPLE_RATE), text.strip())]
    return out
```

- [ ] **Step 4: `MLXTranscriber`**

Replace the whole `transcribe` method of `MLXTranscriber` (from `def transcribe(` down to `return (result.get("text") or "").strip()`) with:

```python
    def _run(self, audio, language, initial_prompt):
        """Один проход mlx_whisper → (result, audio-массив)."""
        # язык можно переопределить на каждый запрос
        lang = language if language is not None else self.language
        kwargs = dict(
            path_or_hf_repo=self.model,
            word_timestamps=False,
            # НЕ подаём предыдущий текст как контекст: именно это на длинных
            # монологах с паузами срывает Whisper в петлю «только ли только ли…»
            condition_on_previous_text=False,
        )
        if lang:
            kwargs["language"] = lang
        if initial_prompt:
            kwargs["initial_prompt"] = initial_prompt
        if isinstance(audio, str):
            audio = load_wav_16k(audio)
        result = self._transcribe(audio, **kwargs)
        # печатаем определённый язык в лог (полезно для дебага)
        detected = result.get("language")
        if detected and not lang:
            print(f"[i] language detected: {detected}")
        self.last_language = lang or detected
        return result, audio

    def transcribe(
        self,
        audio,
        language: Optional[str] = None,
        initial_prompt: Optional[str] = None,
    ) -> str:
        """audio: float32-моно 16кГц numpy-массив или путь к WAV-файлу."""
        result, _ = self._run(audio, language, initial_prompt)
        return (result.get("text") or "").strip()

    def transcribe_phrases(
        self,
        audio,
        language: Optional[str] = None,
        initial_prompt: Optional[str] = None,
    ) -> "list[tuple[float, float, str]]":
        """Фразы куска (сегменты Whisper): (start, end, text) от начала audio."""
        result, audio = self._run(audio, language, initial_prompt)
        segments = result.get("segments") or []
        return _phrases_or_whole(
            [(s.get("start", 0.0), s.get("end", 0.0), s.get("text", "")) for s in segments],
            result.get("text"),
            audio,
        )
```

- [ ] **Step 5: `FasterWhisperTranscriber`**

Replace the whole `transcribe` method of `FasterWhisperTranscriber` with:

```python
    def _segments(self, audio, language, initial_prompt) -> list:
        lang = language if language is not None else self.language
        segments, info = self._model.transcribe(
            audio,
            language=lang,  # None = auto-detect
            vad_filter=True,
            # greedy: для диктовки ~2x быстрее beam search при неотличимом
            # качестве на коротких фразах
            beam_size=1,
            # см. MLXTranscriber: гасит петли-повторы на длинных монологах
            condition_on_previous_text=False,
            initial_prompt=initial_prompt or None,
        )
        if info and not lang:
            print(f"[i] language detected: {info.language}")
        self.last_language = lang or (info.language if info else None)
        return list(segments)

    def transcribe(
        self,
        audio,
        language: Optional[str] = None,
        initial_prompt: Optional[str] = None,
    ) -> str:
        """audio: float32-моно 16кГц numpy-массив или путь к WAV-файлу."""
        segments = self._segments(audio, language, initial_prompt)
        return " ".join(seg.text.strip() for seg in segments).strip()

    def transcribe_phrases(
        self,
        audio,
        language: Optional[str] = None,
        initial_prompt: Optional[str] = None,
    ) -> "list[tuple[float, float, str]]":
        """Фразы куска (сегменты faster-whisper): (start, end, text)."""
        if isinstance(audio, str):
            audio = load_wav_16k(audio)
        segments = self._segments(audio, language, initial_prompt)
        text = " ".join(seg.text.strip() for seg in segments).strip()
        return _phrases_or_whole([(s.start, s.end, s.text) for s in segments], text, audio)
```

- [ ] **Step 6: `ParakeetTranscriber`**

Replace the `transcribe` and `transcribe_words` methods of `ParakeetTranscriber` with:

```python
    def _generate(self, audio):
        """Полный проход модели. Подаём готовый log-mel в generate(), чтобы
        не уходить в путь parakeet-mlx через ffmpeg."""
        import mlx.core as mx  # type: ignore
        from parakeet_mlx.audio import get_logmel  # type: ignore

        mel = get_logmel(mx.array(audio), self._model.preprocessor_config)
        return self._model.generate(mel)

    def transcribe(
        self,
        audio,
        language: Optional[str] = None,
        initial_prompt: Optional[str] = None,
    ) -> str:
        """audio: float32 mono 16 kHz numpy array or path to WAV.

        `language` and `initial_prompt` are accepted for interface parity.
        Parakeet auto-detects the language and supports no prompt biasing, so
        neither affects transcription; `language` is still recorded in
        `last_language` as a best-effort hint for the polisher.
        """
        if isinstance(audio, str):
            audio = load_wav_16k(audio)
        results = self._generate(audio)
        text = (results[0].text if results else "") or ""
        # Parakeet returns no language code; best-effort for the polisher.
        self.last_language = language if language is not None else self.language
        return text.strip()

    def transcribe_phrases(
        self,
        audio,
        language: Optional[str] = None,
        initial_prompt: Optional[str] = None,
    ) -> "list[tuple[float, float, str]]":
        """Фразы куска (предложения Parakeet): (start, end, text)."""
        if isinstance(audio, str):
            audio = load_wav_16k(audio)
        results = self._generate(audio)
        self.last_language = language if language is not None else self.language
        if not results:
            return []
        res = results[0]
        sentences = getattr(res, "sentences", None) or []
        return _phrases_or_whole(
            [(s.start, s.end, s.text) for s in sentences], res.text, audio
        )

    def transcribe_words(self, audio):
        """Тот же полный проход, но слова со временем начала/конца — для
        печати по ходу речи (live_typing.LiveSession)."""
        results = self._generate(audio)
        return live_typing.words_from_tokens(results[0].tokens if results else [], 0.0)
```

- [ ] **Step 7: Run the tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_transcriber -v`
Expected: all PASS, including the existing `test_transcribe_words_groups_tokens` and `test_interface_matches_mlx_transcriber`.

- [ ] **Step 8: Run the full suite and commit**

Run: `.venv/bin/python -m unittest discover -s tests`
Expected: OK.

```bash
git add voice_type.py tests/test_transcriber.py
git commit -m "feat: transcribe_phrases — phrase timings from Parakeet and Whisper"
```

---

### Task 5: `transcribe_call_chunk`, `call_labels`, i18n

**Files:**
- Modify: `voice_type.py` (new module-level functions right after `transcriber_class_for`)
- Modify: `i18n.py` (after `"call.other_app"` in both `ru` and `en`)
- Test: `tests/test_voice_type.py`

- [ ] **Step 1: Write the failing tests**

At the top of `tests/test_voice_type.py`, after `import unittest`, add:

```python
import numpy as np

import calls
import i18n
```

Append before the end of the file (or before `if __name__ == "__main__":` if present):

```python
class _FakeCallTr:
    def __init__(self, phrases=None, text="", fail=False):
        self.phrases = phrases or []
        self.text = text
        self.fail = fail
        self.used = []

    def transcribe_phrases(self, audio, language=None, initial_prompt=None):
        self.used.append("phrases")
        if self.fail:
            raise RuntimeError("boom")
        return self.phrases

    def transcribe(self, audio, language=None, initial_prompt=None):
        self.used.append("text")
        return self.text


class TestTranscribeCallChunk(unittest.TestCase):
    AUDIO = np.zeros(32000, dtype=np.float32)  # 2 s

    def test_labeled_chunk_gives_sided_phrases_on_call_timeline(self):
        tr = _FakeCallTr(phrases=[(0.5, 1.0, "Привет"), (1.2, 1.5, "Да.")])
        got = voice_type.transcribe_call_chunk(tr, self.AUDIO, 40.0, "mic", True, "ru", None)
        # короткое «Да.» внутри разговора — настоящая реплика, не мусор
        self.assertEqual(
            got,
            [calls.Phrase(40.5, 41.0, "mic", "Привет"), calls.Phrase(41.2, 41.5, "mic", "Да.")],
        )
        self.assertEqual(tr.used, ["phrases"])

    def test_labeled_hallucination_chunk_is_empty(self):
        tr = _FakeCallTr(phrases=[(0.0, 1.0, "Thank you.")])
        got = voice_type.transcribe_call_chunk(tr, self.AUDIO, 0.0, "system", True, None, None)
        self.assertEqual(got, [])

    def test_unlabeled_chunk_is_one_phrase_without_side(self):
        tr = _FakeCallTr(text="весь кусок")
        got = voice_type.transcribe_call_chunk(tr, self.AUDIO, 40.0, "mic", False, None, None)
        self.assertEqual(got, [calls.Phrase(40.0, 42.0, None, "весь кусок")])
        self.assertEqual(tr.used, ["text"])

    def test_phrase_failure_falls_back_to_whole_chunk_with_side(self):
        tr = _FakeCallTr(text="весь кусок", fail=True)
        got = voice_type.transcribe_call_chunk(tr, self.AUDIO, 40.0, "system", True, None, None)
        self.assertEqual(got, [calls.Phrase(40.0, 42.0, "system", "весь кусок")])

    def test_hallucination_only_chunk_is_empty(self):
        tr = _FakeCallTr(text="Thank you.")
        got = voice_type.transcribe_call_chunk(tr, self.AUDIO, 0.0, "mic", False, None, None)
        self.assertEqual(got, [])


class TestCallLabels(unittest.TestCase):
    def tearDown(self):
        i18n.set_language("en")

    def test_labels_follow_interface_language(self):
        i18n.set_language("ru")
        self.assertEqual(voice_type.call_labels(), {"mic": "Я", "system": "Собеседник"})
        i18n.set_language("en")
        self.assertEqual(voice_type.call_labels(), {"mic": "Me", "system": "Them"})
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_voice_type -v`
Expected: the new tests ERROR with `AttributeError: module 'voice_type' has no attribute 'transcribe_call_chunk'` / `'call_labels'`.

- [ ] **Step 3: Add the i18n strings**

In `i18n.py`, in the `"ru"` dict, after `"call.other_app": "Другая программа",` add:

```python
        # подписи сторон в транскрипте звонка
        "call.speaker.me": "Я",
        "call.speaker.them": "Собеседник",
```

In the `"en"` dict, after `"call.other_app": "Another app",` add:

```python
        "call.speaker.me": "Me",
        "call.speaker.them": "Them",
```

- [ ] **Step 4: Add the functions to `voice_type.py`**

Directly after the `transcriber_class_for` function, add:

```python
def call_labels() -> "dict[str, str]":
    """Подписи сторон звонка на языке интерфейса."""
    return {"mic": i18n.t("call.speaker.me"), "system": i18n.t("call.speaker.them")}


def transcribe_call_chunk(
    tr, audio, ts: float, side: str, labeled: bool,
    language: Optional[str], initial_prompt: Optional[str],
) -> "list[calls.Phrase]":
    """Кусок звонка → фразы (calls.Phrase) на шкале звонка.

    С авто-захватом (`labeled`) кусок делится на фразы по таймингам модели, и
    каждая несёт сторону («mic» / «system») — из них собирается диалог. Если
    тайминги не удались, весь кусок идёт одной фразой той же стороны: звонок
    не теряется из-за подписей. Без авто-захвата стороны смешаны в одном
    потоке — одна фраза на кусок, без стороны (как раньше).
    """
    raw = None
    if labeled:
        try:
            raw = tr.transcribe_phrases(audio, language=language, initial_prompt=initial_prompt)
        except Exception as e:
            print(f"[!] call phrases failed ({e}); using the whole chunk", file=sys.stderr)
    if raw is None:
        text = tr.transcribe(audio, language=language, initial_prompt=initial_prompt)
        raw = [(0.0, len(audio) / float(SAMPLE_RATE), text)]
    phrases = calls.to_phrases(ts, side if labeled else None, raw)
    # фильтр галлюцинаций — по всему куску, как раньше: по одной фразе он
    # выкинул бы короткие настоящие ответы («Да.», «Ок») из диалога
    whole = " ".join(p.text for p in phrases)
    if whole and is_hallucination(whole):
        print(f"[·] hallucination, skipping chunk: {whole!r}")
        return []
    return phrases
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_voice_type tests.test_i18n -v`
Expected: all PASS (`test_same_keys_in_every_language` included).

- [ ] **Step 6: Commit**

```bash
git add voice_type.py i18n.py tests/test_voice_type.py
git commit -m "feat: transcribe_call_chunk and «Я / Собеседник» labels"
```

---

### Task 6: Re-anchor the system timeline after a restart

**Files:**
- Modify: `system_audio.py` (`CombinedCallCapture.__init__` ~line 328, `start` ~line 396, `restart_stream` ~line 469)
- Test: `tests/test_system_audio.py`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_system_audio.py`, before `if __name__ == "__main__":` (or at the end):

```python
class TestReanchorAfterRestart(unittest.TestCase):
    """После перезапуска хелпера системная дорожка догоняет часы звонка."""

    def _cap(self, clock):
        new_src = _FakeSource([np.full(16000, 0.3, dtype=np.float32)])
        cap = system_audio.CombinedCallCapture(
            system=_FakeSource([np.full(16000, 0.3, dtype=np.float32)]),
            mic=None,
            system_factory=lambda: new_src,
        )
        cap._clock = clock
        return cap

    def test_system_side_jumps_to_wall_clock_after_restart(self):
        now = {"t": 100.0}
        cap = self._cap(lambda: now["t"])
        cap.start()
        first = cap.take_labeled_chunks(min_sec=0.5, target_sec=1.0, hard_max_sec=2.0)
        self.assertEqual(first[0][1], 0.0)
        now["t"] = 110.0  # хелпер лежал: ~9 с системного звука не пришло
        self.assertTrue(cap.restart_stream())
        after = cap.take_labeled_chunks(min_sec=0.5, target_sec=1.0, hard_max_sec=2.0)
        self.assertEqual(after[0][1], 10.0)

    def test_reanchor_never_moves_back(self):
        now = {"t": 100.0}
        cap = self._cap(lambda: now["t"])
        cap.start()
        cap.take_labeled_chunks(min_sec=0.5, target_sec=1.0, hard_max_sec=2.0)  # 1 с
        now["t"] = 100.5
        self.assertTrue(cap.restart_stream())
        after = cap.take_labeled_chunks(min_sec=0.5, target_sec=1.0, hard_max_sec=2.0)
        self.assertEqual(after[0][1], 1.0)

    def test_failed_restart_keeps_timeline(self):
        class _Broken(_FakeSource):
            def start(self):
                raise RuntimeError("no helper")

        cap = system_audio.CombinedCallCapture(
            system=_FakeSource([]), mic=None, system_factory=lambda: _Broken([])
        )
        cap._clock = lambda: 100.0
        cap.start()
        self.assertFalse(cap.restart_stream())
        self.assertEqual(cap._consumed["system"], 0)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_system_audio -v`
Expected: the new tests ERROR with `TypeError: CombinedCallCapture.__init__() got an unexpected keyword argument 'system_factory'`.

- [ ] **Step 3: Implement**

In `system_audio.py`, replace the start of `CombinedCallCapture.__init__`

```python
    def __init__(self, system=None, mic=None) -> None:
        self._system = system if system is not None else SystemAudioCapture()
```

with

```python
    def __init__(self, system=None, mic=None, system_factory=None) -> None:
        # фабрика нужна restart_stream (и тестам)
        self._system_factory = system_factory or SystemAudioCapture
        self._system = system if system is not None else self._system_factory()
```

and add at the end of `__init__` (after `self._consumed = {"system": 0, "mic": 0}`):

```python
        # момент старта записи (monotonic) — по нему системная дорожка
        # догоняет часы звонка после перезапуска хелпера
        self._started_mono: "Optional[float]" = None
```

Replace `start`:

```python
    def start(self) -> None:
        self._system.start()
        if self._mic is not None:
            self._mic.start()
```

with

```python
    def start(self) -> None:
        self._started_mono = self._clock()
        self._system.start()
        if self._mic is not None:
            self._mic.start()
```

Replace the whole `restart_stream` method with:

```python
    def restart_stream(self) -> bool:
        """Восстановление: пере-спавним системный хелпер (хрупкую часть).

        Пока хелпер лежал, системная дорожка не писалась, и счётчик её сэмплов
        отстал от реального времени. Подтягиваем его к часам звонка — иначе
        все следующие реплики собеседника встали бы раньше, чем были сказаны,
        и сверка эха с микрофоном (calls.drop_echo) промахивалась бы."""
        try:
            self._system.stop()
        except Exception:
            pass
        try:
            self._system = self._system_factory()
            self._system.start()
        except Exception:
            return False
        self._reanchor("system")
        return True

    def _reanchor(self, side: str) -> None:
        """Поднять счётчик стороны до времени от старта записи (только вперёд)."""
        if self._started_mono is None:
            return
        wall = int((self._clock() - self._started_mono) * _SR16)
        if wall > self._consumed[side]:
            self._consumed[side] = wall
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_system_audio -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add system_audio.py tests/test_system_audio.py
git commit -m "fix: system-audio timeline catches up with the call clock after a helper restart"
```

---

### Task 7: Wire labels into the call flow

The worker lives inside `run_app`, so this task has no unit test of its own; it is covered by Tasks 1–6 and by the manual check in Task 8.

**Files:**
- Modify: `voice_type.py` (`call_session` dict ~line 2586, `call_start` ~line 2700, `call_stop` ~line 2775, call chunk job ~line 2938, worker ~lines 2403–2450)

- [ ] **Step 1: Session flag**

Replace

```python
    call_session = {
        "id": 0, "active": False, "start_ts": 0.0, "path": None,
    }
```

with

```python
    call_session = {
        "id": 0, "active": False, "start_ts": 0.0, "path": None,
        # авто-захват: дорожки раздельные → подписи «Я / Собеседник»
        "labeled": False,
    }
```

- [ ] **Step 2: Set it on call start**

In `call_start`, replace

```python
                    call_session["path"] = path
```

with

```python
                    call_session["path"] = path
                    call_session["labeled"] = kind == "tap"
```

- [ ] **Step 3: Carry it on every call job**

In the call chunk job (the `jobs.put` inside `for side, ts, audio in ready:`), replace

```python
                            "ts": ts,
                            "side": side,
                        }
                    )
```

with

```python
                            "ts": ts,
                            "side": side,
                            "labeled": call_session["labeled"],
                        }
                    )
```

In `call_stop`, replace

```python
                for side, ts, audio in tails[:-1]:
                    jobs.put({
                        "audio": audio, "sid": sid, "mode": "call", "final": False,
                        "path": path, "ts": ts, "side": side,
                    })
```

with

```python
                for side, ts, audio in tails[:-1]:
                    jobs.put({
                        "audio": audio, "sid": sid, "mode": "call", "final": False,
                        "path": path, "ts": ts, "side": side,
                        "labeled": call_session["labeled"],
                    })
```

and in the final job right below it, replace

```python
                        "ts": last[1],
                        "side": last[0] or "mic",
                    }
                )
```

with

```python
                        "ts": last[1],
                        "side": last[0] or "mic",
                        "labeled": call_session["labeled"],
                    }
                )
```

- [ ] **Step 4: Worker — transcription branch**

Replace the block from `# ── транскрипция куска (если он есть) ──` down to (and including) the line `log(f"[·] ({dt:.1f}s) {tag}: {text}")`:

```python
                # ── транскрипция куска (если он есть) ──────────────────────
                if audio is not None:
                    t0 = time.time()
                    vocabulary["value"] = config.load()["vocabulary"]
                    vocab_prompt = ", ".join(vocabulary["value"]) or None
                    text = tr.transcribe(
                        audio,
                        language=current_lang["value"],
                        initial_prompt=vocab_prompt,
                    )
                    dt = time.time() - t0
                    if text and is_hallucination(text):
                        print(f"[·] ({dt:.1f}s) hallucination, skipping: {text!r}")
                        text = ""
                    if text:
                        tag = "final" if final else "chunk"
                        if mode == "call":
                            # у звонка реплики двух дорожек приходят вперемешку —
                            # храним с меткой времени и сортируем при финализации
                            ts = float(job.get("ts") or 0.0)
                            call_lines.setdefault(sid, []).append(calls.Phrase(ts, ts, None, text))
                            side = job.get("side", "?")
                            log(f"[·] ({dt:.1f}s) {tag} [{side} @{calls.format_timestamp(ts)}]: {text}")
                            calls.append_chunk(job.get("path"), calls.format_line(ts, text))
                        else:
                            session_parts.setdefault(sid, []).append(text)
                            log(f"[·] ({dt:.1f}s) {tag}: {text}")
```

with

```python
                # ── транскрипция куска (если он есть) ──────────────────────
                if audio is not None:
                    t0 = time.time()
                    vocabulary["value"] = config.load()["vocabulary"]
                    vocab_prompt = ", ".join(vocabulary["value"]) or None
                    tag = "final" if final else "chunk"
                    if mode == "call":
                        # у звонка фразы двух дорожек приходят вперемешку —
                        # храним их со временем и стороной; хронологию, эхо и
                        # подписи разбирает calls.assemble при финализации
                        labeled = bool(job.get("labeled"))
                        side = job.get("side", "?")
                        phrases = transcribe_call_chunk(
                            tr, audio, float(job.get("ts") or 0.0), side, labeled,
                            current_lang["value"], vocab_prompt,
                        )
                        dt = time.time() - t0
                        labels = call_labels() if labeled else None
                        lines = call_lines.setdefault(sid, [])
                        for p in phrases:
                            lines.append(p)
                            line = calls.format_phrase(p, labels)
                            log(f"[·] ({dt:.1f}s) {tag} [{side}]: {line}")
                            calls.append_chunk(job.get("path"), line)
                    else:
                        text = tr.transcribe(
                            audio,
                            language=current_lang["value"],
                            initial_prompt=vocab_prompt,
                        )
                        dt = time.time() - t0
                        if text and is_hallucination(text):
                            print(f"[·] ({dt:.1f}s) hallucination, skipping: {text!r}")
                            text = ""
                        if text:
                            session_parts.setdefault(sid, []).append(text)
                            log(f"[·] ({dt:.1f}s) {tag}: {text}")
```

- [ ] **Step 5: Worker — finalization**

Replace

```python
                if mode == "call":
                    full = calls.assemble(call_lines.pop(sid, []))
                else:
```

with

```python
                if mode == "call":
                    # замены — по тексту фраз, а не по склеенной строке:
                    # так они никогда не заденут подпись «Я» / «Собеседник»
                    rules = config.load()["replacements"]
                    phrases = [
                        p._replace(text=apply_replacements(p.text, rules))
                        for p in call_lines.pop(sid, [])
                    ]
                    full = calls.assemble(
                        phrases, call_labels() if job.get("labeled") else None
                    )
                else:
```

and replace

```python
                if mode == "call":
                    # Звонки не проходят через Smart-полиш (не имеет смысла
                    # на получасовом транскрипте) — только детерминированные
                    # замены, как и у диктовки.
                    full = apply_replacements(full, config.load()["replacements"])
                    path = job.get("path")
```

with

```python
                if mode == "call":
                    # Звонки не проходят через Smart-полиш (не имеет смысла
                    # на получасовом транскрипте) — только детерминированные
                    # замены, уже применённые к фразам выше.
                    path = job.get("path")
```

- [ ] **Step 6: Check there are no leftovers**

Run: `grep -n "call_lines.setdefault\|calls.assemble\|apply_replacements(full" voice_type.py`
Expected: `call_lines.setdefault(m_sid, ...)` for the marker, `call_lines.setdefault(sid, [])` in the new branch, one `calls.assemble(`, one `apply_replacements(full` in the dictation path only.

- [ ] **Step 7: Compile and run the full suite**

Run: `.venv/bin/python -m py_compile voice_type.py && .venv/bin/python -m unittest discover -s tests`
Expected: no output from `py_compile`; tests OK.

- [ ] **Step 8: Commit**

```bash
git add voice_type.py
git commit -m "feat: «Я / Собеседник» labels in call transcripts with automatic capture"
```

---

### Task 8: README and manual check

**Files:**
- Modify: `README.md` (Features → Call Mode bullet, line 28; Call Mode section, lines 97 and 111)

- [ ] **Step 1: README**

In the Features bullet **📞 Call Mode**, replace

```
No speaker labels, no live transcript view, no raw audio saved.
```

with

```
With automatic capture every line is labeled «Я» / «Собеседник» (*Me* / *Them*), and the other side's voice that your mic picks up from the speakers is dropped. No live transcript view, no raw audio saved.
```

In the Call Mode section, replace

```
- Records **both sides** — your microphone and the call's system audio. With automatic capture each side is transcribed on its own (so the other party's language doesn't hijack recognition of yours) and the utterances are merged chronologically as `[MM:SS] text` lines.
```

with

```
- Records **both sides** — your microphone and the call's system audio. With automatic capture each side is transcribed on its own (so the other party's language doesn't hijack recognition of yours), split into phrases and merged chronologically into a dialogue: `[MM:SS] Я: text` / `[MM:SS] Собеседник: text` (*Me* / *Them* in the English interface). On speakers your mic also hears the other side; those echoed phrases are dropped, so their words are not doubled under «Я».
```

and replace

```
Call Mode does **not** do speaker labels, a live growing transcript, or save the raw audio.
```

with

```
Call Mode does **not** tell apart several people on the other side (they are all «Собеседник»), show a live growing transcript, or save the raw audio. Labels need automatic capture: with a manual Call Device or the bare microphone both sides are mixed in one stream, so those transcripts stay unlabeled.
```

- [ ] **Step 2: Commit**

```bash
git add README.md
git commit -m "docs: README for call speaker labels"
```

- [ ] **Step 3: Manual check (the user runs it)**

Quit the installed Just Voice Type first (only one instance runs), then from the repo root:

```bash
.venv/bin/python voice_type.py
```

1. Headphones on. Start a short call recording (F13 or **Record call**) while a video call or any voice in the browser plays, say a few phrases in between, stop. The transcript in the clipboard and in `~/Documents/JustVoiceType/Calls/` reads as a dialogue with «Я» / «Собеседник».
2. Same with the Mac speakers: the other party's words appear once, under «Собеседник».
3. **Settings → Calls**: turn off *Capture the other side automatically*, record again: lines have no labels, as before.
4. While a call records, `tail -f` the transcript file: one labeled line per phrase appears as chunks are transcribed.
