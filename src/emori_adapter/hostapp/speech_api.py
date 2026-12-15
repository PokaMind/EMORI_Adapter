"""Server-side speech for the kiosk: Piper TTS out, Vosk STT in.

Both run on the hostapp (CM4 or dev box) so the **identical code path** serves the
simulator and the deployed robot — the kiosk pages just play/post audio through
Chromium. Both engines are optional: when missing, the endpoints return 503 and the
pages fall back to the browser's speechSynthesis / Web Speech automatically.

Models (ca = production, en = test build):
* Piper voices: ``PIPER_VOICE_{EN,CA}`` (.onnx) or ``./voices/{en,ca}.onnx``; any other
  language by ``PIPER_VOICE_<LANG>`` or ``./voices/<lang>.onnx``.
* Vosk models:  ``VOSK_MODEL_CA`` / ``VOSK_MODEL_EN`` (dirs) or ``./models/vosk-{ca,en}``.

``scripts/get_voice_models.ps1`` / ``.sh`` download both sets.
"""

# NOTE: no `from __future__ import annotations` — see server.py (FastAPI handler
# annotations must be evaluated at def time inside mount()'s closure scope).
import asyncio
import glob
import hashlib
import json
import logging
import os
import re
import threading
import time
from typing import Optional

log = logging.getLogger("emori.hostapp.speech")

TTS_CACHE_DIR = os.environ.get("EMORI_TTS_CACHE", "artifacts/tts_cache")
# Upper bound on ONE synthesis. Piper on the CM4 reads a long course title in well under
# two seconds; anything past this is a wedged engine, and a wedged engine must not hold the
# request open: a kiosk waiting on it stops advancing (no speech, no callback, no error).
_TTS_SYNTH_TIMEOUT_S = 15.0

# Upper bound on ONE recognition. The FIRST call also pays the lazy vosk.Model load
# (2.6 s measured on the CM4, more under load), so this is deliberately generous.
# Recognition stays off the event loop: on it every poller, watchdog and relay would
# stall, and a libvosk abort during a model load poisoned by a wedged audio teardown
# (std::system_error ESRCH) would take the whole hostapp down with no Python trace.  A timed-out worker leaks one thread, which is
# strictly better than a frozen kiosk.
_STT_TIMEOUT_S = 20.0

# ----- the /api/emori-debug journal projection -----
#
# That endpoint is unauthenticated, unbounded and reachable by anything on the
# local network, and every non-quiet event it receives is written to a journal that
# is world-readable to whoever holds the box and survives reboots.  The shipped
# kiosk sends only numeric/enum telemetry today -- but the in-iframe endpointer
# whose frames pages.py relays here lives in a SEPARATE codebase, so one
# added text field over there would start writing turn text into journald with
# no change on this side and nothing to notice it.
#
# So the projection is content-free BY CONSTRUCTION, not by convention:
#
# * numbers and booleans pass for ANY key -- an utterance cannot be one, and
#   this is what keeps future counters from that other codebase useful without a
#   round trip through here;
# * STRINGS are the only shape a transcript can take, so a string passes only
#   for a NAMED key and only if the value itself is SLUG-SHAPED;
# * keys must look like identifiers and are capped in number, which is also what
#   stops the endpoint being a log-injection and journal-flooding primitive.
#
# Nothing is lost for live debugging: the FULL body still goes into `_dbg_ring`,
# readable over GET /api/emori-debug, and it dies with the process.
#
# On the value rule, which is the part a length cap could not do.  A cap is not
# a content bound: 40 characters of Catalan is a whole sentence ("Sí, això és el
# que em van dir ahir a la tarda" is 42), so "short enough to be safe" and "long
# enough to be useful" have no overlap.  What the shipped producers actually
# send is a closed vocabulary of single TOKENS:
#
# * pages.py -- `type` ("emori_qr_badge"), `code` (a getUserMedia/DOMException
#   name or a reject slug), `constraint` (a constraint name), `cam` ("1280x720"
#   / "none"), `pass` (a ladder-pass label);
# * the Pokamind endpointer's stage reports -- `stage`
#   ("smartturn-spawn-failed", the longest at 22 characters), `lang` ("ca"),
#   `ctxState` ("running"), `reason` ("disposed-during-load"); everything else
#   it sends is already a number.
#
# Not one of them contains a space, and prose does.  So the rule is the regex
# below -- identifier characters only, no whitespace, no sentence punctuation,
# <= _DEBUG_SLUG_MAX -- and a producer that starts sending a transcript under a
# named key is dropped rather than truncated.  32 is the cap because the longest
# real value measured is 22 and the closed vocabularies grow by hyphenated
# words; it is a backstop on the regex, not the safety property.
#
# `raw` and `error` were in this list and are gone: NEITHER side sends them, so
# they were a standing invitation with no user.  `err` IS sent (four sites, all
# `String(e.message)`, i.e. genuinely free text) -- see _DEBUG_DIGEST_KEYS.
_DEBUG_SLUG_KEYS = frozenset({
    "type", "code", "constraint", "cam", "pass", "stage", "state", "phase",
    "mode", "event", "reason", "lang", "engine", "model", "ctxState",
    # yield_v1's reports say why the page resumed or skipped a pause in one word
    # ('hub', 'timeout', 'intro', 'ending', 'reprompt', 'idle', 'nocaps'); their other
    # fields (episode, gap, pos_ms, from_ms, rewind_ms, heard_chars, onset_chars,
    # preroll_ms, n) are numbers, which pass for any key.
    "why",
    # yield_v2's yield-committed / yield-seed-late say how the pre-roll seed went in one
    # word ('ok', 'no-ring', 'gate', 'no-from', 'dump-timeout', 'refused',
    # 'answer-timeout', 'error'); seed_wait_ms and guardMs are numbers.
    "seed_why",
})
# The relayed page stages each hub callback gets (mount's on_reprompt_stage and
# on_barge_stage). reprompt-end: the spoken re-prompt finished (the watchdog's minimum gap
# before the next one); reprompt-spoken is the same moment from a page that predates it;
# yield-*: hostapp/barge_in.py's yield style (yield_v1).
_REPROMPT_STAGES = ("reprompt-start", "reprompt-skipped", "reprompt-failed", "reprompt-end",
                    "reprompt-spoken")
_BARGE_STAGES = ("caps", "barge-cut", "barge-skipped",
                 "yield-paused", "yield-resumed", "yield-committed", "yield-skipped")
# GET /api/barge/events waits at most this long for an event (the shell asks again at once).
_BARGE_EVENTS_MAX_WAIT_S = 10.0
# The free-text exception, handled by not writing the text down. `err` carries a
# JavaScript Error message from the endpointer's start/spawn/VAD failure paths,
# which is the one string here that is authored by an engine rather than chosen
# from a vocabulary -- so it cannot be slug-checked, and truncating it would put
# the projection back where it started. Instead the journal gets `err_id`, a
# short digest: an operator watching `stage=start-failed err_id=<same code>`
# repeat learns it is ONE fault and not forty, and the message itself is one
# `curl localhost:8080/api/emori-debug` away in the ring. Unsalted and truncated
# on purpose -- it groups identical strings, and it is not an identity.
_DEBUG_DIGEST_KEYS = frozenset({"err"})
_DEBUG_SLUG_MAX = 32
_DEBUG_MAX_KEYS = 32
_DEBUG_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{1,32}\Z")
# Deliberately excludes whitespace: that is the whole guarantee. Also excludes
# the quote/brace characters that would let a value forge a second field in a
# journal line.
_DEBUG_SLUG_RE = re.compile(r"[A-Za-z0-9_.:/+-]{1,%d}\Z" % _DEBUG_SLUG_MAX)


def journal_safe_debug(body: dict) -> dict:
    """The part of a debug POST that may be written down.  See above."""

    safe: dict = {}
    if not isinstance(body, dict):
        return safe
    for key, value in body.items():
        if len(safe) >= _DEBUG_MAX_KEYS:
            break
        if type(key) is not str or _DEBUG_KEY_RE.fullmatch(key) is None:
            continue
        if type(value) in (bool, int, float):
            safe[key] = value
        elif type(value) is not str:
            continue
        elif key in _DEBUG_SLUG_KEYS and _DEBUG_SLUG_RE.fullmatch(value) is not None:
            safe[key] = value
        elif key in _DEBUG_DIGEST_KEYS and value:
            safe[key + "_id"] = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    return safe


# A sentence ends at . ! ? or an ellipsis FOLLOWED BY WHITESPACE: "3.5", "e.g.x" and a
# decimal stay whole. Piper phonemizes sentence by sentence anyway, so a line joined from
# its sentences sounds like the line synthesized whole, with this short pause between.
_SENTENCE_BREAK = re.compile(r"(?<=[.!?\u2026])\s+")
_SENTENCE_GAP_S = 0.12


def sentences(text: str) -> list[str]:
    """``text`` cut into its sentences (one item when there is nothing to cut)."""

    return [part for part in (p.strip() for p in _SENTENCE_BREAK.split(text.strip())) if part]


def join_wavs(paths: list[str], out: str) -> bool:
    """Write the WAVs at ``paths`` one after another into ``out``. False if they differ.

    Written to a temporary file and moved into place, so a reader never sees half a file.
    """

    import wave

    frames: list[bytes] = []
    params = None
    try:
        for path in paths:
            with wave.open(path, "rb") as wav:
                shape = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
                if params is None:
                    params = shape
                elif shape != params:
                    return False
                frames.append(wav.readframes(wav.getnframes()))
        if params is None:
            return False
        channels, width, rate = params
        gap = b"\x00" * (int(rate * _SENTENCE_GAP_S) * channels * width)
        tmp = f"{out}.{os.getpid()}.{threading.get_ident()}.tmp"
        with wave.open(tmp, "wb") as wav:
            wav.setnchannels(channels)
            wav.setsampwidth(width)
            wav.setframerate(rate)
            wav.writeframes(gap.join(frames))
        os.replace(tmp, out)
        return True
    except (OSError, EOFError, wave.Error):
        return False


class PiperEngine:
    """Synthesizes WAVs with Piper, cached by (lang, text) content hash."""

    available = True

    def __init__(self, voices: dict[str, str], cache_dir: str = TTS_CACHE_DIR) -> None:
        from emori_adapter.speech.tts import PiperTts

        os.makedirs(cache_dir, exist_ok=True)
        self.cache_dir = cache_dir
        self._tts = PiperTts(voices, out_dir=cache_dir)

    def warm(self, lang: str) -> bool:
        """Load and run ``lang``'s voice once (see :func:`warm`); False without one."""

        return self._tts.warm(lang)

    def prerender(self, text: str, lang: str, *, session_active=None) -> int:
        """Put ``text``'s sentences in the cache now; returns how many were new.

        One sentence at a time, checking ``session_active`` before each: Piper must
        never run during a roleplay. Synthesizes nothing that is already cached.
        """

        made = 0
        for part in sentences(text):
            if os.path.exists(self._cached(part, lang)):
                continue
            if callable(session_active) and session_active():
                break
            if self.synth_path(part, lang):
                made += 1
        return made

    def _cached(self, text: str, lang: str) -> str:
        key = hashlib.sha1(f"{lang}|{text}".encode("utf-8")).hexdigest()[:24]
        return os.path.join(self.cache_dir, f"{key}.wav")

    def has_cached(self, text: str, lang: str = "en") -> bool:
        """Can ``text`` be answered from the cache alone (whole, or every sentence)?"""

        if os.path.exists(self._cached(text, lang)):
            return True
        parts = sentences(text)
        return bool(parts) and all(os.path.exists(self._cached(p, lang)) for p in parts)

    def cached_path(self, text: str, lang: str = "en") -> Optional[str]:
        """``text`` from the cache, joining its cached sentences; None rather than synthesize.

        The ``cache_only`` answer: at the end of a session a fresh synthesis is what made
        the summary silent (8-15 s of Piper on a loaded CM4 against the page's 8 s wait).
        """

        cached = self._cached(text, lang)
        if os.path.exists(cached):
            return cached
        parts = sentences(text)
        pieces = [self._cached(p, lang) for p in parts]
        if not pieces or not all(os.path.exists(p) for p in pieces):
            return None
        if len(pieces) == 1:
            return pieces[0]
        return cached if join_wavs(pieces, cached) else None

    def synth_path(self, text: str, lang: str = "en") -> Optional[str]:
        cached = self._cached(text, lang)
        if os.path.exists(cached):
            return cached
        # Sentence by sentence, each one cached on its own. The kiosk speaks a line made
        # of a short new sentence and a long known one ("Hello Sara." + the whole topic
        # menu, "Sorry, I didn't catch that." + the menu): as one text it was a new
        # 12-40 s synthesis on a CM4, past the page's 8 s wait, so the robot said nothing.
        # Now only the new sentence is synthesized and the rest is read from the cache.
        parts = sentences(text)
        if len(parts) > 1:
            pieces = [self.synth_path(part, lang) for part in parts]
            if all(pieces) and join_wavs(pieces, cached):
                return cached
        path = self._tts.synthesize(text, lang)
        if path is None:
            return None
        try:
            os.replace(path, cached)
            return cached
        except OSError:
            return path


class VoskEngine:
    """Transcribes 16 kHz mono s16le PCM with Vosk (offline, en/es)."""

    available = True
    # Recognition runs on worker threads (/api/stt to_thread); two concurrent
    # first calls must not race the multi-second lazy model load into loading
    # it twice.  Class-level so engines built without __init__ (test doubles)
    # still lock.
    _load_lock = threading.Lock()

    def __init__(self, models: dict[str, str]) -> None:
        import vosk

        vosk.SetLogLevel(-1)
        self._vosk = vosk
        self._paths = models
        self._loaded: dict[str, object] = {}

    def _model(self, lang: str):
        key = lang.split("-")[0].split("_")[0].lower()
        path = self._paths.get(key) or next(iter(self._paths.values()))
        with self._load_lock:
            if path not in self._loaded:
                self._loaded[path] = self._vosk.Model(path)
            return self._loaded[path]

    def warm(self, lang: str) -> bool:
        """Load ``lang``'s own model now (see :func:`warm`); False without one."""

        key = lang.split("-")[0].split("_")[0].lower()
        if key not in self._paths:
            return False
        self._model(key)
        return True

    def transcribe(self, pcm: bytes, lang: str = "en", sample_rate: int = 16000) -> str:
        rec = self._vosk.KaldiRecognizer(self._model(lang), sample_rate)
        rec.AcceptWaveform(pcm)
        try:
            return str(json.loads(rec.FinalResult()).get("text", "")).strip()
        except (TypeError, ValueError):
            return ""

    # Vosk's garbage token. It is appended to every grammar and, on the way back, it
    # arrives INSIDE ``text`` and always scores conf 1.000 - see transcribe_grammar_conf.
    _UNK = "[unk]"

    def transcribe_grammar(self, pcm: bytes, phrases: list[str], lang: str = "en",
                           sample_rate: int = 16000) -> str:
        """Transcribe constrained to a small phrase grammar (+ '[unk]' garbage).

        Used for wake/keyword spotting: Vosk only emits one of ``phrases`` (or the
        unknown token), which sharply reduces false accepts versus open recognition.

        UNSCORED, and therefore no longer what ``/api/stt?grammar=`` reaches for: that
        endpoint prefers ``transcribe_grammar_conf`` whenever the engine exposes it (this
        one does), and only engines without a scorer fall back here. Kept as the stable
        minimal interface those engines implement.
        """
        grammar = json.dumps(list(phrases) + [self._UNK])
        rec = self._vosk.KaldiRecognizer(self._model(lang), sample_rate, grammar)
        rec.AcceptWaveform(pcm)
        try:
            return str(json.loads(rec.FinalResult()).get("text", "")).strip()
        except (TypeError, ValueError):
            return ""

    def transcribe_grammar_conf(self, pcm: bytes, phrases: list[str], lang: str = "en",
                                sample_rate: int = 16000) -> tuple[str, float]:
        """Constrained transcribe that also reports how much to TRUST the result.

        Returns ``(text, conf)``:

        * ``text`` - the recognised words with Vosk's ``[unk]`` garbage tokens removed
          (Vosk puts ``[unk]`` *inside* ``text``, e.g. ``"[unk] two"``).
        * ``conf`` - the MINIMUM per-word confidence over the non-``[unk]`` words
          (``SetWords(True)``). ``[unk]`` is excluded because Vosk always scores it 1.000,
          which would mask a weak real word.

        Measured on this tree (vosk 0.3.45, models/vosk-en, Piper voices/en.onnx, 16 kHz):
        "Say two." -> ``"[unk] two"`` conf 0.832; "Number three, please." ->
        ``"[unk] three [unk]"`` conf 1.000; two unrelated sentences -> ``"[unk]"`` with no
        scored word at all. A phrase grammar FORCES every segment onto a menu word or
        ``[unk]``, so it makes false accepts MORE likely on its own - this score is what
        makes it safe. Callers must gate on it.
        """
        grammar = json.dumps(list(phrases) + [self._UNK])
        rec = self._vosk.KaldiRecognizer(self._model(lang), sample_rate, grammar)
        rec.SetWords(True)
        rec.AcceptWaveform(pcm)
        try:
            payload = json.loads(rec.FinalResult())
        except (TypeError, ValueError):
            return "", 0.0
        text = " ".join(w for w in str(payload.get("text", "")).split()
                        if w != self._UNK).strip()
        words = payload.get("result")
        if not isinstance(words, list) or not words:
            # No per-word detail (a build that ignores SetWords): the grammar is then the
            # only constraint, so report a neutral 1.0 rather than bricking selection.
            return text, (1.0 if text else 0.0)
        confs = [float(w.get("conf", 0.0)) for w in words
                 if isinstance(w, dict) and str(w.get("word", "")) != self._UNK]
        if not confs:
            return "", 0.0
        return text, min(confs)


def _find(env_map: dict[str, str], fallback_pattern: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for lang, env in env_map.items():
        path = os.environ.get(env, "") or fallback_pattern.format(lang=lang)
        if path and os.path.exists(path):
            found[lang] = path
    return found


# A bare language tag: what may name a voice file or a PIPER_VOICE_<LANG> variable.
_LANG_TAG = re.compile(r"[a-z]{2,3}\Z")
# The Piper voice of each kiosk language: an env override, else voices/<lang>.onnx
# (scripts/get_voice_models.sh installs them). A voice of any other language is found the
# same way, so an add-on's install hook only has to put it on disk.
PIPER_VOICE_ENV = {
    "en": "PIPER_VOICE_EN",
    "ca": "PIPER_VOICE_CA",
}
PIPER_VOICE_DEFAULT = "voices/{lang}.onnx"


def piper_voice_env(lang: str) -> Optional[str]:
    """``PIPER_VOICE_<LANG>`` for a bare language tag, None for anything else."""

    return f"PIPER_VOICE_{lang.upper()}" if _LANG_TAG.match(lang) else None


def _with_installed(core: dict[str, str], prefix: str, pattern: str) -> dict[str, str]:
    """``core``, then every other language a ``<prefix><LANG>`` variable or a file names.

    ``core`` stays in front: PiperTts falls back to the FIRST voice for an unknown tag.
    """

    found = {name[len(prefix):].lower() for name, value in os.environ.items()
             if name.startswith(prefix) and value}
    head, tail = pattern.split("{lang}")
    for path in glob.glob(f"{head}*{tail}"):
        name = path.replace(os.sep, "/")
        found.add(name[len(head):len(name) - len(tail)])
    others = sorted(lang for lang in found if _LANG_TAG.match(lang) and lang not in core)
    return {**core, **{lang: f"{prefix}{lang.upper()}" for lang in others}}


def build_tts() -> Optional[PiperEngine]:
    # Every language with an installed voice must be in this map: a language
    # missing here synthesizes through PiperTts' first-voice fallback -- an
    # English voice reading the text -- which a listener hears as "the robot's
    # pronunciation is broken in <language>".
    voices = _find(_with_installed(PIPER_VOICE_ENV, "PIPER_VOICE_", PIPER_VOICE_DEFAULT),
                   PIPER_VOICE_DEFAULT)
    if not voices:
        log.info("no Piper voices found; /api/tts will 503 (pages fall back to speechSynthesis)")
        return None
    try:
        return PiperEngine(voices)
    except Exception as e:  # noqa: BLE001 - piper not installed / model unloadable
        log.warning("Piper unavailable (%s); /api/tts will 503", e)
        return None


def build_stt() -> Optional[VoskEngine]:
    pattern = "models/vosk-{lang}"
    models = _find(
        _with_installed({"en": "VOSK_MODEL_EN", "ca": "VOSK_MODEL_CA"}, "VOSK_MODEL_", pattern),
        pattern,
    )
    if not models:
        log.info("no Vosk models found; /api/stt will 503 (pages fall back to Web Speech)")
        return None
    try:
        return VoskEngine(models)
    except Exception as e:  # noqa: BLE001 - vosk not installed / model unloadable
        log.warning("Vosk unavailable (%s); /api/stt will 503", e)
        return None


#: At most this many kiosk languages are warmed: each one keeps a Piper voice (~120 MB
#: resident) and a Vosk model (70-90 MB) loaded, exactly as its first use would.
WARM_MAX_LANGS = 3


def warm(tts, stt, langs, *, session_active=None) -> list[str]:
    """Load the robot's voice and menu ears for ``langs`` before anybody needs them.

    Both engines load each language lazily, on first use, and stay loaded. Measured on
    a CM4: a cold English voice took 14.5 s for one sentence and a cold Catalan one
    3 s, against 0.05-5 s warm, and ``/api/tts`` gives up at 15 s. Without this the
    first visitor after every boot or deploy paid that load -- the kiosk's first
    line fell back to the browser voice and the session started visibly later.

    Runs on a worker thread at startup and speaks nothing: the warm-up sentence goes
    to memory and is dropped. It stops before the next language once a live session
    owns the speaker (the Piper-never-during-a-roleplay rule), and an engine failure
    only costs the speed-up, never the boot. Returns what was warmed (``tts:ca``...).
    """

    seen: list[str] = []
    for lang in langs:
        key = str(lang or "").split("-")[0].split("_")[0].lower()
        if key and key not in seen:
            seen.append(key)
    warmed: list[str] = []
    started = time.monotonic()
    for key in seen[:WARM_MAX_LANGS]:
        for name, engine in (("tts", tts), ("stt", stt)):
            if callable(session_active) and session_active():
                log.info("speech warm-up stopped: a session started")
                return warmed
            fn = getattr(engine, "warm", None)
            if not callable(fn):
                continue
            try:
                if fn(key):
                    warmed.append(f"{name}:{key}")
            except Exception as e:  # noqa: BLE001 - a cold engine still works later
                log.warning("speech warm-up: %s %s failed (%s)", name, key, type(e).__name__)
    # Then the lines the kiosk speaks most, sentence by sentence: the topic menu took
    # 13-40 s to synthesize on a CM4 the first time, and the page waits 8 s.
    render = getattr(tts, "prerender", None)
    if callable(render):
        made = 0
        for key in seen[:WARM_MAX_LANGS]:
            for line in menu_lines(key):
                if callable(session_active) and session_active():
                    log.info("speech warm-up stopped: a session started")
                    return warmed
                try:
                    made += render(line, key, session_active=session_active)
                except Exception as e:  # noqa: BLE001 - the line is synthesized on use
                    log.warning("speech warm-up: menu line %s failed (%s)", key,
                                type(e).__name__)
        if made:
            warmed.append(f"menu sentences:{made}")
    if warmed:
        log.info("speech warmed in %.1fs: %s", time.monotonic() - started, ", ".join(warmed))
    return warmed


def menu_lines(lang: str) -> list[str]:
    """What the kiosk says in ``lang`` before a session: its topic menu, its fixed lines,
    and the line that covers each topic's session while it loads.

    The menu the server serves (server._load_menu, read when it is needed, so a test that
    never warms a real engine never imports the server). Empty when it cannot be read.
    The covering line ("Starting <topic>. Give me a moment ...") is spoken while the
    robot is busiest -- the session page and its speech models are loading -- and a
    fresh synthesis there was measured at over 15 s on the robot (2026-12-10: the line
    timed out and the visitor heard nothing). Rendered here, it answers from the cache.
    """

    try:
        from emori_adapter.hostapp import pages, server  # noqa: PLC0415

        strings = pages.UI_STRINGS.get(lang) or {}
        menu = server._load_menu(lang)
        lines = [menu.prompt]
        lines += [strings.get(k) for k in ("welcome", "didnt_catch", "menu_giving_up",
                                           "session_over")]
        lines += [pages.start_cover_line(lang, opt.name) for opt in menu.options.values()]
        lines += _ending_lines(lang, strings)
    except Exception:  # noqa: BLE001 - a warm-up must never cost the boot
        return []
    return [line for line in lines if isinstance(line, str) and line.strip()]


def _ending_lines(lang: str, strings: dict) -> list[str]:
    """EMORI_EARLY_SUMMARY's share of the warm-up: everything a session's ending can say.

    The failed-start apology, the acks, the cancel line and every summary sentence, so
    the page's ``cache_only`` request at the end of a session is a join of cached WAVs.
    Rendered here, at boot, and never between sessions. Nothing with the flag off.
    """

    from emori_adapter.hostapp import driver  # noqa: PLC0415

    if not driver.early_summary_enabled():
        return []
    return [strings.get("session_start_failed"), *driver.ending_lines(lang)]


def kiosk_languages() -> list[str]:
    """The languages to warm: the kiosk's live one first, then its Pokamind scope's.

    The same sources the server's LangState reads (the saved toggle, else EMORI_LANG;
    this robot's verified scope snapshot). Never raises: unknown means English.
    """

    try:
        from emori_adapter.hostapp import lang_state  # noqa: PLC0415

        allowed = lang_state.allowed_languages()
        return [lang_state.LangState(allowed=allowed).current(), *allowed]
    except Exception:  # noqa: BLE001 - a warm-up must never cost the boot
        return ["en"]


def start_warmup(tts, stt, *, session_active=None) -> Optional[threading.Thread]:
    """Run :func:`warm` for :func:`kiosk_languages` on a daemon thread.

    A daemon thread: it is CPU work, it must not hold up the boot, and a shutdown
    mid-load loses nothing. None when neither engine can warm (test doubles, a robot
    with no voices).
    """

    if not callable(getattr(tts, "warm", None)) and not callable(getattr(stt, "warm", None)):
        return None
    thread = threading.Thread(
        target=lambda: warm(tts, stt, kiosk_languages(), session_active=session_active),
        name="speech-warmup", daemon=True)
    thread.start()
    return thread


def _barge_events(on_barge_stage):
    """The event ring of the barge watcher behind ``on_barge_stage`` (its bound
    on_page_stage), or an empty one of our own: with barge-in off there is never an event,
    and GET /api/barge/events still answers (after its wait) rather than 404."""

    from emori_adapter.hostapp.barge_in import BargeEvents  # noqa: PLC0415

    ring = getattr(getattr(on_barge_stage, "__self__", None), "events", None)
    return ring if isinstance(ring, BargeEvents) else BargeEvents()


def _wire_barge_body(on_barge_stage, on_reprompt_stage) -> None:
    """yield_v1: while the page holds a paused reply, the barge watcher freezes the reply's
    moves through the driver (LiveDriver.on_barge_yield). Both objects stand behind the two
    callbacks server.py already passes here -- the watcher's on_page_stage and the watchdog
    ticker's on_reprompt_stage, whose ticker holds the driver -- so no core file changes.
    Either one missing (barge-in off, no watchdog): no hook, nothing frozen."""

    watcher = getattr(on_barge_stage, "__self__", None)
    driver = getattr(getattr(on_reprompt_stage, "__self__", None), "driver", None)
    set_body = getattr(watcher, "set_body", None)
    hook = getattr(driver, "on_barge_yield", None)
    if callable(set_body) and callable(hook):
        set_body(hook)


def _query_number(raw, default, kind):
    """A query parameter as ``kind`` (int or float), finite, else ``default``."""

    try:
        value = kind(float(raw)) if kind is int else float(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    if isinstance(value, float) and value != value:     # NaN
        return default
    if value in (float("inf"), float("-inf")):
        return default
    return value


def _settle(future) -> None:
    if not future.done():
        future.set_result(None)


def mount(app, *, tts, stt, session_active=None, on_boot_progress=None,
          on_reprompt_stage=None, warm_busy=None, cache_only_reads=False,
          on_barge_stage=None) -> None:
    """Attach /api/tts, /api/stt, /api/stt/health to the app.

    ``on_barge_stage``: optional ``(stage, body)`` callable for the session page's
    barge-in reports (``caps``, ``barge-cut``, ``barge-skipped`` and yield_v1's
    ``yield-paused``, ``yield-resumed``, ``yield-committed``, ``yield-skipped``;
    hostapp/barge_in.py): what the page says it can do, and what it did with a ``barge``
    or a pause. Its watcher's events are served to the kiosk at GET /api/barge/events
    (loopback only; long-poll ``?after=<seq>&wait=<s>``, at most 10 s).

    ``on_reprompt_stage``: optional ``(stage)`` callable for the spoken re-prompt's
    lifecycle (``reprompt-start``, ``reprompt-end``, ``reprompt-skipped``,
    ``reprompt-failed``).

    ``session_active``: optional zero-arg callable; while it returns True, /api/tts
    answers 409 (the roleplay session owns the speaker - see the interlock below).

    ``warm_busy``: optional zero-arg callable that stops the boot warm-up in place of
    ``session_active`` (EMORI_EARLY_SUMMARY: stop as soon as a session is minted).

    ``cache_only_reads``: honour ``/api/tts?cache_only=1`` (EMORI_EARLY_SUMMARY). Off, the
    parameter is ignored and the route is the one it has always been.

    ``on_boot_progress``: optional zero-arg callable, invoked when the kiosk
    relays a ONE-SHOT ``pokamind_emori_dbg`` opening/warmup lifecycle stage.
    The server wires it to the driver's activity clock: a slow Pokamind boot
    (warmup can take 30 s or more) emits these stages while nothing has
    spoken yet, and without them the blind walk-away timer reads a visibly
    progressing boot as an absent learner. Per-frame types (VAD, QR ticks)
    never reach this callback, so a live conversation's walk-away detection
    is untouched.

    Mounting also starts the engines' warm-up (:func:`start_warmup`): the robot's
    voices and menu ears for its kiosk languages load now, not on the first visitor.
    """
    from fastapi import Request
    from fastapi.responses import FileResponse, JSONResponse

    start_warmup(tts, stt, session_active=warm_busy if warm_busy is not None else session_active)

    @app.get("/api/tts")
    async def api_tts(request: Request, text: str = "", lang: str = "en"):
        # HARD interlock, not a convention: during a live roleplay session the only voice
        # allowed out of the robot is the session's own TTS. Every on-robot line
        # (menus, greetings, completion feedback) happens strictly BEFORE session start or
        # AFTER finalize, so a synth request mid-session is by definition a bug - refuse
        # it here rather than trust every current and future caller (requirement:
        # Piper must never operate during the roleplay).
        if callable(session_active) and session_active():
            return JSONResponse({"error": "tts blocked during live session"},
                                status_code=409)
        if tts is None or not text.strip():
            return JSONResponse({"error": "tts unavailable"}, status_code=503)
        # Read from the query string, not declared as a parameter: with EMORI_EARLY_SUMMARY
        # off the route, its OpenAPI schema included, is exactly what it was.
        if cache_only_reads and request.query_params.get("cache_only", "") == "1":
            # Pre-rendered or nothing, and say so at once: the page then speaks a line it
            # knows is cached instead of waiting out a synthesis that cannot finish in
            # time (EMORI_EARLY_SUMMARY's ending). An engine that cannot tell is a miss.
            has = getattr(tts, "has_cached", None)
            if not callable(has) or not has(text, lang):
                return JSONResponse({"error": "not cached"}, status_code=404)
            read = getattr(tts, "cached_path", None) or tts.synth_path
            try:
                path = await asyncio.wait_for(
                    asyncio.to_thread(read, text, lang), _TTS_SYNTH_TIMEOUT_S)
            except Exception as e:  # noqa: BLE001 - a miss, never a 500
                log.warning("TTS cache read failed (%s)", type(e).__name__)
                path = None
            if not path:
                return JSONResponse({"error": "not cached"}, status_code=404)
            return FileResponse(path, media_type="audio/wav")
        try:
            # to_thread: synthesis is blocking CPU/disk work and this is the event
            # loop. wait_for bounds it -- the worker itself cannot be cancelled, so a
            # genuinely wedged engine leaks one thread, which is strictly better than
            # a kiosk that never gets an answer.
            path = await asyncio.wait_for(
                asyncio.to_thread(tts.synth_path, text, lang), _TTS_SYNTH_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.warning("TTS timed out after %.0fs; answering 503 so the page falls back",
                        _TTS_SYNTH_TIMEOUT_S)
            path = None
        except Exception as e:  # noqa: BLE001 - engine failure must not 500 the kiosk
            log.warning("TTS failed: %s", e)
            path = None
        if not path:
            return JSONResponse({"error": "tts failed"}, status_code=503)
        return FileResponse(path, media_type="audio/wav")

    @app.get("/api/stt/health")
    def api_stt_health():
        return {"available": stt is not None}

    # In-memory ring buffer of recent endpointer telemetry so it can be READ back over HTTP
    # (GET) for live debugging, not just logged. Bounded; thread-safe enough for diagnostics.
    import collections as _collections
    import time as _time
    _dbg_ring = _collections.deque(maxlen=2000)
    # Types that repeat forever at frame rate: ring only, never the journal.
    _QUIET_DEBUG_TYPES = {"pokamind_emori_vad", "emori_qr"}

    @app.post("/api/emori-debug")
    async def api_emori_debug(request: Request):
        # Diagnostic sink: the in-iframe endpointer POSTs its state (lifecycle + per-frame VAD)
        # here so it is visible in the hostapp log AND readable via GET for live debugging.
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {"type": "emori_debug_unparseable"}
        if isinstance(body, dict):
            body = dict(body)
        else:
            # A `type` so the journal still SAYS a malformed post arrived (`raw`
            # is ring-only -- journal_safe_debug does not render it, precisely
            # because an unknown sender chose its contents).
            body = {"type": "emori_debug_non_object", "raw": body}
        body["_t"] = round(_time.monotonic(), 3)
        _dbg_ring.append(body)
        # Per-frame VAD and per-tick QR stats are high-rate and never stop, so they stay in
        # the ring (readable on demand via GET) and out of the journal. Everything else --
        # lifecycle stages, an actual badge decode -- is an event worth a line.
        if body.get("type") not in _QUIET_DEBUG_TYPES:
            log.warning("[EMORI-DEBUG] %s", journal_safe_debug(body))
        # A one-shot opening/warmup stage is PROOF the session boot is progressing:
        # refresh the walk-away clock so a slow Pokamind boot is not misread as an
        # absent learner. Bounded by construction -- each stage fires once per boot,
        # so a genuinely wedged boot stops emitting them and the timer still ends it
        # 45s after the last stage. High-rate types were filtered out above.
        if (callable(on_boot_progress) and body.get("type") == "pokamind_emori_dbg"
                and str(body.get("stage", "")).startswith(("opening-", "warmup-"))):
            try:
                on_boot_progress()
            except Exception:  # noqa: BLE001 - telemetry must never 500 the kiosk
                pass
        # The iframe's spoken re-prompt lifecycle (emori_cmd:reprompt): 'reprompt-start'
        # means its mic is already hard-muted, so the robot may move without its servo
        # noise landing on an open microphone; skipped/failed means no voice is coming;
        # reprompt-end (reprompt-spoken on older pages) means the line has finished.
        stage = str(body.get("stage", ""))
        if (callable(on_reprompt_stage) and body.get("type") == "pokamind_emori_dbg"
                and stage in _REPROMPT_STAGES):
            try:
                on_reprompt_stage(stage)
            except Exception:  # noqa: BLE001 - telemetry must never 500 the kiosk
                pass
        if (callable(on_barge_stage) and body.get("type") == "pokamind_emori_dbg"
                and stage in _BARGE_STAGES):
            try:
                on_barge_stage(stage, body)
            except Exception:  # noqa: BLE001 - telemetry must never 500 the kiosk
                pass
        return {"ok": True}

    @app.get("/api/emori-debug")
    async def api_emori_debug_read(n: int = 80):
        # Read the last n telemetry events (newest last). For live endpointer diagnosis.
        items = list(_dbg_ring)
        return {"count": len(items), "events": items[-max(1, min(n, 2000)):]}

    # yield_v1 (hostapp/barge_in.py, EMORI_BARGE_STYLE=yield): the barge-in events for the
    # /session shell, which forwards each one into the Pokamind frame (pages.py). Mounted
    # here, beside the stages they answer, so no core file changes.
    barge_events = _barge_events(on_barge_stage)
    _wire_barge_body(on_barge_stage, on_reprompt_stage)

    @app.get("/api/barge/events")
    async def api_barge_events(request: Request):
        """``?after=<seq>&wait=<s>`` -> ``{"seq": latest, "events": [...]}`` (BargeEvents).

        Long-poll: at once when an event after ``after`` is kept, else when one is published,
        else after ``wait`` seconds (at most 10) with no events. Loopback only: the kiosk's
        own Chromium is the one reader, and the events say when the learner spoke. The wait
        never holds the event loop: the publishing thread wakes this request through
        call_soon_threadsafe, registered before the first look so nothing slips between.
        """

        from emori_adapter.hostapp.admin_api import _is_loopback  # noqa: PLC0415

        if not _is_loopback(getattr(request.client, "host", None)):
            return JSONResponse({"error": "local_only"}, status_code=403)
        after = _query_number(request.query_params.get("after"), 0, int)
        wait = min(max(_query_number(request.query_params.get("wait"), 0.0, float), 0.0),
                   _BARGE_EVENTS_MAX_WAIT_S)
        loop = asyncio.get_running_loop()
        woke = loop.create_future()

        def wake() -> None:
            loop.call_soon_threadsafe(_settle, woke)

        barge_events.add_waiter(wake)
        try:
            seq, events = barge_events.since(after)
            if not events and wait > 0:
                try:
                    await asyncio.wait_for(woke, timeout=wait)
                except asyncio.TimeoutError:
                    pass
                seq, events = barge_events.since(after)
            return {"seq": seq, "events": events}
        finally:
            barge_events.remove_waiter(wake)

    @app.post("/api/stt")
    async def api_stt(request: Request, lang: str = "en", grammar: str = ""):
        if stt is None:
            return JSONResponse({"error": "stt unavailable"}, status_code=503)
        pcm = await request.body()
        if len(pcm) < 3200:  # <0.1 s of 16 kHz s16le: ignore
            return {"text": ""}
        dur_ms = len(pcm) // (16000 * 2 // 1000)
        try:
            if grammar.strip():
                phrases = [p.strip() for p in grammar.split(",") if p.strip()]
                scorer = getattr(stt, "transcribe_grammar_conf", None)
                if scorer is None:
                    # Engines without scoring (the wake/keyword path) keep the old shape.
                    text = await asyncio.wait_for(
                        asyncio.to_thread(stt.transcribe_grammar, pcm, phrases, lang),
                        _STT_TIMEOUT_S)
                    return {"text": text}
                text, conf = await asyncio.wait_for(
                    asyncio.to_thread(scorer, pcm, phrases, lang), _STT_TIMEOUT_S)
                conf = round(float(conf), 3)
                # The whole menu interaction in one line. A miss is otherwise invisible:
                # the caller gates on conf page-side, so the journal showed only "200 OK"
                # followed by the robot saying it did not catch that -- with no way to
                # tell silence from a word scored below the gate.
                #
                # The SLOT and not the string. The grammar is a closed menu set, so free
                # speech cannot appear -- but a matched word is still something a named
                # staff member said out loud in front of the robot, and this journal is
                # world-readable and outlives the session. An index separates exactly the
                # three cases this line exists for (no match / which option / how well it
                # scored) and writes down nothing anybody uttered.
                slot = phrases.index(text) if text in phrases else -1
                log.warning("menu stt: lang=%s dur_ms=%d slot=%d/%d conf=%.3f", lang,
                            dur_ms, slot, len(phrases), conf)
                return {"text": text, "conf": conf}
            # Open recognition is unconstrained: shape only, never what was said.
            text = await asyncio.wait_for(
                asyncio.to_thread(stt.transcribe, pcm, lang), _STT_TIMEOUT_S)
            log.info("open stt: lang=%s dur_ms=%d chars=%d", lang, dur_ms, len(text))
            return {"text": text}
        except asyncio.TimeoutError:
            log.warning("STT timed out after %.0fs; answering 503 so the page falls back",
                        _STT_TIMEOUT_S)
            return JSONResponse({"error": "stt timeout"}, status_code=503)
        except Exception as e:  # noqa: BLE001
            log.warning("STT failed: %s", e)
            return JSONResponse({"error": "stt failed"}, status_code=503)
