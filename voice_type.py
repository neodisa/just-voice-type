#!/usr/bin/env python3
"""
voice_type.py — Just Voice Type: local push-to-talk dictation for macOS (Apple Silicon).

UI:
  • Menubar icon (rumps): 🎙 idle, 🔴 REC (blinks + volume bars),
    ⏳ transcribing, 🚫 paused.
  • Sounds on record start/stop and when text is in (sounds.py).
  • macOS notification with recognized text (--notify).
  • Menu: Pause, Copy last text, Quit.

Run:
    python3 voice_type.py
    python3 voice_type.py --hotkey f19 --model mlx-community/whisper-medium-mlx

macOS permissions (System Settings → Privacy & Security):
  Accessibility / Input Monitoring / Microphone → Terminal (or your launcher).
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Optional

import call_detect
import call_health
import calls
import config
import gestures
import history
import i18n
import languages
import live_typing
import login_item
import menubar_icon
import mic_recovery
import mic_users
import mouse_hotkey
import model_cache
import model_catalog
import notifier
import offer_prompt
import permissions
import polish
import settings_bridge
import settings_model
import sounds
import streaming
import system_audio
import terms
import updates

# единственный источник правды о версии; бампается при каждом релизе
# (тег vX.Y.Z в git должен совпадать)
__version__ = "0.17.1"
RELEASES_URL = "https://github.com/neodisa/just-voice-type/releases"

SAMPLE_RATE = 16_000


# известные галлюцинации Whisper на тишине/шуме
# (модель обучена на YouTube — часто выдаёт фразы из концовок видео)
HALLUCINATIONS = {
    "thank you.",
    "thanks for watching.",
    "thanks for watching!",
    "thank you for watching.",
    "thank you for watching!",
    "thank you.",
    "thanks.",
    "you",
    ".",
    "субтитры подогнал «А.С.»",
    "субтитры сделал dimatorzok",
    "продолжение следует...",
    "редактор субтитров а.семкин корректор а.егорова",
    "продолжение в следующей серии",
}


def is_hallucination(text: str) -> bool:
    t = text.strip().lower().rstrip(".!?")
    if not t:
        return True
    # точное совпадение с известной галлюцинацией
    for h in HALLUCINATIONS:
        if t == h.lower().rstrip(".!?"):
            return True
    # совсем короткий текст из 1-2 символов — почти всегда мусор
    if len(t) <= 2:
        return True
    return False


def _require(pkg: str, pip_name: Optional[str] = None):
    try:
        return __import__(pkg)
    except ImportError as e:
        name = pip_name or pkg
        print(f"\n[!] pip install {name}\n", file=sys.stderr)
        raise SystemExit(1) from e


# ──────────────────────────────────────────────────────────────────────────────
# Утилиты
# ──────────────────────────────────────────────────────────────────────────────


# Сколько фоновых закрытий аудиопотока (Pa_AbortStream/Pa_CloseStream)
# сейчас в полёте на весь процесс — см. Recorder._close_stream_async и
# _drain_stream_teardowns_at_exit.
_stream_teardowns = {"count": 0}
_stream_teardowns_lock = threading.Lock()


def _drain_stream_teardowns_at_exit(timeout: float = 1.0, hard_exit=None) -> bool:
    """Дождаться фоновых закрытий аудиопотока перед выходом из процесса.

    Если дать интерпретатору финализироваться, пока фоновый поток сидит
    внутри Pa_CloseStream, процесс падает с SIGTRAP вместо тихого выхода —
    и пользователь видит «Voice Type quit unexpectedly» на обычном Quit.
    Обычное закрытие успевает за миллисекунды; залипшее не дождётся никогда,
    поэтому по таймауту выходим жёстко, минуя финализацию.

    True — всё закрылось штатно, False — пришлось выйти жёстко.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        with _stream_teardowns_lock:
            if _stream_teardowns["count"] == 0:
                return True
        time.sleep(0.02)
    with _stream_teardowns_lock:
        if _stream_teardowns["count"] == 0:
            return True
    sys.stdout.flush()
    sys.stderr.flush()
    (hard_exit or os._exit)(0)
    return False


_exit_drain_registered = {"done": False}


def _register_exit_drain() -> None:
    """Поставить дренаж на atexit — обязательно ПОСЛЕ импорта sounddevice.

    atexit разбирает обработчики в обратном порядке регистрации, а
    sounddevice ставит свой Pa_Terminate при импорте. Зарегистрируйся
    раньше него — и Pa_Terminate на выходе ляжет поверх ещё живого
    Pa_CloseStream в фоновом потоке, то есть SIGTRAP вместо тихого выхода.
    """
    if _exit_drain_registered["done"]:
        return
    _exit_drain_registered["done"] = True
    atexit.register(_drain_stream_teardowns_at_exit)


def log(msg: str, err: bool = False) -> None:
    """Лог с таймстампом (при запуске из .app stdout/stderr уходят в
    ~/Library/Logs/WhisperFlow/whisper_flow{,.err}.log)."""
    stream = sys.stderr if err else sys.stdout
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=stream, flush=True)


def frontmost_app_pid():
    """PID of the current frontmost application, or None. AppKit is already
    loaded in-process by rumps, so this is a safe, instant read."""
    try:
        from AppKit import NSWorkspace  # type: ignore

        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return int(app.processIdentifier()) if app is not None else None
    except Exception:
        return None


# UNUserNotificationCenter внутри Voice Type.app (клик по уведомлению о
# звонке показывает файл), osascript — вне бандла; см. notifier.py
_notifier = notifier.Notifier(log=log)


def notify(title: str, message: str, reveal: Optional[str] = None) -> None:
    _notifier.notify(title, message, reveal=reveal)


# ──────────────────────────────────────────────────────────────────────────────
# Запись
# ──────────────────────────────────────────────────────────────────────────────


@dataclass
class Recorder:
    sample_rate: int = SAMPLE_RATE
    # None = устройство по умолчанию (системный микрофон); иначе имя/индекс
    # устройства из sounddevice.query_devices() — используется Call Mode для
    # записи с Aggregate Device (свой микрофон + системный звук).
    device: "Optional[str | int]" = None
    # False = как раньше, режем канал до 1 (моно-микрофон). True = берём ВСЕ
    # каналы устройства — для Aggregate Device это даунмиксит микрофон и
    # системный звук в единую моно-дорожку в _to_mono_native.
    all_channels: bool = False

    def __post_init__(self):
        self.sd = _require("sounddevice")
        self.np = _require("numpy")
        _register_exit_drain()
        self._frames: list = []
        self._stream = None
        self._lock = threading.Lock()
        self._recording = False
        self._level: float = 0.0
        # сглаженные пиковые уровни ПО КАЖДОМУ каналу (до даунмикса) — чтобы
        # ловить отвал одного источника звонка (см. call_health.ChannelHealthMonitor)
        self._channel_levels: "list[float]" = []
        # монотонные часы (инъекция ради тестов) + метка последнего кадра из
        # callback — для детекта «зависшего» потока при смене аудио-устройства
        self._clock = time.monotonic
        self._last_frame_ts: Optional[float] = None
        # реальный sample rate микрофона (узнаём при первом старте)
        self._native_sr: Optional[int] = None
        self._native_channels: int = 1
        # аккумулятор снятых кадров в НАТИВНОМ sr (моно float [-1..1]) —
        # сюда сливаются сырые кадры при снятии чанка; отдельно от _frames,
        # чтобы не смешивать форматы (callback пишет int16, а хвост — float)
        self._carry = None
        # поколение стрима. Закрытие стрима может залипнуть в CoreAudio
        # навсегда (см. _close_stream_async), и его колбэк продолжает
        # тикать. Колбэк привязан к поколению — кадры брошенного стрима
        # не попадут в следующую диктовку.
        self._gen = 0
        # висящие abort/close: id → {phase, t0, reported}
        self._teardowns: dict = {}
        self._teardown_seq = 0
        self._teardown_lock = threading.Lock()

    def _make_callback(self, gen: int):
        """Колбэк, привязанный к поколению стрима.

        Если стрим уже брошен (его закрытие висит в CoreAudio), его кадры
        игнорируются: иначе «протухший» стрим досыпал бы чужой звук в уже
        начатую новую диктовку и портил индикатор уровня.
        """

        def _cb(indata, frames, time_info, status):
            if gen != self._gen:
                return
            self._callback(indata, frames, time_info, status)

        return _cb

    def _callback(self, indata, frames, time_info, status):
        if status:
            print(f"[audio] {status}", file=sys.stderr)
        # метка «кадры идут» — ставим всегда; пропажа кадров дольше порога
        # означает зависший/отвалившийся поток (см. seconds_since_last_frame)
        self._last_frame_ts = self._clock()
        try:
            peak = float(self.np.max(self.np.abs(indata))) / 32768.0
            self._level = self._level * 0.6 + peak * 0.4
            self._update_channel_levels(indata)
        except Exception:
            pass
        with self._lock:
            if self._recording:
                self._frames.append(indata.copy())

    def _update_channel_levels(self, indata):
        """EMA пикового уровня по каждому каналу (0..1). Число каналов берём из
        кадра; при смене раскладки просто переинициализируем аккумулятор."""
        arr = self.np.abs(indata.astype(self.np.float64))
        if arr.ndim == 2:
            peaks = arr.max(axis=0) / 32768.0
        else:
            peaks = self.np.array([arr.max() / 32768.0])
        n = len(peaks)
        if len(self._channel_levels) != n:
            self._channel_levels = [0.0] * n
        for i in range(n):
            self._channel_levels[i] = (
                self._channel_levels[i] * 0.6 + float(peaks[i]) * 0.4
            )

    @property
    def channel_levels(self) -> "list[float]":
        return list(self._channel_levels)

    def seconds_since_last_frame(self, now: "Optional[float]" = None) -> float:
        """Сколько прошло с последнего кадра из callback. inf — если кадров
        ещё не было. При живом потоке ~длина одного буфера; большое значение =
        поток встал (устройство пропало/сменилось)."""
        if self._last_frame_ts is None:
            return float("inf")
        if now is None:
            now = self._clock()
        return now - self._last_frame_ts

    def _detect_native_params(self):
        """Берём указанное (или дефолтное) входное устройство и его нативные
        параметры."""
        try:
            device = self.device if self.device is not None else self.sd.default.device[0]
            info = self.sd.query_devices(device)
            native_sr = int(info.get("default_samplerate", 48000))
            max_in = int(info.get("max_input_channels", 1))
            # all_channels=True (Call Mode): берём ВСЕ каналы устройства —
            # _to_mono_native их усреднит в одну дорожку. Иначе, как раньше,
            # режем до моно.
            channels = max_in if self.all_channels else (1 if max_in >= 1 else max_in)
            print(f"[i] device: {info['name']}, sr={native_sr}, ch={channels}")
            return native_sr, channels
        except Exception as e:
            print(f"[!] could not detect device parameters: {e}", file=sys.stderr)
            return 48000, 1

    def _close_stream_async(self, stream):
        """Закрыть стрим в отдельном потоке и не ждать его.

        Pa_AbortStream/Pa_CloseStream на CoreAudio умеют вставать намертво
        (смена аудио-устройства, выход из сна, занятый HAL-лок). Раньше это
        вешало control_loop: звук уже был снят с буфера, но stop() не
        возвращался — записанный текст терялся, и приложение больше не
        писало до перезапуска. Теперь блокирующая часть уезжает в фон:
        stop() отдаёт аудио сразу, а зависший поток висит сам по себе
        (лишний зомби-поток дешевле потерянной диктовки).
        """
        with self._teardown_lock:
            self._teardown_seq += 1
            tid = self._teardown_seq
            self._teardowns[tid] = {
                "phase": "abort", "t0": time.time(), "reported": False,
            }
        with _stream_teardowns_lock:
            _stream_teardowns["count"] += 1

        def _teardown():
            try:
                try:
                    stream.abort()
                except Exception:
                    pass
                with self._teardown_lock:
                    entry = self._teardowns.get(tid)
                    if entry is not None:
                        entry["phase"] = "close"
                        entry["t0"] = time.time()
                try:
                    stream.close()
                except Exception:
                    pass
            finally:
                with self._teardown_lock:
                    self._teardowns.pop(tid, None)
                with _stream_teardowns_lock:
                    _stream_teardowns["count"] -= 1

        threading.Thread(
            target=_teardown, daemon=True, name="audio-teardown"
        ).start()

    def _wait_teardowns(self, timeout: float) -> bool:
        """Подождать не дольше timeout, пока фоновые abort/close добьются
        своего. True — всё закрылось (значит PortAudio можно честно
        переинициализировать), False — что-то ещё висит."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._teardown_lock:
                if not self._teardowns:
                    return True
            time.sleep(0.02)
        with self._teardown_lock:
            return not self._teardowns

    def stuck_teardown(self, older_than: float = 5.0):
        """Самое долгое незакрытое abort/close старше older_than секунд —
        (phase, seconds) или None. Один и тот же случай отдаётся один раз,
        чтобы watchdog не спамил в лог."""
        now = time.time()
        with self._teardown_lock:
            for entry in self._teardowns.values():
                age = now - entry["t0"]
                if age > older_than and not entry["reported"]:
                    entry["reported"] = True
                    return entry["phase"], age
        return None

    def oldest_teardown_age(self, now: "Optional[float]" = None) -> "Optional[float]":
        """Сколько висит самое старое незакрытое abort/close (None — ничего
        не висит). В отличие от stuck_teardown не «съедает» разовый отчёт —
        это вход для решения о самоперезапуске (mic_recovery)."""
        if now is None:
            now = time.time()
        with self._teardown_lock:
            if not self._teardowns:
                return None
            return max(now - e["t0"] for e in self._teardowns.values())

    def _reinit_portaudio(self):
        """Перезапуск PortAudio внутри процесса.

        CoreAudio-бэкенд PortAudio со временем «протухает» (смена аудио-устройств,
        сон системы, много открытий потока) и InputStream перестаёт открываться
        (ошибки -9986 / AUHAL -10851). Раньше спасал только перезапуск всего
        приложения. Тут делаем то же самое точечно: terminate + initialize
        сбрасывает контекст PortAudio, а сброс кэша устройства заставляет заново
        определить текущий дефолтный микрофон.
        """
        if self._stream is not None:
            stream, self._stream = self._stream, None
            self._gen += 1
            self._close_stream_async(stream)
        # Pa_Terminate поверх висящего Pa_CloseStream — это краш процесса,
        # поэтому пока закрытие в полёте, ограничиваемся сбросом кэша
        # устройства.
        with self._teardown_lock:
            pending = bool(self._teardowns)
        if pending:
            log(
                "[audio] PortAudio reinit skipped — stream teardown still in "
                "flight (CoreAudio hung)",
                err=True,
            )
        else:
            try:
                self.sd._terminate()
            except Exception:
                pass
            try:
                self.sd._initialize()
            except Exception as e:
                print(f"[!] reinit PortAudio: {e}", file=sys.stderr)
        self._native_sr = None
        self._native_channels = 1

    def _try_open(self) -> bool:
        if self._native_sr is None:
            self._native_sr, self._native_channels = self._detect_native_params()
        # стратегия открытия: сначала native sr, потом 16000, потом без указания
        fallback_ch = self._native_channels if self.all_channels else 1
        self._gen += 1
        gen = self._gen
        tried = []
        for sr, ch in [
            (self._native_sr, self._native_channels),
            (16000, fallback_ch),
            (44100, fallback_ch),
            (None, None),  # пусть PortAudio сам решит
        ]:
            stream = None
            try:
                kwargs = {"dtype": "int16", "callback": self._make_callback(gen)}
                if sr is not None:
                    kwargs["samplerate"] = sr
                if ch is not None:
                    kwargs["channels"] = ch
                if self.device is not None:
                    kwargs["device"] = self.device
                stream = self.sd.InputStream(**kwargs)
                stream.start()
                self._stream = stream
                actual_sr = int(stream.samplerate)
                self._native_sr = actual_sr
                if stream.channels:
                    self._native_channels = int(stream.channels)
                log(f"[i] stream opened: sr={actual_sr}, ch={self._native_channels}")
                return True
            except Exception as e:
                # стрим мог успеть открыться и упасть на start() — такой
                # брошенный audio unit как раз и «протухает» со временем
                if stream is not None:
                    self._close_stream_async(stream)
                tried.append(f"sr={sr},ch={ch}: {e}")
                continue
        log("[!] failed to open microphone: " + "; ".join(tried), err=True)
        return False

    def restart_stream(self) -> bool:
        """Переоткрыть поток на ТОМ ЖЕ устройстве, не теряя накопленный хвост
        (_carry) — авто-восстановление звонка при смене аудио-маршрутизации
        (наушники) или «протухшем» CoreAudio, без остановки записи.

        Возвращает True, если поток снова открыт. `_carry` и файл транскрипта
        не трогаем — потеряется лишь короткий фрагмент, пока поток был закрыт.
        """
        with self._lock:
            stream = self._stream
            self._stream = None
            # запись продолжается, поэтому брошенный стрим надо заглушить
            # немедленно: иначе его колбэк досыпал бы звук в звонок
            self._gen += 1
        if stream is not None:
            # закрываем в фоне: именно здесь CoreAudio и залипает — при
            # смене маршрутизации, ради которой мы и переоткрываемся
            self._close_stream_async(stream)
            # но обычному, быстрому закрытию даём чуть-чуть времени: тогда
            # _reinit_portaudio отработает полностью, а не пропустит
            # Pa_Terminate из-за ещё живого фонового потока
            self._wait_teardowns(1.5)
        self._reinit_portaudio()
        ok = self._try_open()
        if ok:
            # свежий отсчёт, чтобы детектор «стойла» не сработал повторно до
            # первого кадра нового потока
            self._last_frame_ts = self._clock()
        return ok

    def start(self):
        with self._lock:
            if self._recording:
                return
            self._frames = []
            self._carry = None
            self._recording = True
            # базовый отсчёт «стойла»: если после старта кадры так и не пойдут
            # в течение CALL_STALL_SEC — это реальный сбой, а не то, что мы
            # спросили слишком рано
            self._last_frame_ts = self._clock()
        # Пытаемся открыть; если не вышло — переинициализируем PortAudio и
        # пробуем ещё раз (это лечит «протухший» аудио-контекст без рестарта app).
        if self._try_open():
            return
        log("[i] reinitializing PortAudio and retrying...", err=True)
        self._reinit_portaudio()
        if self._try_open():
            return
        self._recording = False
        with self._teardown_lock:
            pending = bool(self._teardowns)
        if pending:
            raise RuntimeError(
                "microphone busy: CoreAudio is still tearing down the previous "
                "stream — restart Voice Type if this repeats"
            )
        raise RuntimeError("failed to open microphone even after PortAudio reinit")

    def _to_mono_native(self, raw):
        """Сырые кадры (int16, моно/стерео) → float [-1..1] моно, нативный sr."""
        if raw.ndim == 2 and raw.shape[1] > 1:
            raw = raw.mean(axis=1)
        elif raw.ndim == 2:
            raw = raw[:, 0]
        return raw.astype(self.np.float32) / 32768.0

    def _resample_16k(self, audio_native):
        """float-моно нативный sr → float32-моно 16кГц (общий хелпер streaming)."""
        return streaming.resample_to_16k(audio_native, self._native_sr or SAMPLE_RATE)

    def _drain_frames_locked(self):
        """Слить сырые кадры из callback в _carry (нативный моно float).
        Вызывать под self._lock."""
        if self._frames:
            raw = self.np.concatenate(self._frames, axis=0)
            self._frames = []
            mono = self._to_mono_native(raw)
            if self._carry is None or len(self._carry) == 0:
                self._carry = mono
            else:
                self._carry = self.np.concatenate([self._carry, mono], axis=0)

    def take_chunk(
        self,
        min_sec: float,
        target_sec: float,
        hard_max_sec: float,
    ):
        """Если накоплено >= min_sec — отрезать префикс до тихой точки и вернуть
        его как float32-моно 16кГц; хвост остаётся в буфере. Иначе None.

        Позволяет транскрибировать длинную диктовку по кускам, пока она идёт.
        """
        import streaming

        src_sr = self._native_sr or SAMPLE_RATE
        with self._lock:
            if not self._recording:
                return None
            self._drain_frames_locked()
            carry = self._carry
            if carry is None or len(carry) / src_sr < min_sec:
                return None
            split = streaming.find_split_point(carry, src_sr, target_sec=target_sec)
            hard = int(hard_max_sec * src_sr)
            if split > hard:  # паузы всё нет — режем принудительно
                split = hard
            split = max(1, min(split, len(carry)))
            prefix_native = carry[:split]
            self._carry = carry[split:]
        return self._resample_16k(prefix_native)

    def drain_16k(self):
        """Слить весь накопленный звук как float32-моно 16кГц и очистить буфер.
        Для микса с системным звуком (CombinedCallCapture) — сырой слив без
        поиска тихой точки; резку на чанки делает объединённый поток."""
        with self._lock:
            if not self._recording:
                return self.np.empty(0, dtype=self.np.float32)
            self._drain_frames_locked()
            carry = self._carry
            self._carry = None
        if carry is None or len(carry) == 0:
            return self.np.empty(0, dtype=self.np.float32)
        return self._resample_16k(carry)

    def stop(self):
        """Останавливает запись и возвращает остаток как float32-моно 16кГц
        (или None, если он слишком короткий/тихий)."""
        with self._lock:
            if not self._recording:
                return None
            self._recording = False
            self._drain_frames_locked()
            carry = self._carry
            self._carry = None
        if self._stream is not None:
            # Аудио уже снято с буфера выше, так что закрытие стрима нам
            # больше не нужно синхронно — а зависнуть в CoreAudio оно может
            # навсегда. Отдаём его фоновому потоку и возвращаем текст.
            stream, self._stream = self._stream, None
            self._gen += 1  # колбэк брошенного стрима больше не пишет
            self._close_stream_async(stream)
        if carry is None or len(carry) == 0:
            return None

        src_sr = self._native_sr or SAMPLE_RATE
        duration = len(carry) / src_sr
        if duration < 0.3:
            print("[·] Too short (<0.3s)")
            return None

        audio_f = self._resample_16k(carry)

        # ── защита от «Thank you»-галлюцинации Whisper ────────────────────
        # Если в остатке фактически только тишина — не отправляем на модель.
        try:
            rms = float(self.np.sqrt(self.np.mean(audio_f * audio_f)))
            peak = float(self.np.max(self.np.abs(audio_f)))
        except Exception:
            rms = 0.0
            peak = 0.0

        log(f"[a] длительность={duration:.2f}s, RMS={rms:.4f}, peak={peak:.4f}")

        if rms < 0.003 and peak < 0.02:
            print("[·] Silence — skipping (guard against 'Thank you' hallucination)")
            return None

        return audio_f

    @property
    def level(self) -> float:
        return self._level

    @property
    def is_recording(self) -> bool:
        return self._recording


# ──────────────────────────────────────────────────────────────────────────────
# Транскрипция
# ──────────────────────────────────────────────────────────────────────────────


def load_wav_16k(wav_path: str):
    """Read a WAV into a float32 mono 16 kHz numpy array WITHOUT ffmpeg.

    Recording is already 16 kHz, but resample linearly if the source differs.
    Keeps the app fully offline/self-contained (no ffmpeg in the .app PATH).
    """
    import wave as _wave

    import numpy as _np

    with _wave.open(wav_path, "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())

    if sw == 2:
        a = _np.frombuffer(raw, dtype=_np.int16).astype(_np.float32) / 32768.0
    elif sw == 4:
        a = _np.frombuffer(raw, dtype=_np.int32).astype(_np.float32) / 2147483648.0
    else:  # 8-bit unsigned
        a = _np.frombuffer(raw, dtype=_np.uint8).astype(_np.float32) / 128.0 - 1.0

    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)

    if sr != 16000 and len(a) > 1:
        new_len = int(round(len(a) * 16000 / sr))
        a = _np.interp(
            _np.linspace(0, len(a), new_len, endpoint=False),
            _np.arange(len(a)),
            a,
        )
    return a.astype(_np.float32)


# ──────────────────────────────────────────────────────────────────────────────
# Память MLX
# ──────────────────────────────────────────────────────────────────────────────
# MLX не отдаёт освобождённые Metal-буферы системе, а держит их в кэше, лимит
# которого по умолчанию — «recommended working set» устройства (на этой машине
# ~23 ГБ). Кэш заводит отдельную запись под каждый новый размер буфера и никогда
# не сжимается, поэтому за день диктовок footprint процесса уползает в десятки
# гигабайт при ~1.2 ГБ реально живых весов. Замер на одном и том же пути
# (24 чанка 3–30 с, parakeet-v3): без лимита — 5250 МБ и медиана 129 мс,
# с лимитом + чисткой на простое — 1607 МБ и медиана 128 мс. То есть память
# втрое меньше, а на скорость распознавания это не влияет.
MLX_CACHE_LIMIT_BYTES = 256 * 1024 * 1024

# probed=False — mlx.core ещё не пробовали импортировать; дальше mx или None.
_mlx_holder: dict = {"probed": False, "mx": None}


def _mlx():
    """mlx.core или None, если MLX не установлен (faster-whisper-сборка).
    Результат кэшируем — trim_mlx_cache зовут после каждой работы воркера."""
    if not _mlx_holder["probed"]:
        try:
            import mlx.core as mx  # type: ignore
        except ImportError:
            mx = None
        _mlx_holder["mx"] = mx
        _mlx_holder["probed"] = True
    return _mlx_holder["mx"]


def limit_mlx_cache(limit_bytes: int = MLX_CACHE_LIMIT_BYTES) -> None:
    """Ограничить кэш буферов MLX. Best-effort, наверх не бросает."""
    mx = _mlx()
    if mx is None:
        return
    try:
        mx.set_cache_limit(limit_bytes)
    except Exception as e:
        print(f"[!] mlx set_cache_limit failed: {e}", file=sys.stderr)


def trim_mlx_cache() -> None:
    """Вернуть кэшированные Metal-буферы системе. Зовём на простое воркера —
    между диктовками кэш не нужен, а footprint падает на гигабайты."""
    mx = _mlx()
    if mx is None:
        return
    try:
        mx.clear_cache()
    except Exception as e:
        print(f"[!] mlx clear_cache failed: {e}", file=sys.stderr)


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


class MLXTranscriber:
    def __init__(self, model: str, language: Optional[str]):
        try:
            from mlx_whisper import transcribe  # type: ignore
        except ImportError as e:
            print("\n[!] pip install mlx-whisper\n", file=sys.stderr)
            raise SystemExit(1) from e
        self._transcribe = transcribe
        self.model = model
        # None = автоопределение
        self.language = language
        # язык последней транскрипции (детект Whisper) — нужен полировщику,
        # чтобы LLM не переводила текст, когда выбран режим Auto
        self.last_language: Optional[str] = None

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

    def warm_up(self) -> None:
        """Прогоняем 0.5с тишины через модель: mlx_whisper грузит веса лениво,
        и без прогрева первая диктовка платит загрузку + компиляцию
        Metal-кернелов (ощущается как «зависло»). Best-effort, не кидает."""
        import numpy as np

        try:
            self.transcribe(np.zeros(SAMPLE_RATE // 2, dtype=np.float32), language="en")
        except Exception as e:
            print(f"[!] whisper warm-up failed: {e}", file=sys.stderr)


class FasterWhisperTranscriber:
    def __init__(self, model: str, language: Optional[str]):
        try:
            from faster_whisper import WhisperModel  # type: ignore
        except ImportError as e:
            print("\n[!] pip install faster-whisper\n", file=sys.stderr)
            raise SystemExit(1) from e
        self._model = WhisperModel(model, device="cpu", compute_type="int8")
        self.model = model
        self.language = language
        self.last_language: Optional[str] = None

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

    def warm_up(self) -> None:
        """Прогрев декодера на 0.5с тишины (веса уже загружены в __init__)."""
        import numpy as np

        try:
            self.transcribe(np.zeros(SAMPLE_RATE // 2, dtype=np.float32), language="en")
        except Exception as e:
            print(f"[!] whisper warm-up failed: {e}", file=sys.stderr)


class ParakeetTranscriber:
    """NVIDIA Parakeet-TDT-0.6b-v3 via parakeet-mlx — fast, multilingual
    (auto-detects; supports ru/uk/en among 25 European languages)."""

    def __init__(self, model: str, language: Optional[str]):
        try:
            from parakeet_mlx import from_pretrained  # type: ignore
        except ImportError as e:
            print("\n[!] pip install parakeet-mlx\n", file=sys.stderr)
            raise SystemExit(1) from e
        self._model = from_pretrained(model)
        self.model = model
        self.language = language
        self.last_language: Optional[str] = None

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

    def warm_up(self) -> None:
        """Run 0.5s of silence through the model to load weights + compile
        Metal kernels off the first real dictation. Best-effort, never raises."""
        import numpy as np

        try:
            self.transcribe(np.zeros(SAMPLE_RATE // 2, dtype=np.float32), language="en")
        except Exception as e:
            print(f"[!] parakeet warm-up failed: {e}", file=sys.stderr)


def transcriber_class_for(model_id: str, engine: str) -> type:
    """Pick the transcriber class by model id. A model id containing
    "parakeet" (case-insensitive) always routes to ParakeetTranscriber
    regardless of engine; otherwise the mlx/faster engine flag decides the
    Whisper backend."""
    if "parakeet" in model_id.lower():
        return ParakeetTranscriber
    return MLXTranscriber if engine == "mlx" else FasterWhisperTranscriber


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


# ──────────────────────────────────────────────────────────────────────────────
# Вставка
# ──────────────────────────────────────────────────────────────────────────────


def copy_to_clipboard(text: str) -> None:
    p = subprocess.Popen(["pbcopy"], stdin=subprocess.PIPE)
    p.communicate(text.encode("utf-8"))


def read_clipboard() -> str:
    try:
        return subprocess.check_output(["pbpaste"]).decode("utf-8", errors="ignore")
    except Exception:
        return ""


_PASTE_CODE = (
    "import Quartz\n"
    "d = Quartz.CGEventCreateKeyboardEvent(None, 9, True)\n"   # 'v' down
    "Quartz.CGEventSetFlags(d, Quartz.kCGEventFlagMaskCommand)\n"
    "Quartz.CGEventPost(Quartz.kCGHIDEventTap, d)\n"
    "u = Quartz.CGEventCreateKeyboardEvent(None, 9, False)\n"  # 'v' up
    "Quartz.CGEventSetFlags(u, Quartz.kCGEventFlagMaskCommand)\n"
    "Quartz.CGEventPost(Quartz.kCGHIDEventTap, u)\n"
)


# Печатальщик для live typing: символы уходят как нажатия клавиш (unicode-
# строка в CGEvent), по символу на событие — так их принимают и Electron, и
# терминал. Источник событий «приватный», флаги обнулены: иначе зажатый
# хоткей (Right Option) примешивался бы к печатаемому — в терминале с
# «Option as Meta» это escape-последовательности вместо букв.
_TYPE_CODE = (
    "import json, sys, time\n"
    "import Quartz\n"
    "src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)\n"
    "def post(text):\n"
    "    for ch in text:\n"
    "        n = len(ch.encode('utf-16-le')) // 2\n"
    "        for down in (True, False):\n"
    "            e = Quartz.CGEventCreateKeyboardEvent(src, 0, down)\n"
    "            Quartz.CGEventKeyboardSetUnicodeString(e, n, ch)\n"
    "            Quartz.CGEventSetFlags(e, 0)\n"
    "            Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)\n"
    "        time.sleep(0.002)\n"
    "for line in sys.stdin:\n"
    "    try:\n"
    "        post(json.loads(line))\n"
    "    except Exception as ex:\n"
    "        print(f'[typer] {ex}', file=sys.stderr, flush=True)\n"
)


class KeyTyper:
    """Долгоживущий подпроцесс, печатающий текст в активное поле.

    Отдельный процесс — по той же причине, что и paste_via_cmd_v (синтез
    событий рядом со слушателем клавиш и MLX роняет приложение), а
    долгоживущий — потому что при печати по ходу речи текст приходит
    кусками каждые полсекунды, и запускать python на каждый кусок дорого.
    Тот же подписанный python → та же TCC-личность (Accessibility).
    """

    def __init__(self, spawn=None):
        self._spawn = spawn or self._default_spawn
        self._proc = None
        self._lock = threading.Lock()

    @staticmethod
    def _default_spawn():
        return subprocess.Popen(
            [sys.executable, "-c", _TYPE_CODE],
            stdin=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    def type_text(self, text: str) -> bool:
        """Отправить текст на печать. False — печатальщик не запускается."""
        if not text:
            return True
        # перевод строки в чате = «отправить»: никогда не печатаем его
        line = json.dumps(text.replace("\n", " "), ensure_ascii=False) + "\n"
        with self._lock:
            for _ in range(2):  # один перезапуск, если процесс умер
                try:
                    if self._proc is None or self._proc.poll() is not None:
                        self._proc = self._spawn()
                    self._proc.stdin.write(line)
                    self._proc.stdin.flush()
                    return True
                except (OSError, ValueError):
                    self._proc = None
            return False


def paste_via_cmd_v() -> None:
    """Эмулируем Cmd+V в ОТДЕЛЬНОМ подпроцессе через Quartz CGEvent.

    Почему так:
      • pynput.Controller в этом же процессе (рядом с активным слушателем и
        MLX/Metal) роняет приложение;
      • osascript→System Events в фоновом (launchd) процессе молча отклоняется,
        т.к. macOS не показывает запрос Automation фоновым процессам.
    Подпроцесс изолирован (не уронит app), а CGEvent требует только
    Accessibility — то же право, что и у хоткея. Automation не нужен.
    Подпроцесс — та же подписанная копия python, поэтому TCC-личность совпадает.
    """
    subprocess.run(
        [sys.executable, "-c", _PASTE_CODE],
        check=False,
    )


_AX_INSERT_CODE = (
    "import sys\n"
    "from ApplicationServices import (\n"
    "    AXUIElementCreateSystemWide,\n"
    "    AXUIElementCreateApplication,\n"
    "    AXUIElementCopyAttributeValue,\n"
    "    AXUIElementSetAttributeValue,\n"
    "    kAXFocusedUIElementAttribute,\n"
    "    kAXSelectedTextAttribute,\n"
    ")\n"
    "text = sys.stdin.buffer.read().decode('utf-8')\n"
    "target_pid = int(sys.argv[1]) if len(sys.argv) > 1 else 0\n"
    "def set_on(el):\n"
    "    return AXUIElementSetAttributeValue(el, kAXSelectedTextAttribute, text) == 0\n"
    "try:\n"
    "    cur_pid = -1\n"
    "    try:\n"
    "        from AppKit import NSWorkspace\n"
    "        app = NSWorkspace.sharedWorkspace().frontmostApplication()\n"
    "        cur_pid = int(app.processIdentifier()) if app is not None else -1\n"
    "    except Exception:\n"
    "        cur_pid = -1\n"
    "    if target_pid > 0 and target_pid != cur_pid:\n"
    "        app_el = AXUIElementCreateApplication(target_pid)\n"
    "        err, focused = AXUIElementCopyAttributeValue(app_el, kAXFocusedUIElementAttribute, None)\n"
    "        if err == 0 and focused is not None and set_on(focused):\n"
    "            sys.exit(0)\n"
    "        sys.stderr.write('focus changed; background insert failed')\n"
    "        sys.exit(3)\n"
    "    sw = AXUIElementCreateSystemWide()\n"
    "    err, focused = AXUIElementCopyAttributeValue(sw, kAXFocusedUIElementAttribute, None)\n"
    "    if err == 0 and focused is not None and set_on(focused):\n"
    "        sys.exit(0)\n"
    "    sys.stderr.write('insert failed on frontmost (err=%s)' % err)\n"
    "    sys.exit(1)\n"
    "except Exception as e:\n"
    "    sys.stderr.write(repr(e))\n"
    "    sys.exit(1)\n"
)


def insert_via_ax(text: str, target_pid: "Optional[int]" = None) -> str:
    """Insert `text` into the focused field via the macOS Accessibility API,
    WITHOUT touching the clipboard. Returns a status:

      "ok"             — inserted (into the frontmost focus, or silently into the
                         original app's field when focus had moved away).
      "history_only"   — the user switched to another app and the background
                         insert into the original app failed; caller must NOT
                         steal focus or paste elsewhere (text stays in history).
      "paste_fallback" — insertion failed while the target app is still frontmost
                         (or unknown); caller should fall back to clipboard+Cmd+V.

    `target_pid` is the app that was frontmost when dictation started (from
    frontmost_app_pid()). Runs in the signed-python subprocess pattern; the pid is
    passed as argv, text on stdin. Any failure/timeout -> "paste_fallback".
    """
    if not text:
        return "paste_fallback"
    try:
        r = subprocess.run(
            [sys.executable, "-c", _AX_INSERT_CODE, str(target_pid or 0)],
            input=text.encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=2.0,
        )
        if r.returncode == 0:
            return "ok"
        reason = (r.stderr or b"").decode("utf-8", "ignore").strip()
        tail = reason.splitlines()[-1] if reason else ""
        if r.returncode == 3:
            print(f"[i] AX: target window changed, kept in history: {tail}",
                  file=sys.stderr)
            return "history_only"
        print(f"[i] AX insert failed (falling back to paste): {tail}",
              file=sys.stderr)
        return "paste_fallback"
    except Exception as e:
        print(f"[!] AX insert failed: {e}", file=sys.stderr)
        return "paste_fallback"


def deliver_text(
    text: str,
    do_paste: bool,
    restore_clipboard: bool,
    insert_mode: str = "paste",
    target_pid: "Optional[int]" = None,
) -> None:
    """
    0) В режиме insert_mode="ax" сначала пробуем прямую AX-вставку в поле
       (в исходное приложение по target_pid, если фокус ушёл). Успех — выходим,
       буфер не трогаем; history_only — уведомляем и выходим; paste_fallback —
       идём по пути 1–3 ниже.
    1) Кладём текст в буфер обмена и гарантируем, что он там остаётся.
       Можно в любой момент вставить Cmd+V вручную в любое поле.
    2) Опционально эмулируем Cmd+V, чтобы вставилось автоматически в активное окно.
    3) Восстанавливаем прежний буфер через 0.4с, если restore_clipboard=True ИЛИ
       insert_mode="ax" (в AX-режиме диктовка никогда не затирает буфер надолго).
    """
    if not text:
        return
    # AX mode: try direct Accessibility insertion first (no clipboard touched).
    if do_paste and insert_mode == "ax":
        status = insert_via_ax(text, target_pid)
        if status == "ok":
            return
        if status == "history_only":
            # User moved to another app and background insert failed. Per design,
            # don't steal focus or paste into the wrong window — it's in history.
            notify("Voice Type", "Saved to history — target window changed")
            return
        # status == "paste_fallback": fall through to clipboard+Cmd+V below.
    # In AX mode the paste fallback must not clobber the clipboard, so restore
    # regardless of the restore_clipboard flag. Plain paste mode is unchanged.
    restore = restore_clipboard or (insert_mode == "ax")
    previous = read_clipboard() if restore else None
    copy_to_clipboard(text)
    # подтверждаем что положилось
    placed = read_clipboard()
    if placed.strip() != text.strip():
        # некоторые приложения держат буфер — пробуем ещё раз через секунду
        time.sleep(0.1)
        copy_to_clipboard(text)
    if do_paste:
        time.sleep(0.05)
        paste_via_cmd_v()
    if restore and previous is not None:
        def _restore():
            time.sleep(0.4)
            copy_to_clipboard(previous)

        threading.Thread(target=_restore, daemon=True).start()


# ──────────────────────────────────────────────────────────────────────────────
# Хоткеи
# ──────────────────────────────────────────────────────────────────────────────


def parse_hotkey(name: str):
    mouse = mouse_hotkey.parse(name)
    if mouse is not None:
        return mouse  # mouse4 / mouse5 — токен кнопки мыши
    keyboard = _require("pynput.keyboard", "pynput").keyboard  # type: ignore
    name = name.lower().strip()
    aliases = {
        "right_option": keyboard.Key.alt_r,
        "ralt": keyboard.Key.alt_r,
        "right_alt": keyboard.Key.alt_r,
        "left_option": keyboard.Key.alt_l,
        "lalt": keyboard.Key.alt_l,
        "left_alt": keyboard.Key.alt_l,
        "fn": getattr(keyboard.Key, "fn", None),
        "right_shift": keyboard.Key.shift_r,
        "left_shift": keyboard.Key.shift_l,
        "right_ctrl": keyboard.Key.ctrl_r,
        "left_ctrl": keyboard.Key.ctrl_l,
        "right_cmd": keyboard.Key.cmd_r,
        "left_cmd": keyboard.Key.cmd_l,
    }
    if name in aliases and aliases[name] is not None:
        return aliases[name]
    if name.startswith("f") and name[1:].isdigit():
        key = getattr(keyboard.Key, name, None)
        if key is not None:
            return key
    raise ValueError(f"Unknown hotkey: {name}")


def _hotkey_vk(key) -> Optional[int]:
    """Виртуальный keycode pynput-клавиши (Key.alt_r → 61) или None."""
    vk = getattr(key, "vk", None)
    if vk is None:
        vk = getattr(getattr(key, "value", None), "vk", None)
    return vk if isinstance(vk, int) else None


def _key_is_down(vk: int) -> Optional[bool]:
    """Физически ли клавиша нажата прямо сейчас (опрос HID через Quartz).

    Это независимый от event tap источник правды: даже если событие
    отпускания потерялось (secure input, отключённый tap), здесь видно
    реальное состояние. None = проверить не удалось.
    """
    try:
        from Quartz import (
            CGEventSourceKeyState,
            kCGEventSourceStateHIDSystemState,
        )

        return bool(CGEventSourceKeyState(kCGEventSourceStateHIDSystemState, vk))
    except Exception:
        return None


def _hotkey_is_down(key) -> Optional[bool]:
    """Нажата ли сейчас клавиша или кнопка мыши хоткея (опрос HID).
    None — проверить не удалось, тогда watchdog этой клавише не верит."""
    if mouse_hotkey.is_mouse(key):
        return mouse_hotkey.button_is_down(key.number)
    vk = _hotkey_vk(key)
    return _key_is_down(vk) if vk is not None else None


# ──────────────────────────────────────────────────────────────────────────────
# Главное приложение: rumps menubar
# ──────────────────────────────────────────────────────────────────────────────


def ensure_accessibility(prompt: bool = True) -> bool:
    """Проверить (и при необходимости запросить) доступ к Accessibility.

    Хоткей через pynput использует Quartz event tap, которому нужен доступ
    в System Settings → Privacy & Security → Accessibility. При prompt=True
    macOS покажет диалог и добавит приложение в список — останется включить
    галочку. Возвращает True, если доступ уже выдан.
    """
    try:
        from ApplicationServices import (
            AXIsProcessTrustedWithOptions,
            kAXTrustedCheckOptionPrompt,
        )

        opts = {kAXTrustedCheckOptionPrompt: bool(prompt)}
        return bool(AXIsProcessTrustedWithOptions(opts))
    except Exception as e:  # pragma: no cover
        print(f"[!] Accessibility check failed: {e}", file=sys.stderr)
        return True  # не блокируем запуск


def apply_replacements(text: str, rules: "dict") -> str:
    """Replace user-defined terms in `text`: whole-word, case-insensitive,
    single pass. `rules` maps heard-form -> wanted-form. Output is the literal
    wanted value; a rule's output is never re-scanned by another rule.
    Declined forms of a dictionary-form key are matched too (see terms.py).
    """
    return terms.apply(text, rules)


def polish_text_safe(polisher, text, mode, language, vocabulary):
    """Polish wrapper that can never raise — returns raw text on any failure."""
    try:
        return polisher.polish(text, mode, language=language, vocabulary=vocabulary)
    except Exception as e:
        print(f"[!] polish_text_safe: {e}", file=sys.stderr)
        return text


def run_app(args):
    rumps = _require("rumps")
    # rumps.App.run() иначе подключает процесс к устаревшему
    # NSUserNotificationCenter, а usernoted не пускает старый и новый центр в
    # одно приложение («You can't mix modern clients with legacy clients»).
    # Уведомления rumps нам не нужны — все идут через notifier.py.
    # (rumps.notifications — декоратор; флаг живёт в модуле с тем же именем.)
    sys.modules["rumps.notifications"]._ENABLED = False
    keyboard = _require("pynput.keyboard", "pynput").keyboard  # type: ignore

    # err.log однажды разросся до 145 МБ из-за ошибки в watchdog — держим
    # логи в разумных пределах (последние 2 МБ, если файл больше 20 МБ)
    mic_recovery.trim_app_logs()
    if os.environ.get(mic_recovery.ENV_KEY):
        log(f"[recovery] relaunch history: {os.environ[mic_recovery.ENV_KEY]}")

    # Разрешения: статусы при запуске (для «нужен перезапуск») и текущие.
    # Системные диалоги больше не всплывают сами — их вызывают кнопки на
    # странице «Разрешения», которая откроется на первом тике, если чего-то
    # не хватает. Без хелпера окна настроек — как раньше: диалоги сразу.
    perm_start = permissions.check_all()
    perm_ctx = {"start": perm_start, "now": dict(perm_start), "checked_at": time.time(),
                "launch_done": False, "launch_tries": 0, "launch_next": 0.0,
                "auth_at": 0.0, "resume": False}
    # перезапуск посреди прохода по странице «Разрешения» (macOS «Закрыть и
    # открыть снова» или наша кнопка): маркер читаем один раз и удаляем
    perm_flow_path = os.path.join(config.config_dir(), "perm-flow")
    perm_ctx["resume"] = permissions.take_flow(perm_flow_path, time.time(), log=log)
    if perm_ctx["resume"]:
        log("[perm] restart in the middle of the permissions flow: reopening the page")
    _missing = permissions.missing_required(perm_start)
    if _missing:
        log(f"[!] missing permissions: {', '.join(_missing)}", err=True)
    perm_prompts_at_start = settings_bridge.helper_path() is None
    if perm_prompts_at_start:
        ensure_accessibility(prompt=True)

    recorder = Recorder()

    # до загрузки любых моделей: не даём MLX копить Metal-буферы гигабайтами
    limit_mlx_cache()

    transcriber_holder: dict = {"obj": None, "loading": False, "cached": True, "error": None}

    # текущая выбранная модель (меняется из меню, переживает перезапуск);
    # значение подставляется ниже после чтения конфига
    current_model = {"value": None}

    def get_transcriber():
        obj = transcriber_holder["obj"]
        # если модель совпадает с выбранной — отдаём как есть
        if obj is not None and getattr(obj, "model", None) == current_model["value"]:
            return obj
        # иначе нужна (пере)загрузка под текущую модель
        if transcriber_holder["loading"]:
            return None
        transcriber_holder["loading"] = True
        transcriber_holder["obj"] = None
        # для строки статуса: «Загружаю» (веса на диске) или «Скачиваю»
        transcriber_holder["cached"] = model_cache.is_cached(current_model["value"] or "")
        transcriber_holder["error"] = None

        def _load():
            target = current_model["value"]
            try:
                # инициируем с None — язык подставляется на каждый запрос;
                # класс выбираем по id модели (parakeet → ParakeetTranscriber)
                cls = transcriber_class_for(target, args.engine)
                obj = cls(target, None)
                # Прогреваем ДО публикации: скачивание весов, загрузка и
                # компиляция Metal-кернелов происходят здесь, в фоне. Воркер
                # ждёт, пока loading=True, так что диктовка во время прогрева
                # просто дождётся готовой (уже быстрой) модели.
                t0 = time.time()
                obj.warm_up()
                # за время загрузки выбор мог снова поменяться — не перетираем
                if current_model["value"] == target:
                    transcriber_holder["obj"] = obj
                print(
                    f"[+] Model ready: {target.split('/')[-1]} "
                    f"(warm-up {time.time() - t0:.1f}s)"
                )
            except Exception as e:
                print(f"[!] Model load error: {e}", file=sys.stderr)
                if current_model["value"] == target:
                    transcriber_holder["error"] = str(e)[:200]
            finally:
                transcriber_holder["loading"] = False

        threading.Thread(target=_load, daemon=True).start()
        return None

    # очередь диктовок: float32-моно 16кГц numpy-массивы (None = стоп)
    jobs: "queue.Queue" = queue.Queue()
    # команды управления записью: "start" | "stop" | "abort" (стоп без текста)
    ctrl: "queue.Queue" = queue.Queue()
    enabled = {"value": True}
    state = {"value": "idle"}  # idle | recording | transcribing | done
    last_text = {"value": ""}
    # история диктовок: список в памяти + persist на диск; меню перестраивается
    # только из главного потока (AppKit) — воркер лишь поднимает флаг
    history_items = {"value": history.load()}
    calls_items = {"value": calls.load()}
    menu_dirty = {"value": False}
    done_until = {"ts": 0.0}  # до какого момента показывать «✓ в буфере» в menubar
    # watchdog против «вечной записи»: vk хоткея, можно ли верить Quartz-опросу
    # (калибруется при каждом реальном нажатии), счётчик тиков «не нажата»,
    # и когда запрошен stop (для детекта зависшего PortAudio)
    # start_at — когда control_loop начал открывать микрофон (None — не
    # открывает): зависшее открытие = мёртвый CoreAudio, см. mic_recovery
    watchdog = {
        "key": None, "trusted": False, "misses": 0, "stop_at": None,
        "start_at": None,
    }
    # воркер распознаёт/доставляет текст — самоперезапуск его не прерывает
    worker_busy = {"value": False}
    # бюджет самоперезапусков исчерпан — больше не пытаемся, только сообщаем
    recovery = {"gave_up": False}
    # ошибки watchdog логируем по одному разу — иначе 3 строки в секунду
    watchdog_errors: set = set()

    # ── настройки из конфига (язык/избранное/хоткей переживают перезапуск) ──
    cfg = config.load()
    config_existed = os.path.exists(config.config_path())
    if not config_existed:
        # первый запуск: засеваем конфиг текущими CLI-флагами и сохраняем
        cfg["active_language"] = (
            None if args.lang.lower() == "auto" else args.lang.lower()
        )
        cfg["hotkey"] = args.hotkey
        config.save(cfg)
        cfg = config.load()
    i18n.set_language(i18n.resolve(cfg["ui_language"], i18n.system_languages()))

    favorites = {"value": list(cfg["favorite_languages"])}
    current_lang = {"value": cfg["active_language"]}  # None = auto
    current_hotkey = {"value": cfg["hotkey"]}
    current_call_hotkey = {"value": cfg["call_hotkey"]}
    current_call_device = {"value": cfg["call_device"]}
    current_auto_sysaudio = {"value": cfg["auto_system_audio"]}
    # модель: явный CLI-флаг → конфиг (выбор из меню) → дефолт движка.
    # По умолчанию на Apple Silicon — Parakeet: ~10× быстрее Whisper при
    # сопоставимой точности на ru/uk/en. CPU-фоллбэк остаётся на large-v3.
    default_model = (
        "mlx-community/parakeet-tdt-0.6b-v3" if args.engine == "mlx" else "large-v3"
    )
    current_model["value"] = args.model or cfg["model"] or default_model
    smart_mode = {"value": cfg["smart_mode"]}
    sound_theme = {"value": cfg["sound_theme"]}
    call_stealth = {"value": cfg["call_stealth"]}
    # определение звонков по микрофону (call_detect): предложить запись,
    # остановить запись, когда программа звонка ушла
    call_detect_mode = {"value": cfg["call_detect"]}
    call_auto_stop = {"value": cfg["call_auto_stop"]}
    # программы, которым не предлагать запись: {ключ: название}
    call_ignore = {"value": dict(cfg["call_detect_ignore"])}
    # клавишу диктовки нажали во время скрытого звонка → иконка на
    # menubar_icon.PEEK_SEC показывает звонок (см. on_press)
    call_peek = {"until": 0.0}

    cues = sounds.Cues()

    def play_event(event):
        """Звук события в выбранном стиле; при скрытой записи звонок молчит.
        «Готово» сразу после «стопа» не звучит (см. sounds.Cues)."""
        cues(event, sound_theme["value"], quiet_calls=call_stealth["value"])
    insert_mode = {"value": cfg["insert_mode"]}
    # печать по ходу речи (см. live_typing) и её подпроцесс-печатальщик
    live_typing_on = {"value": cfg["live_typing"]}
    typer = KeyTyper()
    # PID приложения, активного на старте диктовки (для «прилипания» AX-вставки).
    target_app = {"pid": None}
    vocabulary = {"value": list(cfg["vocabulary"])}
    polisher = polish.Polisher()

    def warm_polisher_async():
        """Фоновый прогрев LLM: без него первая clean/prompt-диктовка платит
        загрузку весов + компиляцию кернелов (несколько секунд)."""
        if smart_mode["value"] != "raw" and not polisher.is_loaded():
            threading.Thread(target=polisher.warm_up, daemon=True).start()

    def persist():
        # Меню сохраняет только свои настройки поверх файла: словарь замен,
        # vocabulary и всё, что правили руками, остаются как есть. (Раньше
        # сюда писался неполный конфиг — и смена хоткея стирала словарь.)
        config.update(
            favorite_languages=favorites["value"],
            active_language=current_lang["value"],
            hotkey=current_hotkey["value"],
            smart_mode=smart_mode["value"],
            model=current_model["value"],
            insert_mode=insert_mode["value"],
            call_hotkey=current_call_hotkey["value"],
            call_device=current_call_device["value"],
        )

    # ── применение настроек (окно настроек; раньше — подменю) ──────────────
    # Каждая функция меняет состояние приложения, сохраняет конфиг и
    # возвращает None или текст ошибки для окна. Уведомлений не шлёт:
    # окно само показывает результат.
    def apply_hotkey(name):
        if name == current_hotkey["value"]:
            return None
        try:
            new_key = parse_hotkey(name)
        except ValueError:
            return i18n.t("settings.err.invalid")
        # если прямо сейчас идёт запись на старой клавише — чисто стопаем
        # без транскрипции (через управляющий поток)
        with gesture_lock:
            if gr.is_recording:
                _cancel_pending_timer()
                gr.mode = "idle"
                ctrl.put("abort")
        current_hotkey["value"] = name
        hotkey_obj_holder["key"] = new_key
        sync_mouse_buttons()
        persist()
        log(f"[i] Hotkey set: {name}")
        return None

    def apply_call_hotkey(name):
        if name == current_call_hotkey["value"]:
            return None
        try:
            new_key = parse_hotkey(name)
        except ValueError:
            return i18n.t("settings.err.invalid")
        # идущий звонок аккуратно завершаем с доставкой расшифровки
        if call_session["active"]:
            ctrl.put("call_stop")
        current_call_hotkey["value"] = name
        call_hotkey_obj_holder["key"] = new_key
        sync_mouse_buttons()
        persist()
        log(f"[i] Call hotkey set: {name}")
        return None

    def apply_model(repo):
        if args.engine != "mlx":
            return i18n.t("settings.err.unavailable")
        if repo == current_model["value"] and transcriber_holder["error"] is None:
            return None
        current_model["value"] = repo
        transcriber_holder["error"] = None
        persist()  # выбор модели переживает перезапуск
        log(f"[i] Model set: {repo}")
        # следующая диктовка подхватит новую модель (MLX грузит лениво)
        transcriber_holder["obj"] = None
        get_transcriber()
        return None

    def apply_smart_mode(mode):
        if mode != smart_mode["value"]:
            smart_mode["value"] = mode
            persist()
            warm_polisher_async()
            log(f"[i] Smart mode set: {mode}")
        return None

    def apply_insert_mode(mode):
        insert_mode["value"] = mode
        persist()
        return None

    def apply_live_typing(on):
        live_typing_on["value"] = bool(on)
        config.update(live_typing=live_typing_on["value"])
        return None

    def apply_active_language(code):
        current_lang["value"] = code
        if code is not None and code not in favorites["value"]:
            favorites["value"].append(code)
        persist()
        return None

    def toggle_favorite(code):
        if not languages.is_valid(code):
            return
        favs = favorites["value"]
        if code in favs:
            if code == current_lang["value"]:
                return  # активный язык нельзя спрятать
            favs.remove(code)
        else:
            favs.append(code)
        persist()

    def apply_call_device(name):
        current_call_device["value"] = name
        persist()
        return None

    def apply_auto_sysaudio(on):
        current_auto_sysaudio["value"] = bool(on)
        config.update(auto_system_audio=current_auto_sysaudio["value"])
        return None

    def apply_ui_language(value):
        config.update(ui_language=value)
        i18n.set_language(i18n.resolve(value, i18n.system_languages()))
        menu_dirty["value"] = True
        return None

    def apply_sound_theme(value):
        sound_theme["value"] = value
        config.update(sound_theme=value)
        # послушать выбранный стиль: старт записи и готовый текст
        sounds.play("dictation_start", value)
        threading.Timer(0.5, sounds.play, ("done", value)).start()
        return None

    def apply_call_stealth(on):
        call_stealth["value"] = bool(on)
        config.update(call_stealth=call_stealth["value"])
        return None

    def apply_call_detect(mode):
        call_detect_mode["value"] = mode
        config.update(call_detect=mode)
        return None

    def apply_call_auto_stop(on):
        call_auto_stop["value"] = bool(on)
        config.update(call_auto_stop=call_auto_stop["value"])
        return None

    def apply_login(on):
        app_path = login_item.app_bundle_path()
        if app_path is None:
            return i18n.t("settings.err.unavailable")
        err = login_item.enable(app_path) if on else login_item.disable()
        if err:
            log(f"[login] {err}", err=True)
            return i18n.t("settings.err.save_failed")
        return None

    SETTERS = {
        "hotkey": apply_hotkey,
        "call_hotkey": apply_call_hotkey,
        "model": apply_model,
        "smart_mode": apply_smart_mode,
        "insert_mode": apply_insert_mode,
        "live_typing": apply_live_typing,
        "active_language": apply_active_language,
        "call_device": apply_call_device,
        "auto_system_audio": apply_auto_sysaudio,
        "ui_language": apply_ui_language,
        "launch_at_login": apply_login,
        "sound_theme": apply_sound_theme,
        "call_stealth": apply_call_stealth,
        "call_detect": apply_call_detect,
        "call_auto_stop": apply_call_auto_stop,
    }

    def start_or_stop_call():
        if call_session["active"]:
            ctrl.put("call_stop")
        elif session["active"]:
            notify("Voice Type", i18n.t("notify.dictation_busy"))
        else:
            call_session["active"] = True
            ctrl.put("call_start")
        menu_dirty["value"] = True

    def copy_call(path):
        """Скопировать расшифровку звонка; True — получилось."""
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError as e:
            notify("Voice Type", i18n.t("notify.call_unreadable", error=e))
            return False
        copy_to_clipboard(text)
        return True

    # ── окно настроек: SwiftUI-хелпер и его снимки ─────────────────────────
    settings_bridge_obj = settings_bridge.SettingsBridge(log=log)
    update_checker = updates.Checker(__version__)
    settings_ctx = {
        "rev": 0, "ack": None, "errors": {}, "last": None,
        "undo": None,  # (словарь до удаления, словарь после) для «Отменить»
        "devices": [], "cached": frozenset(), "polish_cached": True,
        "login_enabled": False, "lang_names": {},
    }
    LOGS_DIRS = (
        os.path.expanduser("~/Library/Logs/JustVoiceType"),
        os.path.expanduser("~/Library/Logs/WhisperFlow"),
    )
    LINK_URLS = {
        "github": "https://github.com/neodisa/just-voice-type",
        "releases": RELEASES_URL,
        "call_setup": "https://github.com/neodisa/just-voice-type#call-mode",
    }

    def _logs_dir():
        for d in LOGS_DIRS:
            if os.path.isdir(d):
                return d
        return None

    def _input_devices():
        names = []
        try:
            for info in recorder.sd.query_devices():
                if int(info.get("max_input_channels", 0)) > 0 and info["name"] not in names:
                    names.append(info["name"])
        except Exception as e:
            log(f"[!] could not list devices: {e}")
        return names

    def refresh_settings_caches():
        """Дорогие данные для снимка — при открытии окна и после изменений."""
        settings_ctx["devices"] = _input_devices()
        settings_ctx["cached"] = frozenset(
            m.id for m in model_catalog.MODELS if model_cache.is_cached(m.id)
        ) | ({current_model["value"]} if model_cache.is_cached(current_model["value"] or "") else frozenset())
        settings_ctx["polish_cached"] = model_cache.is_cached(polish.POLISH_MODEL)
        settings_ctx["login_enabled"] = login_item.is_enabled(login_item.app_bundle_path())

    def _lang_name(code, ui):
        key = (code, ui)
        cache = settings_ctx["lang_names"]
        if key not in cache:
            cache[key] = settings_model.localized_language_name(code, ui)
        return cache[key]

    def refresh_permissions(now, force=False):
        """Перечитать статусы: пока открыто окно
        настроек раз в OPEN_REFRESH_SEC, иначе раз в CLOSED_REFRESH_SEC
        (нужны только строке меню)."""
        every = (permissions.OPEN_REFRESH_SEC if settings_bridge_obj.is_open()
                 else permissions.CLOSED_REFRESH_SEC)
        if not force and now - perm_ctx["checked_at"] < every:
            return
        perm_ctx["checked_at"] = now
        if now - perm_ctx["auth_at"] >= 1.0:  # асинхронный запрос — не чаще раза в секунду
            perm_ctx["auth_at"] = now
            _notifier.refresh_auth()  # ответ придёт к следующему разу
        perm_ctx["now"] = permissions.check_all(_notifier.auth_status)

    def settings_view(snap):
        model = current_model["value"] or ""
        progress = None
        if transcriber_holder["loading"] and not transcriber_holder["cached"]:
            cat = model_catalog.get(model)
            if cat is not None:
                progress = min(0.99, model_cache.downloaded_bytes(model) / max(1, cat.size_bytes))
        cfg_now = config.load()
        return settings_model.View(
            version=__version__,
            now=snap.now,
            snapshot=snap,
            hotkey=current_hotkey["value"],
            call_hotkey=current_call_hotkey["value"],
            live_typing=live_typing_on["value"],
            insert_mode=insert_mode["value"],
            ui_language=cfg_now["ui_language"],
            sound_theme=sound_theme["value"],
            system_language=i18n.resolve("system", i18n.system_languages()),
            login_available=login_item.app_bundle_path() is not None,
            login_enabled=settings_ctx["login_enabled"],
            model=model,
            cached_models=settings_ctx["cached"],
            model_loading=transcriber_holder["loading"],
            model_progress=progress,
            model_error=transcriber_holder["error"],
            smart_mode=smart_mode["value"],
            polish_cached=settings_ctx["polish_cached"],
            active_language=current_lang["value"],
            permissions=dict(perm_ctx["now"]),
            permissions_restart=permissions.needs_restart(perm_ctx["start"], perm_ctx["now"]),
            favorites=list(favorites["value"]),
            vocabulary=list(vocabulary["value"]),
            calls=list(calls_items["value"]),
            call_state=call_state["value"],
            call_started_at=call_session["start_ts"] if call_state["value"] == "recording" else None,
            auto_supported=system_audio.is_supported(),
            auto_capture=current_auto_sysaudio["value"],
            call_stealth=call_stealth["value"],
            call_detect=call_detect_mode["value"],
            call_auto_stop=call_auto_stop["value"],
            detect_supported=mic_users.is_supported(),
            call_ignore=dict(call_ignore["value"]),
            call_device=current_call_device["value"],
            input_devices=settings_ctx["devices"],
            terms=dict(cfg_now["replacements"]),
            update=dict(update_checker.state),
            logs_available=_logs_dir() is not None,
        )

    def push_settings_state(snap, force=False):
        """Отправить окну снимок, если что-то изменилось (или force)."""
        if not settings_bridge_obj.is_open():
            return
        msg = settings_model.build(
            settings_view(snap), rev=settings_ctx["rev"] + 1,
            ack=settings_ctx["ack"], errors=settings_ctx["errors"], lang_name=_lang_name,
        )
        body = json.dumps({k: v for k, v in msg.items() if k != "rev"}, sort_keys=True, ensure_ascii=False)
        if not force and body == settings_ctx["last"]:
            return
        settings_ctx["last"] = body
        settings_ctx["rev"] += 1
        settings_bridge_obj.send(msg)

    def open_settings(section=None):
        if settings_bridge_obj.is_open():
            settings_bridge_obj.open(section)
            return True
        if not settings_bridge_obj.available():
            notify("Voice Type", i18n.t("notify.settings_missing"))
            return False
        refresh_settings_caches()
        settings_ctx.update(ack=None, errors={}, last=None)
        if not settings_bridge_obj.open(section):
            notify("Voice Type", i18n.t("notify.settings_missing"))
            return False
        return True

    def _save_terms(new_terms):
        config.update(replacements=new_terms)

    def run_settings_action(name, a):
        """Действие из окна → словарь ошибок для снимка."""
        if name in ("term_add", "term_update"):
            terms_now = dict(config.load()["replacements"])
            if name == "term_add":
                new, err = settings_model.term_add(terms_now, a.get("heard"), a.get("wanted"))
            else:
                new, err = settings_model.term_update(terms_now, a.get("index"), a.get("heard"), a.get("wanted"))
            if err:
                return {"term": err}
            _save_terms(new)
            log(f"[terms] {name}: {len(new)} terms")
        elif name == "term_delete":
            terms_now = dict(config.load()["replacements"])
            new, deleted = settings_model.term_delete(terms_now, a.get("index"))
            if deleted is not None:
                _save_terms(new)
                settings_ctx["undo"] = (terms_now, new)
                settings_bridge_obj.send({
                    "type": "toast",
                    "text": i18n.t("settings.toast.term_deleted", heard=deleted[0], wanted=deleted[1]),
                    "action": {"name": "term_undo_delete", "label": i18n.t("settings.common.undo"), "args": {}},
                })
        elif name == "term_undo_delete":
            undo = settings_ctx["undo"]
            if undo is not None:
                before, after = undo
                terms_now = dict(config.load()["replacements"])
                if terms_now == after:
                    _save_terms(before)
                else:  # успели что-то поменять — просто возвращаем удалённое
                    for h, w in before.items():
                        if h not in after:
                            terms_now[h] = w
                    _save_terms(terms_now)
                settings_ctx["undo"] = None
        elif name in ("vocab_add", "vocab_remove"):
            if name == "vocab_add":
                new, err = settings_model.vocab_add(vocabulary["value"], a.get("word"))
                if err:
                    return {"vocab": err}
            else:
                new = settings_model.vocab_remove(vocabulary["value"], a.get("index"))
            vocabulary["value"] = new
            config.update(vocabulary=new)
        elif name == "call_unignore":
            new = settings_model.ignore_remove(call_ignore["value"], a.get("id"))
            if new != call_ignore["value"]:
                call_ignore["value"] = new
                config.update(call_detect_ignore=new)
        elif name == "favorite_toggle":
            toggle_favorite(a.get("code"))
        elif name == "call_toggle":
            start_or_stop_call()
        elif name in ("call_copy", "call_open"):
            path = a.get("id")
            known = {c.get("path") for c in calls_items["value"]}
            if path in known:
                if name == "call_copy":
                    if copy_call(path):
                        settings_bridge_obj.send({"type": "toast", "text": i18n.t("settings.toast.copied"), "action": None})
                else:
                    subprocess.Popen(["open", path])
        elif name == "calls_open_folder":
            os.makedirs(calls.calls_dir(), exist_ok=True)
            subprocess.Popen(["open", calls.calls_dir()])
        elif name == "model_retry":
            transcriber_holder["error"] = None
            transcriber_holder["obj"] = None
            get_transcriber()
        elif name == "check_updates":
            update_checker.start()
        elif name == "open_link":
            lid = a.get("id")
            if lid in LINK_URLS:
                subprocess.Popen(["open", LINK_URLS[lid]])
            elif lid == "update":
                subprocess.Popen(["open", update_checker.state.get("url") or RELEASES_URL])
            elif lid == "config":
                persist()  # файл должен существовать
                subprocess.Popen(["open", "-R", config.config_path()])
            elif lid == "logs" and _logs_dir():
                subprocess.Popen(["open", _logs_dir()])
        elif name == "perm_request":
            permissions.mark_flow(perm_flow_path, time.time(), log=log)
            pid = a.get("id")
            app_path = login_item.app_bundle_path()
            bid = login_item.bundle_id(app_path) if app_path else None
            if isinstance(pid, str) and pid:
                log(f"[perm] request: {pid}")
                permissions.request(pid, bundle_id=bid, log=log)
            refresh_permissions(time.time(), force=True)
        elif name == "perm_restart":
            if (state["value"] in ("recording", "transcribing")
                    or call_state["value"] != "idle" or call_session["active"]):
                log("[perm] restart refused: busy")
                notify("Voice Type", i18n.t("notify.relaunch_busy"))
            else:
                # маркер — ДО relaunch_now: он завершает процесс
                permissions.mark_flow(perm_flow_path, time.time(), log=log)
                if not permissions.relaunch_now(log=log):
                    notify("Voice Type", i18n.t("notify.relaunch_failed"))
        else:
            log(f"[settings] unknown action: {name}")
        return {}

    def handle_settings_message(msg, snap):
        t = msg["type"]
        if t == "ready":
            push_settings_state(snap, force=True)
            if settings_bridge_obj.pending_section:
                settings_bridge_obj.send({"type": "focus", "section": settings_bridge_obj.pending_section})
                settings_bridge_obj.pending_section = None
            return
        if t == "closed":
            settings_ctx.update(ack=None, errors={}, last=None, undo=None)
            return
        settings_ctx["ack"] = msg.get("req")
        if t == "set":
            key, value = msg["key"], msg.get("value")
            value, err = settings_model.validate_set(settings_view(snap), key, value)
            if err is None and key in SETTERS:
                err = SETTERS[key](value)
            settings_ctx["errors"] = {key: err} if err else {}
            if err is None:
                log(f"[settings] {key} = {value!r}")
                if key in ("model", "launch_at_login"):
                    refresh_settings_caches()
                menu_dirty["value"] = True
        elif t == "action":
            settings_ctx["errors"] = run_settings_action(msg["name"], msg.get("args") or {})
            menu_dirty["value"] = True
        push_settings_state(snap, force=True)

    class VoiceTypeApp(rumps.App):
        def __init__(self):
            super().__init__("Voice Type", title="🎙", quit_button=None)
            _notifier.start()
            import menubar_view  # AppKit — только когда есть GUI

            self._view_mod = menubar_view
            self._icon_view = menubar_view.StatusItemView()
            self._status_item = None
            self._status_shown = None
            self._last_slow = 0.0
            self._download_noticed = False
            self._last_menu_key = None
            self._build_menu()
            # 0.1 с — чтобы полоски уровня и таймеры были живыми; тяжёлая
            # часть (watchdog, перестройка меню) идёт по-прежнему раз в 0.3 с
            self._timer = rumps.Timer(self._on_tick, 0.1)
            self._timer.start()

        # ── построение меню из текущего состояния ──────────────────────────
        def _build_menu(self):
            self.menu.clear()
            items = []
            upd = update_checker.state
            if upd.get("state") == "update":
                items += [
                    rumps.MenuItem(
                        i18n.t("menu.update", version=upd.get("version", "")),
                        callback=lambda _: subprocess.Popen(["open", upd.get("url") or RELEASES_URL]),
                    ),
                    None,
                ]
            items += [
                self._make_status_item(),
                None,
                self._copy_last_item(),
                self._history_menu(),
                self._add_term_item(),
                None,
                self._call_item(),
            ]
            items += self._recent_calls_items()
            items += [
                None,
                rumps.MenuItem(
                    i18n.t("menu.pause") if enabled["value"] else i18n.t("menu.resume"),
                    callback=self.toggle_enabled,
                ),
                rumps.MenuItem(i18n.t("menu.settings"), callback=lambda _: open_settings(), key=","),
                rumps.MenuItem(i18n.t("menu.quit"), callback=self.quit_app, key="q"),
            ]
            self.menu.update(items)
            self._last_menu_key = self._menu_key()

        def _menu_key(self):
            """Что влияет на меню помимо menu_dirty: язык, запись звонка,
            пауза, найденное обновление."""
            return (
                i18n.language(), call_session["active"], enabled["value"],
                update_checker.state.get("state"),
            )

        def _status_callback(self, snap):
            """Строка статуса кликабельна, только когда зовёт на страницу
            «Разрешения»; в остальных состояниях она — просто надпись."""
            if menubar_icon.kind(snap) == "permissions":
                return lambda _: open_settings("permissions")
            return None

        def _make_status_item(self):
            """Строка статуса сверху меню; кликабельна, когда не хватает разрешений."""
            snap = self._snapshot(time.time())
            st = menubar_icon.status(snap)
            item = rumps.MenuItem(st.text)
            item.set_callback(self._status_callback(snap))
            self._view_mod.set_status_line(item._menuitem, st)
            self._status_item = item
            self._status_shown = st
            return item

        def _call_item(self):
            active = call_session["active"]
            item = rumps.MenuItem(
                i18n.t("menu.call.stop") if active else i18n.t("menu.call.start"),
                callback=lambda _: start_or_stop_call(),
            )
            self._view_mod.decorate_call_item(item._menuitem, current_call_hotkey["value"], active)
            return item

        def _recent_calls_items(self):
            recent = calls_items["value"][:3]
            if not recent:
                return []
            hdr = rumps.MenuItem(i18n.t("menu.calls.header"))
            hdr.set_callback(None)
            self._view_mod.make_section_header(hdr, i18n.t("menu.calls.header"))
            out = [hdr]
            now = time.time()
            # заголовки пунктов rumps — ключи словаря, поэтому одинаковые
            # подписи различаем невидимыми пробелами нулевой ширины
            for i, c in enumerate(recent):
                path = c.get("path") or ""
                exists = bool(path) and os.path.exists(path)
                preview = settings_model.clean_preview(c.get("preview")) or "…"
                when = (
                    f"{settings_model.day_label(c.get('ts') or 0, now)} "
                    f"{time.strftime('%H:%M', time.localtime(c.get('ts') or 0))} · "
                    f"{menubar_icon.fmt_elapsed(c.get('duration_sec') or 0)}"
                )
                copy_it = rumps.MenuItem(
                    self._view_mod.ellipsize(preview, 44) + "\u200b" * i,
                    callback=self._make_call_copier(path) if exists else None,
                )
                self._view_mod.set_subtitle(copy_it._menuitem, when)
                out.append(copy_it)
                if exists:
                    open_it = rumps.MenuItem(
                        i18n.t("menu.calls.open") + "\u200b" * i,
                        callback=lambda _, p=path: subprocess.Popen(["open", p]),
                    )
                    self._view_mod.make_alternate(copy_it._menuitem, open_it._menuitem)
                    out.append(open_it)
            out.append(rumps.MenuItem(i18n.t("menu.calls.all"), callback=lambda _: open_settings("calls")))
            return out

        def _make_call_copier(self, path):
            def copier(_):
                if copy_call(path):
                    notify("Voice Type", i18n.t("notify.call_copied"))

            return copier

        def _copy_last_item(self):
            item = rumps.MenuItem(i18n.t("menu.copy_last"), callback=self.copy_last)
            self._view_mod.set_symbol(item._menuitem, "doc.on.doc")
            if last_text["value"]:
                self._view_mod.set_subtitle(
                    item._menuitem, self._view_mod.ellipsize(" ".join(last_text["value"].split()), 48)
                )
            return item

        def _add_term_item(self):
            item = rumps.MenuItem(i18n.t("menu.add_term"), callback=self.add_term)
            self._view_mod.set_symbol(item._menuitem, "character.book.closed")
            return item

        def _history_menu(self):
            items = []
            for i, item in enumerate(
                history_items["value"][: history.MENU_ITEMS], start=1
            ):
                items.append(
                    rumps.MenuItem(
                        history.label(i, item),
                        callback=self._make_history_copier(item["text"]),
                    )
                )
            if not items:
                empty = rumps.MenuItem(i18n.t("menu.history.empty"))
                empty.set_callback(None)
                items.append(empty)
            items.append(None)
            items.append(
                rumps.MenuItem(i18n.t("menu.history.clear"), callback=self.clear_history)
            )
            return (i18n.t("menu.history"), items)

        def _make_history_copier(self, text):
            def copier(_):
                copy_to_clipboard(text)
                notify("Voice Type", i18n.t("notify.history_copied"))

            return copier

        def clear_history(self, _):
            history.clear()
            history_items["value"] = []
            self._build_menu()
            notify("Voice Type", i18n.t("notify.history_cleared"))

        def add_term(self, _):
            """Окно «как распознаётся = как писать» → правило в словарь
            замен; работает со следующей диктовки, склонения ловятся сами."""
            try:
                from AppKit import NSApplication

                # accessory-приложение не выходит на передний план само —
                # без этого окно ввода открывается за другими окнами
                NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            except Exception:
                pass
            resp = rumps.Window(
                message=i18n.t("term.dialog.message"),
                title=i18n.t("term.dialog.title"),
                default_text="",
                ok=i18n.t("term.dialog.ok"),
                cancel=i18n.t("term.dialog.cancel"),
                dimensions=(320, 24),
            ).run()
            if not resp.clicked:
                return
            parsed = terms.parse_input(resp.text)
            if parsed is None:
                notify("Voice Type", i18n.t("term.bad_format"))
                return
            heard, wanted = parsed
            reps = dict(config.load()["replacements"])
            reps[heard] = wanted
            config.update(replacements=reps)
            log(f"[terms] added: {heard} → {wanted}")
            notify("Voice Type", i18n.t("term.added", heard=heard, wanted=wanted))

        # ── статус-иконка и действия ────────────────────────────────────────
        def _snapshot(self, now):
            model = current_model["value"] or ""
            return menubar_icon.Snapshot(
                now=now,
                enabled=enabled["value"],
                state=state["value"],
                handsfree=bool(gr.is_handsfree),
                level=float(recorder.level),
                rec_elapsed=(now - session["start_ts"]) if session["active"] else 0.0,
                inserted=now < done_until["ts"],
                call_state=call_state["value"],
                call_elapsed=(now - call_session["start_ts"])
                if call_state["value"] == "recording"
                else 0.0,
                model_loading=transcriber_holder["loading"],
                model_cached=transcriber_holder["cached"],
                model_name=model_catalog.display_name(model),
                audio_dead=recovery["gave_up"],
                hotkey=current_hotkey["value"],
                stealth=call_stealth["value"],
                peek=now < call_peek["until"],
                perm_missing=bool(permissions.missing_required(perm_ctx["now"])),
            )

        def _on_tick(self, _):
            now = time.time()
            if now - self._last_slow >= 0.3:
                self._last_slow = now
                self._slow_tick(now)
            snap = self._snapshot(now)
            st = menubar_icon.status(snap)
            nsitem = getattr(getattr(self, "_nsapp", None), "nsstatusitem", None)
            self._icon_view.update(nsitem, menubar_icon.frame(snap), st.text)
            if self._status_item is not None and st != self._status_shown:
                self._view_mod.set_status_line(self._status_item._menuitem, st)
                self._status_item.set_callback(self._status_callback(snap))
                self._status_shown = st

        def _slow_tick(self, now):
            # сбой watchdog не должен ломать иконку и меню: раньше исключение
            # здесь обрывало весь тик — иконка замирала до перезапуска
            try:
                self._watchdog_tick(now)
            except Exception as e:
                key = f"{type(e).__name__}: {e}"
                if key not in watchdog_errors:
                    watchdog_errors.add(key)
                    log(f"[!] watchdog: {key}", err=True)
            # первая загрузка модели идёт минутами — скажем об этом один раз
            # на каждую загрузку (уведомления уже подключены, см. notifier)
            downloading = transcriber_holder["loading"] and not transcriber_holder["cached"]
            if downloading and not self._download_noticed:
                self._download_noticed = True
                name = model_catalog.display_name(current_model["value"] or "")
                cat = model_catalog.get(current_model["value"] or "")
                size = f"~{cat.size_gb:g} GB" if cat is not None else ""
                notify("Voice Type", i18n.t("notify.model_downloading", model=name, size=size))
            elif not transcriber_holder["loading"]:
                self._download_noticed = False
            # перестройка меню (новая запись в истории) — только здесь,
            # в главном потоке AppKit; воркер лишь поднимает флаг
            if self._menu_key() != self._last_menu_key:
                menu_dirty["value"] = True
            if menu_dirty["value"]:
                menu_dirty["value"] = False
                self._build_menu()
            # разрешения: свежие статусы; на первом тике — открыть страницу,
            # если не хватает обязательного (один раз за запуск; если открыть
            # не вышло — до 3 попыток с паузой 5 с, чтобы не сыпать тостами)
            try:
                refresh_permissions(now)
                if not perm_ctx["launch_done"] and now >= perm_ctx["launch_next"]:
                    if not (permissions.should_open_at_launch(perm_ctx["now"],
                                                              resume=perm_ctx["resume"])
                            and settings_bridge_obj.available()):
                        perm_ctx["launch_done"] = True
                    elif open_settings("permissions"):
                        perm_ctx["launch_done"] = True
                    else:
                        perm_ctx["launch_tries"] += 1
                        perm_ctx["launch_next"] = now + 5.0
                        if perm_ctx["launch_tries"] >= 3:
                            perm_ctx["launch_done"] = True
            except Exception as e:
                key = f"{type(e).__name__}: {e}"
                if key not in watchdog_errors:
                    watchdog_errors.add(key)
                    log(f"[!] permissions tick: {key}", err=True)
            # окно настроек: ответы хелпера и свежий снимок, если что-то
            # поменялось (запись, скачивание модели, новый звонок…)
            snap = self._snapshot(now)
            for msg in settings_bridge_obj.poll():
                try:
                    handle_settings_message(msg, snap)
                except Exception as e:
                    log(f"[settings] {msg.get('type')}: {type(e).__name__}: {e}", err=True)
            push_settings_state(snap)

        def _watchdog_tick(self, now):
            """Страховка от «вечной записи».

            1) Потерянное отпускание в push-to-talk: событие release может не
               дойти (secure input, отключённый event tap) — сверяем с
               физическим состоянием клавиши через Quartz и останавливаем
               сами. В hands-free клавиша отпущена легально — не трогаем.
            2) Зависший stop: если после запроса остановки PortAudio молчит
               дольше 5с — честно сообщаем в лог и чиним UI.
            3) Зависшее закрытие стрима: сама диктовка уже доставлена
               (stop() больше не ждёт CoreAudio), но микрофон может не
               открыться на следующей записи — пишем в лог, что именно
               залипло.
            """
            # 1) только в режиме удержания (ptt)
            if gr.mode == "ptt" and watchdog["trusted"]:
                if _hotkey_is_down(watchdog["key"]) is False:
                    watchdog["misses"] += 1
                    if watchdog["misses"] >= 3:  # ~0.9с подряд «не нажата»
                        log(
                            "[watchdog] hotkey released but no release event "
                            "arrived (lost by event tap?) — stopping recording"
                        )
                        _handle_release(now)
                else:
                    watchdog["misses"] = 0
            # 2) зависший recorder.stop
            if watchdog["stop_at"] is not None and now - watchdog["stop_at"] > 5.0:
                log(
                    "[watchdog] recorder.stop still running 5s after request — "
                    "PortAudio hung; restart the app if the mic stops responding"
                )
                watchdog["stop_at"] = None
                play_event("error")
                state["value"] = "idle"
            # 3) залипшее закрытие стрима в фоне
            recs = [
                r for r in (recorder, call_recorder_holder["obj"]) if r is not None
            ]
            for rec in recs:
                stuck = rec.stuck_teardown(5.0)
                if stuck is not None:
                    phase, age = stuck
                    log(
                        f"[audio] stream.{phase}() hung for {age:.0f}s in "
                        "CoreAudio — dictation was delivered, but the mic may "
                        "fail to open until the audio subsystem recovers",
                        err=True,
                    )
            # 4) самоперезапуск: зависшее открытие микрофона или давно
            #    залипшее закрытие — изнутри процесса CoreAudio уже не
            #    оживить, а свежий процесс получает чистый аудио-контекст
            if recovery["gave_up"]:
                return
            ages = [rec.oldest_teardown_age(now) for rec in recs]
            ages = [a for a in ages if a is not None]
            idle = (
                not session["active"]
                and not call_session["active"]
                and call_state["value"] == "idle"
                and state["value"] not in ("recording", "transcribing")
                and not worker_busy["value"]
                and jobs.empty()
            )
            reason = mic_recovery.relaunch_reason(
                now,
                start_since=watchdog["start_at"],
                teardown_age=max(ages) if ages else None,
                idle=idle,
            )
            # недоставленный текст важнее: ждём, пока воркер закончит
            if reason is None or worker_busy["value"]:
                return
            log(f"[recovery] {reason} — CoreAudio wedged, relaunching Voice Type", err=True)
            play_event("error")
            notify("Voice Type", "Микрофон завис в CoreAudio — перезапускаю Voice Type")
            if not mic_recovery.relaunch(reason):
                recovery["gave_up"] = True
                log(
                    "[recovery] no relaunch (budget exhausted or the new copy "
                    "did not start) — CoreAudio stays wedged",
                    err=True,
                )
                notify(
                    "Voice Type",
                    "Аудиосистема macOS не отвечает даже после перезапусков. "
                    "Перезагрузите Mac (или: sudo killall coreaudiod)",
                )

        def toggle_enabled(self, _):
            enabled["value"] = not enabled["value"]
            self._build_menu()

        def copy_last(self, _):
            if last_text["value"]:
                copy_to_clipboard(last_text["value"])
                notify("Voice Type", i18n.t("notify.last_copied"))
            else:
                notify("Voice Type", i18n.t("notify.nothing_yet"))

        def quit_app(self, _):
            settings_bridge_obj.close()
            rumps.quit_application()

    # накопленные транскрипты чанков по сессиям: sid → [str, ...]
    session_parts: dict = {}
    # звонки: sid -> [(ts_sec, текст)] — реплики обеих дорожек, хронология
    # восстанавливается сортировкой при финализации (calls.assemble)
    call_lines: dict = {}

    def _wait_transcriber():
        tr = get_transcriber()
        # ждём, пока фоновый _load скачает/прогреет модель (без жёсткого
        # таймаута: первое скачивание может занять минуты)
        while tr is None and transcriber_holder["loading"]:
            time.sleep(0.1)
            tr = transcriber_holder["obj"]
        return tr

    # печать по ходу речи: sid → LiveSession (одна активная за раз)
    live_sessions: dict = {}

    def _live_typing_enabled():
        """Печатать ли эту диктовку по ходу речи. Нужны: включённый пункт
        меню, Raw (Clean/Prompt переписывают весь текст — по кускам нельзя),
        автовставка и модель со временем слов (Parakeet), уже загруженная."""
        tr = transcriber_holder["obj"]
        return bool(
            live_typing_on["value"]
            and smart_mode["value"] == "raw"
            and not args.no_paste
            and tr is not None
            and hasattr(tr, "transcribe_words")
        )

    def _handle_live_job(job):
        sid = job.get("sid")
        tr = _wait_transcriber()
        if tr is None:
            raise RuntimeError("model not loaded")
        sess = live_sessions.get(sid)
        if sess is None:
            live_sessions.clear()  # брошенные (abort) сессии не копим
            pid = target_app["pid"]

            def emit(text):
                # окно сменилось — дальше не печатаем: текст уйдёт в историю
                front = frontmost_app_pid()
                if pid is not None and front is not None and front != pid:
                    return False
                return typer.type_text(text)

            sess = live_typing.LiveSession(
                tr.transcribe_words,
                emit,
                rules=config.load()["replacements"],
            )
            live_sessions[sid] = sess
        if not job.get("final"):
            sess.feed(job.get("audio"))
            return
        state["value"] = "transcribing"
        t0 = time.time()
        full = sess.finish(
            job.get("audio"), accept=lambda t: not is_hallucination(t)
        )
        live_sessions.pop(sid, None)
        if not full:
            print("[·] Empty.")
            return
        log(f"[✓] typed live (tail {time.time() - t0:.1f}s): {full}")
        last_text["value"] = full
        history_items["value"] = history.add(full)
        menu_dirty["value"] = True
        play_event("done")
        done_until["ts"] = time.time() + 2.0
        if sess.undelivered:
            log(f"[i] live: window changed, not typed: {sess.undelivered}")
            notify(
                "Voice Type",
                "Окно сменилось — остаток не напечатан, весь текст в «Copy last text»",
            )

    def worker():
        while True:
            job = jobs.get()
            if job is None:
                return
            if job.get("live"):
                worker_busy["value"] = True
                try:
                    _handle_live_job(job)
                except Exception as e:
                    play_event("error")
                    log(f"[!] live typing: {e}", err=True)
                    live_sessions.pop(job.get("sid"), None)
                finally:
                    worker_busy["value"] = False
                    if job.get("final"):
                        state["value"] = "idle"
                        if jobs.empty():
                            trim_mlx_cache()
                continue
            # marker-job: служебная метка в транскрипт звонка (например, о
            # пропуске записи при переоткрытии потока). Кладём её в call_lines с
            # меткой времени — тогда она встанет в хронологию и переживёт
            # финализацию — и дописываем в файл для живой durability.
            marker = job.get("marker")
            if marker is not None:
                m_sid = job.get("sid")
                m_ts = float(job.get("ts") or 0.0)
                call_lines.setdefault(m_sid, []).append(calls.Phrase(m_ts, m_ts, None, marker))
                calls.append_chunk(job.get("path"), calls.format_line(m_ts, marker))
                continue
            audio = job.get("audio")
            sid = job.get("sid")
            final = job.get("final", True)
            mode = job.get("mode", "dictation")
            worker_busy["value"] = True
            try:
                if final:
                    if mode == "call":
                        call_state["value"] = "transcribing"
                    else:
                        state["value"] = "transcribing"
                tr = _wait_transcriber()
                if tr is None:
                    play_event("error")
                    notify("Voice Type", "Model not loaded")
                    if mode != "call":
                        session_parts.pop(sid, None)
                    continue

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

                if not final:
                    continue  # промежуточный чанк — просто накопили, ждём дальше

                # ── финализация сессии: склейка ─────────────────────────────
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
                    parts = session_parts.pop(sid, [])
                    full = streaming.join_parts(parts)

                if mode == "call":
                    # Звонки не проходят через Smart-полиш (не имеет смысла
                    # на получасовом транскрипте) — только детерминированные
                    # замены, уже применённые к фразам выше.
                    path = job.get("path")
                    if not full:
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                        notify("Voice Type", "Пустой звонок — ничего не сохранено")
                    else:
                        saved = True
                        try:
                            calls.finalize(path, full)
                        except OSError as e:
                            saved = False
                            log(f"[!] call transcript save failed: {e}")
                            notify(
                                "Voice Type",
                                "Не удалось сохранить файл звонка (текст всё равно скопирован)",
                            )
                        copy_to_clipboard(full)
                        duration_sec = job.get("duration_sec", 0.0)
                        if saved:
                            calls_items["value"] = calls.add(path, full, duration_sec)
                            menu_dirty["value"] = True
                        play_event("call_ready")
                        mins = int(duration_sec) // 60
                        secs = int(duration_sec) % 60
                        if call_stealth["value"]:
                            log(f"[call] transcribed ({mins:02d}:{secs:02d}), hidden mode: no notification")
                        else:
                            # клик по уведомлению выделяет файл звонка в Finder
                            notify(
                                "Voice Type",
                                i18n.t("notify.call_done", time=f"{mins:02d}:{secs:02d}"),
                                reveal=path if saved else None,
                            )
                    continue

                # ── диктовка: опциональный Smart-полиш + детерминированные
                # замены + доставка ─────────────────────────────────────────
                if full and smart_mode["value"] != "raw":
                    if not polisher.is_loaded():
                        notify("Voice Type", "Загружаю LLM… (первый раз)")
                    t1 = time.time()
                    # при Auto берём язык, который определил Whisper, — без
                    # него маленькая LLM может перевести текст на английский
                    polish_lang = current_lang["value"] or tr.last_language
                    full = polish_text_safe(
                        polisher,
                        full,
                        smart_mode["value"],
                        polish_lang,
                        vocabulary["value"],
                    )
                    print(f"[i] polished ({smart_mode['value']}, {time.time() - t1:.1f}s)")

                # Детерминированные пользовательские замены (heard -> wanted),
                # перечитываем с диска ради мгновенного эффекта без рестарта.
                full = apply_replacements(full, config.load()["replacements"])

                if full:
                    log(f"[✓] copied: {full}")
                    last_text["value"] = full
                    history_items["value"] = history.add(full)
                    menu_dirty["value"] = True
                    play_event("done")
                    deliver_text(
                        full,
                        do_paste=not args.no_paste,
                        restore_clipboard=args.restore_clipboard,
                        insert_mode=insert_mode["value"],
                        target_pid=target_app["pid"],
                    )
                    done_until["ts"] = time.time() + 2.0
                    if args.notify:
                        preview = full if len(full) < 120 else full[:117] + "…"
                        notify("Voice Type", preview)
                else:
                    print("[·] Empty.")
            except Exception as e:
                play_event("error")
                print(f"[!] {e}", file=sys.stderr)
                if mode != "call":
                    session_parts.pop(sid, None)
            finally:
                worker_busy["value"] = False
                if final:
                    if mode == "call":
                        call_state["value"] = "idle"
                    else:
                        state["value"] = "idle"
                # работы больше нет — отдаём кэш Metal-буферов системе; на
                # следующий чанк это не влияет по времени (см. limit_mlx_cache)
                if jobs.empty():
                    trim_mlx_cache()

    threading.Thread(target=worker, daemon=True).start()

    def _resolve_hotkey(name):
        try:
            return parse_hotkey(name)
        except ValueError:
            print(
                f"[!] unknown hotkey {name!r}; falling back to right_option",
                file=sys.stderr,
            )
            current_hotkey["value"] = "right_option"
            persist()  # вычистить битое значение из конфига
            return parse_hotkey("right_option")

    def _resolve_call_hotkey(name):
        try:
            return parse_hotkey(name)
        except ValueError:
            print(
                f"[!] unknown call_hotkey {name!r}; falling back to f13",
                file=sys.stderr,
            )
            current_call_hotkey["value"] = "f13"
            persist()  # вычистить битое значение из конфига
            return parse_hotkey("f13")

    hotkey_obj_holder = {"key": _resolve_hotkey(current_hotkey["value"])}
    call_hotkey_obj_holder = {"key": _resolve_call_hotkey(current_call_hotkey["value"])}
    # распознаватель жестов (hold / double-tap / tap) и id текущей сессии.
    # gr дёргают три потока (клавиатура, pending-таймер, watchdog) — все
    # переходы под gesture_lock, чтобы состояние не разъехалось.
    gr = gestures.GestureRecognizer()
    gesture_lock = threading.Lock()
    session = {"id": 0, "active": False, "start_ts": 0.0}
    pending_timer = {"t": None}
    # авто-стоп hands-free-записи, если о ней забыли (страховка)
    MAX_SESSION_SEC = 300.0

    # ── Call Mode: отдельная запись, независимая от диктовки ────────────────
    ct = gestures.CallToggle()
    call_recorder_holder = {"obj": None}
    # per-call health-объекты (создаются на call_start): политика авто-
    # восстановления потока и детектор отвала одного аудио-источника.
    call_health_holder = {"recovery": None, "channels": None}
    call_session = {
        "id": 0, "active": False, "start_ts": 0.0, "path": None,
        # авто-захват: дорожки раздельные → подписи «Я / Собеседник»
        "labeled": False,
    }
    call_state = {"value": "idle"}  # idle | recording | transcribing
    # авто-стоп забытого звонка (страховка) — намного длиннее диктовочного,
    # звонки идут долго
    MAX_CALL_SESSION_SEC = 4 * 3600.0
    # нет кадров из callback дольше этого при активном звонке = поток встал
    # (устройство пропало/сменилось) → пробуем переоткрыть, не роняя запись
    CALL_STALL_SEC = 2.0
    # метка провала записи в транскрипте (переживает finalize, т.к. идёт через
    # session_parts воркера, а не пишется в файл напрямую)
    CALL_GAP_MARKER_TMPL = "[⚠ пропуск записи ~{n}s — переоткрытие аудио]"

    def _call_device_exists(name):
        try:
            for info in recorder.sd.query_devices():
                if info.get("name") == name and int(info.get("max_input_channels", 0)) > 0:
                    return True
        except Exception:
            pass
        return False

    # звонок с авто-захватом ещё и спавнит Swift-хелпер и ждёт его заголовок
    # (а при сброшенном разрешении — системный диалог): даём ему запас
    CALL_OPEN_GRACE_SEC = 6.0

    def _open_mic(fn, grace: float = 0.0):
        """Вызвать открытие микрофона под наблюдением watchdog: если оно
        не вернётся за mic_recovery.START_HANG_SEC (+ grace), CoreAudio
        заклинило и приложение перезапустится само (control_loop к тому
        моменту стоит)."""
        watchdog["start_at"] = time.time() + grace
        try:
            return fn()
        finally:
            watchdog["start_at"] = None

    def control_loop():
        """Все операции с PortAudio — в одном фоновом потоке.

        Колбэки клавиш только кладут команду в очередь и мгновенно
        возвращаются (иначе «протухший» CoreAudio блокирует поток event tap,
        macOS его отключает, и отпускание клавиши теряется). Этот же поток
        периодически (по таймауту 0.5с) отрезает чанк уже сказанного и шлёт
        его на транскрипцию — так длинная диктовка переводится «под капотом»,
        пока вы говорите, и в конце ждать почти нечего. Звонки (Call Mode)
        обслуживаются тем же потоком по тому же принципу, отдельным
        Recorder-инстансом на своём устройстве.
        """
        while True:
            # при печати по ходу речи звук забираем чаще — слова быстрее
            # доходят до поля (проход модели всё равно раз в STEP_SEC)
            live_now = session["active"] and session.get("live")
            try:
                cmd = ctrl.get(timeout=0.2 if live_now else 0.5)
            except queue.Empty:
                cmd = None

            if cmd == "start":
                t0 = time.time()
                try:
                    _open_mic(recorder.start)
                    session["id"] += 1
                    session["active"] = True
                    session["start_ts"] = time.time()
                    session["live"] = _live_typing_enabled()
                    target_app["pid"] = frontmost_app_pid()
                    dt = time.time() - t0
                    if dt > 0.5:
                        log(f"[rec] start took {dt:.2f}s (stale CoreAudio?)")
                except Exception as e:
                    log(f"[!] recorder.start failed ({time.time() - t0:.2f}s): {e}")
                    play_event("error")
                    notify("Voice Type", f"Микрофон не открылся: {e}")
                    session["active"] = False
                    state["value"] = "idle"
            elif cmd in ("stop", "abort"):
                sid = session["id"]
                session["active"] = False
                t0 = time.time()
                rest = recorder.stop()
                dt = time.time() - t0
                watchdog["stop_at"] = None
                if dt > 1.0:
                    log(f"[!] recorder.stop took {dt:.2f}s (stale CoreAudio?)")
                if cmd == "stop":
                    # финальное задание всегда (даже если rest пуст) — worker
                    # склеит уже накопленные чанки и доставит текст
                    jobs.put({
                        "audio": rest, "sid": sid, "final": True,
                        "live": bool(session.get("live")),
                    })
                else:  # abort — выбрасываем сессию без доставки
                    session_parts.pop(sid, None)
                    state["value"] = "idle"
            elif cmd == "call_start":
                t0 = time.time()
                # выбор источника: авто-захват системы (tap+микрофон) →
                # ручной Call Device → голый микрофон. Звонок никогда не падает
                # молча: в худшем случае пишем хотя бы твой голос.
                tap_supported = system_audio.is_supported()
                kind, device, reason = system_audio.choose_source(
                    auto_enabled=current_auto_sysaudio["value"],
                    tap_supported=tap_supported,
                    tap_device="tap" if tap_supported else None,
                    manual_device=current_call_device["value"],
                )
                if kind == "manual" and not _call_device_exists(device):
                    notify(
                        "Voice Type",
                        f"Устройство «{device}» не найдено — пишу только микрофон",
                    )
                    kind, device, reason = "mic", None, "mic_only"
                try:
                    start_ts = time.time()
                    path = calls.start_transcript(start_ts)
                    if kind == "tap":
                        # система через Swift-хелпер + твой микрофон, микс
                        source = system_audio.CombinedCallCapture(
                            mic=Recorder(device=None, all_channels=False)
                        )
                    elif kind == "manual":
                        source = Recorder(device=device, all_channels=True)
                    else:  # mic
                        source = Recorder(device=None, all_channels=False)
                    _open_mic(source.start, grace=CALL_OPEN_GRACE_SEC)
                    call_recorder_holder["obj"] = source
                    call_session["id"] += 1
                    call_session["active"] = True
                    call_session["start_ts"] = start_ts
                    call_session["path"] = path
                    call_session["labeled"] = kind == "tap"
                    call_health_holder["recovery"] = call_health.RecoveryPolicy()
                    call_health_holder["channels"] = call_health.ChannelHealthMonitor()
                    call_state["value"] = "recording"
                    ct.active = True
                    menu_dirty["value"] = True
                    play_event("call_start")
                    # при скрытой записи о начале звонка ничего не всплывает
                    say = log if call_stealth["value"] else (lambda m: notify("Voice Type", m))
                    if kind == "manual" and reason in ("tap_denied", "tap_unsupported"):
                        say("Авто-захват недоступен — пишу через выбранный Call Device")
                    elif kind == "mic":
                        say("Пишу только микрофон (авто-захват недоступен, Call Device не выбран)")
                    dt = time.time() - t0
                    if dt > 0.5:
                        log(f"[call] start took {dt:.2f}s (stale CoreAudio?)")
                except Exception as e:
                    log(f"[!] call start failed ({time.time() - t0:.2f}s): {e}")
                    notify("Voice Type", f"Не удалось начать запись звонка: {e}")
                    play_event("error")
                    src = call_recorder_holder["obj"]
                    if src is not None:
                        try:
                            src.stop()
                        except Exception:
                            pass
                    call_recorder_holder["obj"] = None
                    call_session["active"] = False
                    call_state["value"] = "idle"
                    ct.active = False
            elif cmd == "call_stop":
                if not call_session["active"]:
                    continue  # уже остановлен — игнорируем дублирующую команду
                call_recorder = call_recorder_holder["obj"]
                sid = f"call-{call_session['id']}"
                path = call_session["path"]
                duration_sec = time.time() - call_session["start_ts"]
                call_session["active"] = False
                call_state["value"] = "transcribing"
                ct.active = False
                menu_dirty["value"] = True
                play_event("call_stop")
                t0 = time.time()
                # у авто-захвата две дорожки: забираем «хвосты» каждой отдельно
                # (с метками времени), чтобы они встали в хронологию транскрипта
                tails = []
                if call_recorder is not None:
                    if hasattr(call_recorder, "stop_labeled"):
                        tails = call_recorder.stop_labeled()
                    else:
                        rest = call_recorder.stop()
                        if rest is not None and len(rest):
                            tails = [("mic", 0.0, rest)]
                dt = time.time() - t0
                if dt > 1.0:
                    log(f"[!] call recorder.stop took {dt:.2f}s (stale CoreAudio?)")
                # все хвосты, кроме последнего, идут как промежуточные куски;
                # последнее задание всегда final — оно и финализирует транскрипт
                for side, ts, audio in tails[:-1]:
                    jobs.put({
                        "audio": audio, "sid": sid, "mode": "call", "final": False,
                        "path": path, "ts": ts, "side": side,
                        "labeled": call_session["labeled"],
                    })
                last = tails[-1] if tails else (None, 0.0, None)
                jobs.put(
                    {
                        "audio": last[2],
                        "sid": sid,
                        "mode": "call",
                        "final": True,
                        "path": path,
                        "duration_sec": duration_sec,
                        "ts": last[1],
                        "side": last[0] or "mic",
                        "labeled": call_session["labeled"],
                    }
                )

            # пока идёт запись — пробуем отрезать готовый кусок в паузе
            if session["active"]:
                if time.time() - session["start_ts"] > MAX_SESSION_SEC:
                    log("[rec] hands-free session hit 5-min cap — auto-stopping")
                    ctrl.put("stop")
                    continue
                if session.get("live"):
                    # печать по ходу речи: весь новый звук сразу воркеру —
                    # он сам решает, когда прогнать модель и что напечатать
                    try:
                        fresh = recorder.drain_16k()
                    except Exception as e:
                        fresh = None
                        log(f"[!] live drain: {e}")
                    if fresh is not None and len(fresh):
                        jobs.put({
                            "audio": fresh, "sid": session["id"],
                            "final": False, "live": True,
                        })
                else:
                    try:
                        chunk = recorder.take_chunk(
                            min_sec=streaming.CHUNK_SEC,
                            target_sec=streaming.CHUNK_SEC,
                            hard_max_sec=streaming.CHUNK_HARD_MAX_SEC,
                        )
                    except Exception as e:
                        chunk = None
                        log(f"[!] take_chunk: {e}")
                    if chunk is not None and not streaming.is_silent(chunk):
                        jobs.put(
                            {"audio": chunk, "sid": session["id"], "final": False}
                        )

            # пока идёт звонок — та же логика, отдельным Recorder-инстансом
            if call_session["active"]:
                if time.time() - call_session["start_ts"] > MAX_CALL_SESSION_SEC:
                    log("[call] hit safety cap — auto-stopping")
                    ctrl.put("call_stop")
                    continue
                call_recorder = call_recorder_holder["obj"]
                recovery = call_health_holder["recovery"]
                channels = call_health_holder["channels"]
                now_mono = time.monotonic()

                # снять готовые куски; исключение — сигнал сбоя потока.
                # У авто-захвата дорожки раздельные: каждая режется и
                # распознаётся сама по себе (правильный язык на каждой стороне)
                # и несёт метку времени для хронологии.
                failed = False
                ready = []  # [(side, ts, audio)]
                try:
                    if call_recorder is None:
                        pass
                    elif hasattr(call_recorder, "take_labeled_chunks"):
                        ready = call_recorder.take_labeled_chunks(
                            min_sec=streaming.CHUNK_SEC,
                            target_sec=streaming.CHUNK_SEC,
                            hard_max_sec=streaming.CHUNK_HARD_MAX_SEC,
                        )
                    else:
                        c = call_recorder.take_chunk(
                            min_sec=streaming.CHUNK_SEC,
                            target_sec=streaming.CHUNK_SEC,
                            hard_max_sec=streaming.CHUNK_HARD_MAX_SEC,
                        )
                        if c is not None:
                            elapsed = time.time() - call_session["start_ts"]
                            ready = [("mic", max(0.0, elapsed - len(c) / 16000.0), c)]
                except Exception as e:
                    failed = True
                    log(f"[!] call take_chunk: {e}")

                # второй сигнал сбоя: кадры перестали приходить (устройство
                # пропало/сменилось на лету — наушники, отвал агрегата)
                stalled = (
                    call_recorder is not None
                    and call_recorder.seconds_since_last_frame(now_mono) > CALL_STALL_SEC
                )

                if failed or stalled:
                    action = (
                        recovery.record_failure(now_mono)
                        if recovery is not None
                        else call_health.GIVE_UP
                    )
                    if action == call_health.RECOVER:
                        gap = max(
                            1,
                            int(round(call_recorder.seconds_since_last_frame(now_mono)))
                            if stalled and call_recorder is not None
                            else 1,
                        )
                        log(f"[call] аудиопоток встал/сбоил — переоткрываю (gap≈{gap}s)")
                        if call_recorder is not None and _open_mic(
                            call_recorder.restart_stream, grace=CALL_OPEN_GRACE_SEC
                        ):
                            # метка провала — через воркер в call_lines,
                            # чтобы пережить finalize (не пишем в файл напрямую)
                            jobs.put(
                                {
                                    "marker": CALL_GAP_MARKER_TMPL.format(n=gap),
                                    "sid": f"call-{call_session['id']}",
                                    "mode": "call",
                                    "path": call_session["path"],
                                    "ts": max(0.0, time.time() - call_session["start_ts"]),
                                }
                            )
                        # если restart не удался — на следующих тиках снова
                        # failure/stall, и политика добьёт бюджет до GIVE_UP
                    elif action == call_health.GIVE_UP:
                        log("[call] не удалось восстановить аудио — авто-стоп")
                        notify(
                            "Voice Type",
                            "Не удалось восстановить аудио звонка — запись остановлена",
                        )
                        ctrl.put("call_stop")
                    # WAIT либо только что сделали RECOVER — чанк в этот тик не отдаём
                    continue

                # поток здоров: обнулить бюджет попыток и проверить, не пропал ли
                # один из источников (твой микрофон жив, звук собеседника исчез)
                if recovery is not None:
                    recovery.reset()
                # per-channel «умер источник» — только для Recorder (у него есть
                # channel_levels); у авто-захвата дорожки и так раздельные
                if (
                    channels is not None
                    and call_recorder is not None
                    and hasattr(call_recorder, "channel_levels")
                ):
                    dead = channels.update(call_recorder.channel_levels, now_mono)
                    if dead:
                        notify(
                            "Voice Type",
                            "Похоже, один из источников звука звонка пропал "
                            "(наушники?). Запись продолжается — проверьте маршрутизацию",
                        )

                for side, ts, audio in ready:
                    if audio is None or streaming.is_silent(audio):
                        continue
                    jobs.put(
                        {
                            "audio": audio,
                            "sid": f"call-{call_session['id']}",
                            "mode": "call",
                            "final": False,
                            "path": call_session["path"],
                            "ts": ts,
                            "side": side,
                            "labeled": call_session["labeled"],
                        }
                    )

    def _cancel_pending_timer():
        if pending_timer["t"] is not None:
            pending_timer["t"].cancel()
            pending_timer["t"] = None

    def _arm_pending_timer():
        _cancel_pending_timer()

        def _fire():
            with gesture_lock:
                _apply_actions(gr.on_timeout(time.time()), None)

        t = threading.Timer(gr.window, _fire)
        t.daemon = True
        pending_timer["t"] = t
        t.start()

    def _apply_actions(actions, key):
        for a in actions:
            if a == gestures.START:
                state["value"] = "recording"
                session["active"] = True
                # калибровка watchdog: сразу после реального нажатия Quartz
                # обязан видеть клавишу нажатой — иначе опросу верить нельзя
                # (например, fn) и watchdog для этой клавиши отключается
                watchdog["key"] = key
                watchdog["trusted"] = key is not None and _hotkey_is_down(key) is True
                watchdog["misses"] = 0
                play_event("dictation_start")
                ctrl.put("start")
            elif a == gestures.FINALIZE:
                watchdog["stop_at"] = time.time()
                play_event("dictation_stop")
                ctrl.put("stop")
            elif a == gestures.ARM_TIMER:
                _arm_pending_timer()
            elif a == gestures.DISARM_TIMER:
                _cancel_pending_timer()
                notify("Voice Type", "Hands-free — tap the key again to stop")

    def _handle_release(now):
        """Обработать отпускание хоткея (реальное или от watchdog)."""
        with gesture_lock:
            _apply_actions(gr.on_release(now), None)

    def on_press(key):
        try:
            if not enabled["value"]:
                return
            if key == hotkey_obj_holder["key"]:
                if call_session["active"]:
                    # звонок пишется — диктовку не стартуем поверх; иконка
                    # на пару секунд показывает звонок (важно в скрытом режиме)
                    call_peek["until"] = time.time() + menubar_icon.PEEK_SEC
                    return
                with gesture_lock:
                    _apply_actions(gr.on_press(time.time()), key)
            elif key == call_hotkey_obj_holder["key"]:
                if session["active"]:
                    return  # диктовка идёт — звонок не стартуем поверх неё
                action = ct.on_press(time.time())
                if action == "call_start":
                    call_session["active"] = True
                if action is not None:
                    ctrl.put(action)
        except Exception as e:
            log(f"[!] on_press: {e}")

    def on_release(key):
        try:
            if not enabled["value"]:
                return
            if key == hotkey_obj_holder["key"]:
                _handle_release(time.time())
            elif key == call_hotkey_obj_holder["key"]:
                ct.on_release(time.time())
        except Exception as e:
            log(f"[!] on_release: {e}")

    # кнопки мыши как хоткей: свой перехват событий мыши, только пока кнопка
    # назначена; нажатия идут в те же on_press / on_release, что и клавиатура
    mouse_keys = mouse_hotkey.MouseHotkeys(
        on_press, on_release, enabled=lambda: enabled["value"], log=log
    )

    def sync_mouse_buttons():
        mouse_keys.set_buttons({
            k.number
            for k in (hotkey_obj_holder["key"], call_hotkey_obj_holder["key"])
            if mouse_hotkey.is_mouse(k)
        })

    # ── определение звонков: кто держит микрофон (mic_users + call_detect) ──
    mic_state = {"on_mic": frozenset(), "names": {}}

    def own_pids():
        """Наш процесс и хелпер системного звука — не «программа звонка»."""
        pids = {os.getpid()}
        helper = getattr(call_recorder_holder["obj"], "helper_pid", None)
        if helper:
            pids.add(helper)
        return pids

    def offer_ident(key):
        return f"call-ask:{key}"

    def app_label(key):
        return mic_state["names"].get(key) or i18n.t("call.other_app")

    call_offer = offer_prompt.OfferPrompt(log=log)

    def on_offer_answer(key, answer):
        if answer == "record":
            record_from_offer({"app": key})
        elif answer == "ignore" and call_detect.ignorable(key):
            name = app_label(key)
            call_ignore["value"] = {**call_ignore["value"], key: name}
            config.update(call_detect_ignore=call_ignore["value"])
            log(f"[call-detect] never offer for {name} ({key})")
        else:
            log(f"[call-detect] offer dismissed ({app_label(key)})")

    def offer_call(key):
        name = app_label(key)
        # своя плашка: системные уведомления Voice Type macOS может не
        # показывать вовсе (см. offer_prompt); уведомление — запасной путь
        payload = {
            "title": i18n.t("offer.title", app=name),
            "body": i18n.t("offer.body.autostop" if call_auto_stop["value"] else "offer.body"),
            "record": i18n.t("offer.record"),
            "dismiss": i18n.t("offer.dismiss"),
            "hint": i18n.t("offer.hint"),
            "key": i18n.key_cap(current_call_hotkey["value"]),
            # без bundle id программу не запомнить — кнопки нет
            "ignore": i18n.t("offer.ignore", app=name) if call_detect.ignorable(key) else None,
        }
        if call_offer.show(key, payload, on_offer_answer):
            log(f"[call-detect] offer panel: {name} ({key}) holds the microphone")
            return
        if _notifier.native:
            body = i18n.t("notify.call_offer", app=name)
        else:  # osascript-уведомление не кликается — подскажем клавишу
            body = i18n.t(
                "notify.call_offer.press",
                app=name,
                key=i18n.key_name(current_call_hotkey["value"]),
            )
        log(f"[call-detect] offer: {name} ({key}) holds the microphone")
        _notifier.notify(
            "Voice Type", body, ident=offer_ident(key),
            user_info={"action": "record_call", "app": key},
        )

    def record_from_offer(info):
        key = str(info.get("app") or "")
        if key not in mic_state["on_mic"] or call_session["active"] or session["active"]:
            log(f"[call-detect] offer click ignored ({key})")
            return
        log(f"[call-detect] recording from the offer ({app_label(key)})")
        start_or_stop_call()

    _notifier.on_action("record_call", record_from_offer)

    def call_detect_loop():
        det = call_detect.Detector()
        errors = set()
        while True:
            time.sleep(call_detect.POLL_SEC)
            try:
                recording = bool(call_session["active"])
                clients = mic_users.snapshot(own_pids(), need_output=recording, log=log)
                use = mic_users.usage(clients)
                mic_state["on_mic"] = use.on_mic
                mic_state["names"].update(use.names)
                if recording and call_offer.showing:
                    call_offer.withdraw()  # запись уже идёт (клавиша/меню)
                events = det.poll(
                    time.time(), use.on_mic, use.playing,
                    recording=recording,
                    busy=bool(session["active"]) or not enabled["value"],
                    ask=call_detect_mode["value"] == "ask",
                    auto_stop=call_auto_stop["value"],
                    ignore=call_ignore["value"],
                )
                for ev in events:
                    if isinstance(ev, call_detect.Ask):
                        offer_call(ev.key)
                    elif isinstance(ev, call_detect.Withdraw):
                        call_offer.withdraw(ev.key)
                        _notifier.withdraw(offer_ident(ev.key))
                    elif isinstance(ev, call_detect.Stop) and call_session["active"]:
                        log(
                            f"[call] auto-stop: {app_label(ev.key)} left the "
                            f"microphone {int(ev.quiet_for)}s ago"
                        )
                        ctrl.put("call_stop")
                        menu_dirty["value"] = True
            except Exception as e:
                k = f"{type(e).__name__}: {e}"
                if k not in errors:
                    errors.add(k)
                    log(f"[!] call-detect: {k}", err=True)

    if mic_users.is_supported():
        threading.Thread(target=call_detect_loop, name="call-detect", daemon=True).start()
    else:
        log("[call-detect] Core Audio process list unavailable (macOS < 14.2) — off")

    threading.Thread(target=control_loop, daemon=True).start()
    listener = keyboard.Listener(on_press=on_press, on_release=on_release)
    listener.daemon = True
    listener.start()
    sync_mouse_buttons()

    get_transcriber()
    warm_polisher_async()

    print(
        f"[+] Voice Type v{__version__} started. Hotkey: {current_hotkey['value']}. "
        f"Model: {current_model['value']}"
    )
    print("[+] Look for the 🎙 icon in the menubar (top-right).")

    # Работаем как menubar-утилита (accessory): без иконки в Dock и без меню
    # приложения в строке меню. Иначе при запуске из .app процесс Python.app
    # регистрируется как обычное foreground-приложение, и статус-иконка
    # конфликтует с меню приложения (особенно на дисплеях с вырезом).
    try:
        from AppKit import (
            NSApplication,
            NSApplicationActivationPolicyAccessory,
        )

        NSApplication.sharedApplication().setActivationPolicy_(
            NSApplicationActivationPolicyAccessory
        )
    except Exception as e:  # pragma: no cover - только на не-macOS / без pyobjc
        print(f"[!] Failed to enable accessory mode: {e}", file=sys.stderr)

    # Гарантированный запрос доступа к микрофону в контексте приложения. Делаем
    # ПОСЛЕ старта run loop (в фоновом потоке с задержкой) — иначе системный
    # диалог не может отобразиться и запрос мгновенно отклоняется. Нужно, чтобы
    # приложение снова оказалось в System Settings → Microphone и получило грант
    # (PortAudio сам промпт не поднимает).
    def _bootstrap_mic():
        import time as _t

        _t.sleep(2.5)
        try:
            import AVFoundation as _AVF  # type: ignore

            st = _AVF.AVCaptureDevice.authorizationStatusForMediaType_("soun")
            log(f"[mic] authorization status: {int(st)} (3=authorized)")
            if int(st) != 3 and perm_prompts_at_start:
                _AVF.AVCaptureDevice.requestAccessForMediaType_completionHandler_(
                    "soun", lambda g: log(f"[mic] access {'granted' if g else 'denied'}")
                )
        except Exception as _e:
            log(f"[mic] permission bootstrap failed: {_e}")

    threading.Thread(target=_bootstrap_mic, daemon=True).start()

    VoiceTypeApp().run()


def main():
    ap = argparse.ArgumentParser(
        description="Just Voice Type — local push-to-talk dictation with menubar UI."
    )
    ap.add_argument("--engine", choices=("mlx", "faster"), default="mlx")
    ap.add_argument("--model", default=None)
    ap.add_argument(
        "--lang",
        default="auto",
        help="Начальный язык: ru / uk / en / auto. Можно менять налету в menubar.",
    )
    ap.add_argument(
        "--hotkey",
        default="right_option",
        help="right_option, left_option, fn, right_shift, f13..f19, "
        "mouse4 (mouse Back), mouse5 (mouse Forward).",
    )
    ap.add_argument(
        "--no-paste",
        action="store_true",
        help="Не эмулировать Cmd+V — только класть в буфер обмена.",
    )
    ap.add_argument(
        "--restore-clipboard",
        action="store_true",
        help="Восстанавливать прежнее содержимое буфера через 0.4с после вставки. "
        "По умолчанию ВЫКЛЮЧЕНО — распознанный текст остаётся в буфере, и вы можете "
        "вставить его Cmd+V в любое окно когда угодно.",
    )
    # обратная совместимость со старым флагом:
    ap.add_argument("--no-restore-clipboard", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument(
        "--notify",
        action="store_true",
        help="Показывать macOS-уведомление с распознанным текстом.",
    )
    args = ap.parse_args()

    # args.model остаётся None, если флаг не передан: run_app подставит
    # модель из конфига (выбор в меню) или дефолтную large-v3
    run_app(args)


if __name__ == "__main__":
    main()
