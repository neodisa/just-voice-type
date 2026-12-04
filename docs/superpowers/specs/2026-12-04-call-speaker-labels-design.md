# Call transcripts: «Я» / «Собеседник» speaker labels

Date: 04.12.2026. Branch `feat/call-speakers-mouse-keys`. Approved in chat on 04.12.2026.

## Problem

A call transcript is a list of `[MM:SS] text` lines with no speaker. With
automatic capture (`kind == "tap"`) the app already records and transcribes
the two sides apart (`CombinedCallCapture`: side `"mic"` and side
`"system"`), but the side is dropped in `calls.assemble`. A reader, human or
AI, cannot tell who said what.

Two details make simply printing the side not enough:

- **Chunks are long.** Each side is cut into ~20 s chunks
  (`streaming.CHUNK_SEC`), sliced at pauses. One labeled chunk per line would
  read as blocks («20 s of me, 20 s of them»), not as a dialogue.
- **Echo on speakers.** The user sometimes takes calls through the Mac
  speakers. The microphone then hears the other party too, so their words
  appear twice: once from `"system"` and once from `"mic"`, labeled «Я».

## Goal

With automatic capture, the saved transcript (file, clipboard, preview in
`calls.json`) reads as a dialogue:

```
[00:03] Я: Привет, слышно меня?
[00:05] Собеседник: Да, отлично. Давай начнём с макетов.
[00:12] Я: Давай. Я вчера обновил экран настроек…
```

Echo of the other party in the microphone track is removed.

Out of scope:
- telling apart several people on the other side (all of them are
  «Собеседник»);
- system echo cancellation (Voice Processing I/O): it would mean rebuilding
  the microphone capture;
- labels for the manual Call Device and mic-only paths: there the two sides
  are mixed into one stream and cannot be told apart. Those transcripts keep
  today's format exactly.

## Approach

The models already return timing inside a chunk, so a chunk is split into
phrases with their own start and end. Phrases of both sides are placed on one
timeline, echo is dropped, and consecutive phrases of one side are glued into
one turn. No extra model passes, no new models.

Rejected:
- labeling whole chunks: blocks instead of a dialogue;
- cutting audio into short chunks at every pause: more model passes, less
  context per pass, worse recognition.

## Components

### Transcribers: `transcribe_phrases` (voice_type.py)

Each transcriber class gets one method:

```python
def transcribe_phrases(self, audio, language=None, initial_prompt=None
                       ) -> list[tuple[float, float, str]]:
    """(start_sec, end_sec, text) relative to the start of `audio`."""
```

| class | source of phrases |
|---|---|
| `ParakeetTranscriber` | `results[0].sentences` (`AlignedSentence.start/.end/.text`) |
| `MLXTranscriber` | `result["segments"]` (`start`, `end`, `text`), same kwargs as `transcribe` |
| `FasterWhisperTranscriber` | the `segments` iterator (`.start`, `.end`, `.text`) |

- It sets `last_language` the same way `transcribe` does.
- Empty phrases are skipped. Text is stripped.
- If a backend returns text but no timing, the result is one phrase
  `(0.0, len(audio) / 16000, text)`.
- `transcribe` stays as is. Dictation and live typing do not change.

### Phrase model and assembly (calls.py, pure)

```python
class Phrase(NamedTuple):
    start: float          # seconds from call start
    end: float
    side: Optional[str]   # "mic" | "system" | None (marker or unlabeled)
    text: str
```

`assemble(phrases, labels=None) -> str` replaces today's
`assemble(entries)`:

1. drop phrases with empty text;
2. stable sort by `start`;
3. `drop_echo`;
4. `merge_turns`;
5. format each phrase with `format_line`.

`format_line(sec, text, label=None)`: `[MM:SS] text`, or
`[MM:SS] {label}: text` when `label` is given. `labels` maps a side to its
label (`{"mic": "Я", "system": "Собеседник"}`); a phrase with `side=None`, or a
side missing from `labels`, gets no label.

`drop_echo(phrases, window=1.5, threshold=0.6) -> list[Phrase]`:

- for each `"mic"` phrase, take every `"system"` phrase whose
  `[start - window, end + window]` overlaps the mic phrase's `[start, end]`;
- join their words and compute **coverage**: the share of the mic phrase's
  words found in them, in order (`difflib.SequenceMatcher` over word lists,
  sum of matching block sizes divided by the mic phrase's word count). Only
  runs of at least 2 consecutive words count (`ECHO_MIN_RUN`): echo repeats
  the other party in one piece, while scattered common words («да», «так»,
  «я») would otherwise drop a short real reply said over their speech;
- words are lowercase `\w+` tokens, so punctuation and case do not matter;
- coverage `>= threshold` drops the mic phrase. Everything else is kept.

Coverage, not a symmetric ratio, because segmentation differs between the two
tracks: an echoed mic phrase is often a piece of a longer system phrase, or
spans two of them.

`merge_turns(phrases, max_gap=10.0) -> list[Phrase]`: a phrase is glued to
the previous one when both have the same non-`None` side and
`next.start - prev.end < max_gap`, and the turn is younger than a minute
(`next.start - turn.start < max_len`, `TURN_MAX_SEC = 60`), so a long
monologue becomes several lines, each with its own timestamp. The merged
phrase keeps the first `start`,
the larger `end`, and texts joined with a space. Phrases with `side=None`
(gap markers, unlabeled calls) are never merged and end a turn.

So an unlabeled call, where every chunk is one `side=None` phrase, assembles
exactly as today.

`append_chunk(path, line)` writes the line followed by `"\n"` instead of
`" "`, so the live file during a call has one line per phrase.

### Worker and control loop (voice_type.py)

- `call_start` sets `call_session["labeled"] = (kind == "tap")`. Every call
  job (chunks and stop tails) carries `"labeled"`.
- **Labeled job:** `tr.transcribe_phrases(...)`. The hallucination filter
  (`is_hallucination`) runs on the whole chunk text, as today, not per
  phrase: per phrase it would drop real short replies («Да.», «Ок») because
  it treats any text of 1–2 characters as junk. Each phrase becomes
  `Phrase(job_ts + start, job_ts + end, job["side"], text)` in
  `call_lines[sid]`, and its formatted labeled line goes to the live file.
- **Unlabeled job:** as today, `tr.transcribe(...)` gives one
  `Phrase(ts, ts + len(audio) / 16000, None, text)`.
- **Marker job:** `Phrase(ts, ts, None, marker)`.
- **Finalization:** replacements (`apply_replacements`) are applied to each
  phrase's text, not to the assembled string, so they never touch a label.
  Then
  `calls.assemble(phrases, labels if labeled else None)`. The result goes to
  the file, the clipboard and `calls.add` as today.
- Labels come from i18n at the moment the line is formatted:
  `call.speaker.me` («Я» / «Me») and `call.speaker.them`
  («Собеседник» / «Them»).

### Timeline after a system-audio restart (system_audio.py)

`CombinedCallCapture` gives each side a timestamp from the samples consumed
on that side. When `restart_stream` respawns the system helper, the samples
missed during the gap are never counted, so every later `"system"` phrase
lands earlier than it was said. That already blurs today's chronology and
would break `drop_echo`, which compares times across sides.

Fix: `restart_stream` re-anchors the system side. After a successful restart,
`_consumed["system"]` is raised to the wall-clock time since capture start
(in 16 kHz samples), if it is behind. The capture start is a
`time.monotonic()` value recorded in `start()`. The mic side is not restarted and keeps
its count.

## Errors and limits

- If phrase timing fails (any exception in `transcribe_phrases`), the job
  falls back to `transcribe` and one phrase for the whole chunk, labeled with
  its side. The call is never lost because of labeling.
- Both people talking at once through the speakers: the mic phrase mixes both
  voices, coverage stays low, and it is kept with the label «Я».
- A one-word echo («Да.» from the speakers) is not removed, because a single
  word is never a run of 2+ words; it may appear twice. Accepted: a doubled
  «да» is better than losing the user's own short replies.
- On headphones there are no matching system phrases, so `drop_echo` changes
  nothing.

## Testing

Unit tests (`tests/test_calls.py`, `tests/test_transcriber.py`,
`tests/test_system_audio.py`):

- `format_line` with and without a label;
- `drop_echo`: exact echo dropped; echo that is part of a longer system
  phrase dropped; echo spread over two system phrases dropped; a different
  mic phrase at the same time kept; a similar phrase outside the window kept;
  system phrases never dropped;
- `merge_turns`: same side within the gap merged; gap at the limit not
  merged; side change ends a turn; `side=None` never merged;
- `assemble`: an interleaved two-side example gives the expected dialogue;
  an unlabeled call gives exactly today's output;
- `transcribe_phrases` of each class on fake backend results (sentences,
  segments, text without timing);
- `restart_stream` re-anchors `_consumed["system"]` and never moves it back.

Manual check: a real call with automatic capture, once on headphones and once
on speakers; the transcript reads as a dialogue and has no doubled lines of
the other party.
