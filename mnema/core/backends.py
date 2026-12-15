"""Transcription engines: Parakeet, GigaAM and Cohere on this machine, OpenAI in the cloud.

Heavy imports are lazy, inside methods, so the module imports on any platform. ENGINES is the
registry: automatic choice, CLI --backend, the app's and the server's Recognition list all
follow it.
"""

from __future__ import annotations

import logging
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, ClassVar, NamedTuple, Protocol, runtime_checkable

from ..i18n import _
from . import asr_engine, base, gigaam, parakeet, vad
from .asr_engine import SR, Word, group_speech
from .audio import extract_audio
from .base import MediaError, Progress, noop
from .models import Segment, Transcript

logger = logging.getLogger(__name__)


AUTO = "auto"


@runtime_checkable
class TranscriptionBackend(Protocol):
    """Backend contract: recognize a source file into a Transcript."""

    name: str
    model: str  # the engine's model or weights; the CLI panel shows the actual choice

    def available(self) -> bool:
        """Whether the backend works on this machine (platform, dependencies)."""
        ...

    def run(
        self,
        src: Path,
        *,
        lang: str | None = None,
        total_duration: float = 0.0,
        on: Progress = noop,
    ) -> Transcript: ...


class Engine:
    """A recognition engine. A new one is a subclass listed in ENGINES plus its pyproject
    extra; the CLI, the app's and the server's Recognition lists follow from ENGINES."""

    id: ClassVar[str]  # the choice in settings, bar.json and the CLI
    title: ClassVar[str]  # a product name, shown as is
    extra: ClassVar[str]  # the pyproject extra that installs it
    langs: ClassVar[frozenset[str] | None] = None  # None: any language
    cloud: ClassVar[bool] = False  # sends the audio out: chosen only by name, never automatically
    mac_only: ClassVar[bool] = False
    name: str  # recorded in history as the track's engine
    model: str

    @classmethod
    def create(cls, model: str | None = None) -> TranscriptionBackend:
        """The backend for an explicit choice; model applies to engines with several."""
        return cls()

    @classmethod
    def here(cls) -> bool:
        """Whether this kind of machine has the engine at all."""
        return base.STANDALONE or not cls.mac_only

    @classmethod
    def supports(cls, lang: str | None) -> bool:
        return lang is None or cls.langs is None or lang in cls.langs

    def available(self) -> bool:
        raise NotImplementedError

    def run(
        self,
        src: Path,
        *,
        lang: str | None = None,
        total_duration: float = 0.0,
        on: Progress = noop,
    ) -> Transcript:
        raise NotImplementedError


def _asr_cpu_threads() -> int:
    """auto uses every available CPU; MNEMA_ASR_THREADS sets a manual limit."""
    from .settings import available_cpu_threads, requested_asr_threads

    requested = requested_asr_threads()
    available = available_cpu_threads()
    return available if requested == "auto" else min(requested, available)


ONLY_CLOUD = "This language is recognized only in the cloud"
OTHER_ENGINE = "{engine} does not recognize this language. Choose another engine"


class LanguageRefused(MediaError):
    """The choice cannot recognize this language; the text is the user's."""


class OnlyCloud(LanguageRefused):
    """A language no local engine has: the remark says so; the audio never goes out by itself."""

    def __init__(self) -> None:
        super().__init__(_(ONLY_CLOUD))


class LocalEngine(Engine):
    """An engine of this machine: its recognizer (asr_engine.local_recognizer) gives words, the
    replies, the language name and the cleanup are one code."""

    extra = "parakeet"  # every ONNX engine needs the same packages

    def available(self) -> bool:
        return self.here() and asr_engine.local_recognizer(self.id).available()

    def run(
        self,
        src: Path,
        *,
        lang: str | None = None,
        total_duration: float = 0.0,
        on: Progress = noop,
    ) -> Transcript:
        if problem := language_problem(self.id, lang):
            raise problem
        heard = _heard(src, self.id, lang, on)
        words = [
            w.model_copy(
                update={"start": max(w.start - _PAD_S, 0.0), "end": max(w.end - _PAD_S, 0.0)}
            )
            for w in heard.words
        ]
        segments = asr_engine.replies(words)
        if lang is None:
            lang = parakeet.guess_lang(" ".join(s.text for s in segments))
        segments = parakeet.tidy(segments, lang)
        if heard.engine == GigaamBackend.id:
            segments = gigaam.tidy(segments, lang)
        text = " ".join(s.text for s in segments).strip()
        return Transcript(text=text, segments=segments, language=lang, engine=heard.engine)


class ParakeetBackend(LocalEngine):
    """Parakeet Ultra: 25 European languages, the language named from the text."""

    id = name = "parakeet"
    title, langs = "Parakeet", parakeet.LANGS
    model = parakeet.MODEL


class GigaamBackend(LocalEngine):
    """GigaAM-v4: Russian, with the English said in it."""

    id = name = "gigaam"
    title, langs = "GigaAM", gigaam.LANGS
    model = gigaam.MODEL

    @classmethod
    def here(cls) -> bool:
        """Its CoreML models need macOS 15."""
        return not base.STANDALONE or base.macos_version() >= 15


class CohereBackend(LocalEngine):
    """Cohere Transcribe 2.0 nano: English and 13 more languages, only on the Mac."""

    id = name = "cohere"
    title = "Cohere"
    langs = frozenset("ar de el en es fr it ja ko nl pl pt vi zh".split())
    model = "cohere-transcribe-2.0-nano"
    mac_only = True


class AutoBackend(LocalEngine):
    """Automatic without a language: Parakeet hears a sample of each track, and the language it
    names picks the engine."""

    id = name = AUTO
    title = "Automatic"
    model = AUTO

    def available(self) -> bool:
        return ParakeetBackend().available()


_PAD_S = 0.3  # silence before the speech in the WAV a recognizer hears, not in the recording
# Automatic choice by the language: this one if the machine has it, then the registry order.
# GigaAM is not for English: in long recordings it leaves out whole phrases.
_BEST = {"ru": GigaamBackend, "en": CohereBackend}
_SAMPLE_S = 60.0  # speech that names the language of a longer track
_SAMPLE_WINDOW_S = 15.0
_SHORT_TEXT = 200  # letters: a short phrase may lack the letters only Russian has
DETECTING = "Detecting the language…"


def best_engine(lang: str | None) -> type[Engine] | None:
    """This machine's engine for a language under automatic choice; None: none has it."""
    if lang is None:
        return ParakeetBackend if ParakeetBackend().available() else None
    best = _BEST.get(lang)
    order = [*([best] if best else []), *_local()]
    return next((e for e in order if e.supports(lang) and e().available()), None)


def language_problem(choice: str, lang: str | None) -> LanguageRefused | None:
    """Why this choice cannot take the language on this kind of machine, or None. Packages and
    models are not checked."""
    if lang is None or is_cloud(choice):
        return None
    chosen = engine(choice)
    if not any(e.here() and e.supports(lang) for e in _local()):
        return OnlyCloud()
    if chosen is None or chosen.supports(lang):
        return None
    return LanguageRefused(_(OTHER_ENGINE, engine=chosen.title))


class _Heard(NamedTuple):
    words: list[Word]
    engine: str  # the one that recognized: automatic choice decides by the track


def _recognize(wavs: list[Path], choice: str, lang: str | None, on: Progress) -> list[_Heard]:
    """The words of each prepared track by the chosen engine or, automatically, by the one for
    the track's language."""
    if choice != AUTO:
        found = asr_engine.tracks(asr_engine.local_recognizer(choice), wavs, lang=lang, on=on)
        return [_Heard(words, choice) for words in found]
    with tempfile.TemporaryDirectory() as tmp:
        langs, whole = _languages(wavs, Path(tmp), on)
    result: dict[int, _Heard] = {i: _Heard(w, ParakeetBackend.id) for i, w in whole.items()}
    groups: dict[tuple[type[Engine], str | None], list[int]] = {}
    for i, found_lang in enumerate(langs):
        chosen = best_engine(found_lang) or ParakeetBackend
        if chosen is not ParakeetBackend:
            result.pop(i, None)
        if i not in result:
            told = None if chosen is ParakeetBackend else found_lang
            groups.setdefault((chosen, told), []).append(i)
    slices = base.phased(on, *(float(len(i)) for i in groups.values()))
    for ((chosen, told), indices), slice_on in zip(groups.items(), slices, strict=True):
        tracks = [wavs[i] for i in indices]
        try:
            heard = _recognize(tracks, chosen.id, told, slice_on)
        except MediaError:
            if chosen is ParakeetBackend:
                raise
            # its model did not download, or this Mac's app is older: Parakeet is already here
            logger.warning("%s failed, Parakeet takes over", chosen.title, exc_info=True)
            heard = _recognize(tracks, ParakeetBackend.id, None, slice_on)
        result.update(zip(indices, heard, strict=True))
    return [result[i] for i in range(len(wavs))]


def _languages(
    wavs: list[Path], tmp: Path, on: Progress
) -> tuple[list[str | None], dict[int, list[Word]]]:
    """Each track's language by what Parakeet hears in it, and the words of the tracks short
    enough to be heard whole. A track that does not tell takes the language of the others."""

    def detecting(_fraction: float | None, message: str) -> None:
        on(None, message if message == _(parakeet.DOWNLOADING) else _(DETECTING))

    recognizer = asr_engine.local_recognizer(ParakeetBackend.id)
    detecting(None, "")
    samples: list[Path] = []
    short: set[int] = set()
    for i, wav in enumerate(wavs):
        if asr_engine.wav_seconds(wav) <= _SAMPLE_S:
            short.add(i)
            samples.append(wav)
        else:
            samples.append(_sample(recognizer, wav, tmp / f"{i}.wav"))
    heard = asr_engine.tracks(recognizer, samples, on=detecting)
    langs: list[str | None] = [_spoken_lang(" ".join(w.text for w in ws)) for ws in heard]
    known = {lang for lang in langs if lang}
    if len(known) == 1:
        langs = [lang or next(iter(known)) for lang in langs]
    return langs, {i: heard[i] for i in short}


def _sample(recognizer: asr_engine.Recognizer, wav: Path, dst: Path) -> Path:
    """Up to a minute of speech from all over the track."""
    window = int(_SAMPLE_WINDOW_S * SR)
    spans = group_speech(recognizer.speech(wav, max_s=_SAMPLE_WINDOW_S), window, SR)
    count = int(_SAMPLE_S / _SAMPLE_WINDOW_S)
    longest = sorted(spans, key=lambda s: s[0] - s[1])[: count * 4]  # not a cough or a "yes"
    spread = sorted(longest)
    if len(spread) > count:
        spread = [spread[i * (len(spread) - 1) // (count - 1)] for i in range(count)]
    return asr_engine.cut_wav(wav, spread, dst)


def _spoken_lang(text: str) -> str | None:
    """The language when the text leaves no doubt; in a short phrase, Cyrillic without a letter
    of the neighbouring languages is Russian."""
    if found := parakeet.sure_lang(text):
        return found
    letters = [c for c in text.lower() if c.isalpha()]
    plain = len(letters) <= _SHORT_TEXT and parakeet.only_russian(letters)
    return "ru" if plain else None


def _track_wav(src: Path, dst: Path, on: Progress) -> Path:
    return extract_audio(src, dst, pad_start_ms=int(_PAD_S * 1000), on=on)


class _Together:
    """Tracks of one recording for one request; what was heard is kept until asked for."""

    def __init__(self, sources: list[Path], on: Progress) -> None:
        self.sources = [s.resolve() for s in sources]
        self.on = on
        self.heard: dict[Path, _Heard] | None = None
        self.failed = False

    def recognize(self, choice: str, lang: str | None) -> dict[Path, _Heard]:
        def extracting(_fraction: float | None, message: str) -> None:
            self.on(None, message)  # the share of the recognition, not of the extraction

        with tempfile.TemporaryDirectory() as tmp:
            wavs = [
                _track_wav(s, Path(tmp) / f"{i}.wav", extracting)
                for i, s in enumerate(self.sources)
            ]
            tracks = _recognize(wavs, choice, lang, self.on)
        return dict(zip(self.sources, tracks, strict=True))


_TOGETHER: ContextVar[_Together | None] = ContextVar("mnema_tracks_together", default=None)


@contextmanager
def recognized_together(sources: list[Path], on: Progress = noop) -> Iterator[None]:
    """On the Mac, the tracks of one recording go to mnema-asr in one request, so the model
    loads once: the first track asked for brings the words of all of them (progress over all
    tracks goes to on, a stop from on stops the helper), the others take theirs. A failed
    request leaves each later track to its own request. Elsewhere, and for the cloud, every
    track goes as before."""
    if not base.STANDALONE or len(sources) < 2:
        yield
        return
    token = _TOGETHER.set(_Together(sources, on))
    try:
        yield
    finally:
        _TOGETHER.reset(token)


def _heard(src: Path, choice: str, lang: str | None, on: Progress) -> _Heard:
    """The track's words: from the recording's one request, or recognized alone."""
    together = _TOGETHER.get()
    key = src.resolve()
    if together is not None and not together.failed and key in together.sources:
        if together.heard is None:
            try:
                together.heard = together.recognize(choice, lang)
            except MediaError:
                together.failed = True
                raise
        if (heard := together.heard.pop(key, None)) is not None:
            return heard
    with tempfile.TemporaryDirectory() as tmp:
        return _recognize([_track_wav(src, Path(tmp) / "audio.wav", on)], choice, lang, on)[0]


# OpenAI in the cloud: the user's choice is the model, the key is the user's recognition key
CLOUD_MODELS = ("openai/gpt-transcribe",)
_OLD_CLOUD = frozenset({"openai/gpt-4o-transcribe", "openai/gpt-4o-mini-transcribe"})
NO_CLOUD_KEY = "No OpenAI key for recognition. Set it in Mnema settings on the Mac"
_CLOUD_PART_S = 150.0  # the output limit is not documented: a longer part might be cut short
_CLOUD_WINDOW_S = 15.0
_CLOUD_JOIN_S = 1.5  # a longer pause ends the window
_CLOUD_SHORT_S = 5.0  # a shorter window may come back as a false line: it is told the language
_CLOUD_LANG_WORDS = 30
_CLOUD_REQUESTS = 4


class NoCloudKey(MediaError):
    """Cloud recognition without the user's OpenAI key: the remark says so, not "an error"."""

    def __init__(self) -> None:
        super().__init__(_(NO_CLOUD_KEY))


def is_cloud(choice: str | None) -> bool:
    """Whether the choice is cloud recognition, of an earlier version too: the audio goes to
    OpenAI."""
    return choice in CLOUD_MODELS or choice in _OLD_CLOUD


def _is_track(src: Path) -> bool:
    """Already PCM16 mono 16 kHz (a Mnema track): no extraction needed."""
    import wave

    try:
        with wave.open(str(src)) as w:
            return (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, SR)
    except (OSError, EOFError, wave.Error):
        return False


def _wav_bytes(wav: Path, start: int, end: int) -> bytes:
    """Samples [start, end) of the track as a separate in-memory WAV."""
    import io
    import wave

    with wave.open(str(wav)) as src:
        src.setpos(start)
        frames = src.readframes(end - start)
        params = src.getparams()
    out = io.BytesIO()
    with wave.open(out, "wb") as dst:
        dst.setparams(params)
        dst.writeframes(frames)
    return out.getvalue()


def _answer_text(answer: Any) -> str:
    text = answer.get("text") if isinstance(answer, dict) else getattr(answer, "text", None)
    return str(text or "").strip()


class CloudBackend(Engine):
    """OpenAI recognition: this machine's speech search cuts the track into windows, each one
    request; several requests at once. Without a chosen language the model detects it, and short
    windows go last with the one the longer windows leave no doubt about. A failure after retries
    propagates: no other engine takes over."""

    id = "cloud"
    title, extra, cloud = "OpenAI", "parakeet", True

    def __init__(self, model: str = CLOUD_MODELS[0], key: str | None = None):
        self.name = self.model = model
        self.key = key  # comes with the job through the pipe, never from this process's files

    @classmethod
    def create(cls, model: str | None = None) -> TranscriptionBackend:
        return cls(retired(model) if model else CLOUD_MODELS[0])

    def available(self) -> bool:
        import importlib.util

        # speech search of this machine: mnema-asr on the Mac, silero ONNX elsewhere
        search = asr_engine.local_recognizer().available if base.STANDALONE else vad.available
        return importlib.util.find_spec("litellm") is not None and search()

    def run(
        self,
        src: Path,
        *,
        lang: str | None = None,
        total_duration: float = 0.0,
        on: Progress = noop,
    ) -> Transcript:
        if not self.key:
            raise NoCloudKey
        with tempfile.TemporaryDirectory() as tmp:
            wav = src if _is_track(src) else extract_audio(src, Path(tmp) / "audio.wav", on=on)
            on(None, _("Looking for speech…"))
            speech = asr_engine.local_recognizer().speech(wav, max_s=_CLOUD_PART_S)
            windows = group_speech(speech, int(_CLOUD_WINDOW_S * SR), int(_CLOUD_JOIN_S * SR))
            segments = self._recognize(wav, windows, lang, on)
        text = " ".join(s.text for s in segments)
        return Transcript(text=text, segments=segments, language=lang)

    def _recognize(
        self, wav: Path, windows: list[tuple[int, int]], lang: str | None, on: Progress
    ) -> list[Segment]:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        lock = threading.Lock()
        done: dict[int, str] = {}
        finished = 0

        def report(fraction: float | None, message: str) -> None:
            with lock:
                on(fraction, message)

        def recognize(index: int, language: str | None) -> None:
            s, e = windows[index]
            done[index] = self._ask(_wav_bytes(wav, s, e), language, report)

        def ask_all(indices: list[int], language: str | None) -> None:
            nonlocal finished
            for future in as_completed([pool.submit(recognize, i, language) for i in indices]):
                future.result()
                finished += 1
                report(finished / len(windows), _("Recognizing…"))

        short = int(_CLOUD_SHORT_S * SR)
        spoken = [i for i, (s, e) in enumerate(windows) if e - s >= short]
        rest = [i for i, (s, e) in enumerate(windows) if e - s < short]
        on(0.0, _("Recognizing…"))
        pool = ThreadPoolExecutor(_CLOUD_REQUESTS, thread_name_prefix="cloud-asr")
        try:
            ask_all(spoken, lang)
            heard = " ".join(done[i] for i in spoken)
            enough = len(heard.split()) >= _CLOUD_LANG_WORDS
            ask_all(rest, lang or (parakeet.sure_lang(heard) if enough else None))
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return [
            Segment(start=s / SR, end=e / SR, text=done[i])
            for i, (s, e) in enumerate(windows)
            if done[i]
        ]

    def _ask(self, data: bytes, lang: str | None, on: Progress) -> str:
        """One request; overload, 5xx and timeouts are retried as for text models."""
        import litellm

        from ..llm.claude import _pause, _retry_wait

        litellm.suppress_debug_info = True
        retries = 0
        while True:
            try:
                answer = litellm.transcription(
                    model=self.model,
                    file=("speech.wav", data),
                    api_key=self.key,
                    response_format="json",  # litellm's default here is Whisper's verbose_json
                    languages=[lang] if lang else None,
                )
            except Exception as e:
                wait = _retry_wait(e, retries, live=False, started=False)
                if wait is None:
                    raise
                retries += 1
                _pause(wait, on)
                continue
            return _answer_text(answer)


# The registry: the local engines first, then the cloud.
ENGINES: tuple[type[Engine], ...] = (
    ParakeetBackend,
    GigaamBackend,
    CohereBackend,
    CloudBackend,
)
# Saved choices of earlier versions (bar.json, the phone, server jobs, an old CLI): exact ids.
_RETIRED = frozenset(
    {"whisper", "mlx", "whisperx", "groq/whisper-large-v3", "groq/whisper-large-v3-turbo"}
)


def retired(choice: str) -> str:
    """The choice as it works now: a cloud model of an earlier version is the current one, an
    engine that is gone is automatic."""
    if choice in _OLD_CLOUD:
        return CLOUD_MODELS[0]
    return AUTO if choice in _RETIRED else choice


def _no_engine() -> str:
    if base.STANDALONE:  # the Mac recognizes only with mnema-asr of Mnema.app, not with extras
        from .mac_helper import problem

        if found := problem():
            return found
    return _(
        "No transcription engine is installed: install the full extra (uv sync --extra full) "
        "or set a runner (--runner/MNEMA_RUNNER)."
    )


def not_installed(title: str) -> str:
    """The refusal of an engine chosen by name that cannot run here; on the Mac without
    Mnema.app it is the same as without any engine."""
    if base.STANDALONE:
        from .mac_helper import problem

        if found := problem():
            return found
    return _("{name} recognition is not installed on this computer", name=title)


def engine(choice: str) -> type[Engine] | None:
    """The registered engine of this choice, or None (auto, unknown)."""
    if is_cloud(choice):
        return next((e for e in ENGINES if e.cloud), None)
    return next((e for e in ENGINES if not e.cloud and e.id == choice), None)


def _local() -> list[type[Engine]]:
    return [e for e in ENGINES if not e.cloud]


def installed_engines() -> list[type[Engine]]:
    """Registered local engines this machine can run (packages only, no models)."""
    return [e for e in _local() if e().available()]


def backend_choices() -> list[str]:
    """CLI --backend: automatic, every local engine and the cloud models."""
    return [AUTO, *(e.id for e in _local() if e.here()), *CLOUD_MODELS]


def engines_available() -> bool:
    """Whether this machine has any transcription engine. Loads no models."""
    return bool(installed_engines())


def select_backend(
    name: str = AUTO,
    *,
    model: str | None = None,
    lang: str | None = None,
) -> TranscriptionBackend:
    """The backend by name, or by automatic choice.

    An engine named explicitly is returned as is (the caller checks available()). AUTO: the
    best installed engine for the language; without one, the language of the recording decides
    (AutoBackend). A language none of them has is recognized only in the cloud, and the audio
    never goes there by itself.
    """
    name = str(name)
    found = engine(name)
    if found is not None:
        return found.create(name if found.cloud else model)
    if name != AUTO:
        allowed = ", ".join(backend_choices())
        raise MediaError(_("Unknown backend: {name} ({allowed})", name=name, allowed=allowed))
    if problem := language_problem(name, lang):
        raise problem
    best = best_engine(lang)
    if best is None:
        raise MediaError(_no_engine())
    if lang is None and len(installed_engines()) > 1:
        return AutoBackend()
    return best()
