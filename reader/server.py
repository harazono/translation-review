"""Local read-aloud server for English text.

Serves index.html, the parsed text (text.txt, or sample.txt if there is
none) and synthesized audio
(macOS `say`, Kokoro on this computer, or the Gemini TTS API). Standard
library only, except that Kokoro needs requirements.txt and two model files.

Usage: python3 server.py [Google Docs URL]
With a URL, that document is read instead of text.txt, and the refresh
button fetches its latest version (see gdoc.py).

Gemini API key: environment variable GEMINI_API_KEY (or GOOGLE_API_KEY),
or the first line of gemini_api_key.txt next to this file.
"""

import argparse
import base64
import errno
import hashlib
import importlib.util
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import gdoc

HERE = os.path.dirname(os.path.abspath(__file__))
TEXT_PATH = os.path.join(HERE, "text.txt")
SAMPLE_PATH = os.path.join(HERE, "sample.txt")
# later files take priority; the .local one is private (ignored by git)
PRONUNCIATION_PATHS = [os.path.join(HERE, "pronunciations.txt"),
                       os.path.join(HERE, "pronunciations.local.txt")]
CACHE_DIR = os.path.join(HERE, "cache")
KOKORO_MODEL = os.path.join(HERE, "models", "kokoro-v1.0.onnx")
KOKORO_VOICES = os.path.join(HERE, "models", "voices-v1.0.bin")
PORT = int(os.environ.get("PORT", "8765"))
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_VOICES = ["Kore", "Puck", "Charon", "Aoede", "Fenrir", "Leda", "Orus", "Zephyr"]

os.makedirs(CACHE_DIR, exist_ok=True)


# ---------- text ----------

_doc = {"ref": None, "text": ""}  # the Google Doc given on the command line


def load_doc():
    """Fetch the latest version of the Google Doc, if one is in use."""
    if _doc["ref"]:
        name, _doc["text"] = gdoc.fetch(_doc["ref"])
        return name
    return None


def read_text():
    if _doc["ref"]:
        return _doc["text"]
    path = TEXT_PATH if os.path.exists(TEXT_PATH) else SAMPLE_PATH
    with open(path, encoding="utf-8") as f:
        return f.read()


def parse_text():
    """text.txt -> [{title, paragraphs: [[{id, text, speak}]]}].

    '# ' starts a chapter, blank lines separate paragraphs, one sentence
    per line, and 'display || spoken' overrides what is read aloud.
    """
    chapters, para = [], []

    def flush():
        if para and chapters:
            chapters[-1]["paragraphs"].append(list(para))
        para.clear()

    for raw in read_text().splitlines():
        line = raw.strip()
        if line.startswith("# "):
            flush()
            chapters.append({"title": line[2:].strip(), "paragraphs": []})
        elif not line:
            flush()
        else:
            if not chapters:
                chapters.append({"title": "", "paragraphs": []})
            display, _, spoken = line.partition("||")
            para.append({"text": display.strip(), "speak": spoken.strip() or None})
    flush()

    pronunciations = load_pronunciations()
    for ch in chapters:
        for sents in ch["paragraphs"]:
            for sent in sents:
                sent["speak"] = sent["speak"] or to_spoken(sent["text"], pronunciations)
                # from the content, so that a page showing an older version of
                # the text never plays a different sentence
                sent["id"] = hashlib.sha1(f"{sent['text']}|{sent['speak']}".encode()).hexdigest()[:16]
    return chapters


SUBS = [
    (r"\s*\[\d+(?:\s*[,–-]\s*\d+)*\]", ""),  # citation numbers
    (r"https?://\S+", "the linked page"),
    (r"^\(([A-Z0-9])\)\s*", r"\1: "),
    (r"[\[\]“”]", ""),
    (r"\b[A-Z]+(?:_[A-Z]+)+\b", lambda m: m[0].replace("_", " ").lower()),
    (r"_", " "),
    (r"\s*°C\b", " degrees Celsius"),
    (r"\bng/[μµ]L\b", "nanograms per microliter"),
    (r"[μµ]L\b", "microliters"),
    (r"[μµ]M\b", "micromolar"),
    (r"\bnM\b", "nanomolar"),
    (r"\bpg\b", "picograms"),
    (r"\bfg\b", "femtograms"),
    (r"\s*→\s*", " to "),
    (r"5′", "5 prime"),
    (r"(\d)([⁰¹²³⁴⁵⁶⁷⁸⁹]+)", lambda m: m[1] + " to the power of " + unicodedata.normalize("NFKC", m[2])),
    (r"\(Fig\. (\d+) \((\d+)\)\)", r", Figure \1, step \2,"),
    (r"\(Fig\. (\d+)\)", r", Figure \1,"),
    (r"\be\.g\.,", "for example,"),
    (r"\bi\.e\.,", "that is,"),
    (r"≤\s*", "at most "),
    (r"(\d)–(\d)", r"\1 to \2"),
    (r"(\d)×\s*", r"\1 times "),
    (r"(\d)%", r"\1 percent"),
    (r"3′", "3 prime"),
    (r"Cq′", "C q prime"),
    (r"M′", "M prime"),
    (r"\bkbp\b", "kilobase pairs"),
    (r"\bGbp\b", "gigabase pairs"),
    (r"\bbp\b", "base pairs"),
    (r"\bng\b", "nanograms"),
    (r"\bnt\b", "nucleotides"),
    (r"\bqPCR\b", "q PCR"),
    (r"\bCq\b", "C q"),
    (r"\bWGS\b", "W G S"),
    (r"\brDNA\b", "r DNA"),
    (r"\b(\d+)S\b", r"\1 S"),  # 18S, 5.8S: "eighteen S", not "eighteens"
    (r"\bk = (\d+)", r"k equals \1"),
    (r"(\w)/(\w)", r"\1 \2"),
]


def load_pronunciations():
    """[(pattern, replacement)] from the "word = spelling" lines, longest word first."""
    words = {}
    for path in PRONUNCIATION_PATHS:
        if os.path.exists(path):
            with open(path, encoding="utf-8-sig") as f:
                for line in f:
                    word, eq, spoken = line.partition("=")
                    if eq and word.strip() and spoken.strip() and not line.lstrip().startswith("#"):
                        words[word.strip()] = spoken.strip()
    rules = []
    for word in sorted(words, key=len, reverse=True):
        suffix = word.startswith("-")
        rules.append((re.compile(("(?<=[A-Za-z0-9])" if suffix else "(?<![A-Za-z0-9])")
                                 + re.escape(word) + "(s?)(?![A-Za-z0-9])"),
                      (" " if suffix else "") + words[word]))
    return rules


def to_spoken(text, pronunciations=()):
    s = text
    for pat, spoken in pronunciations:
        # add the plural s, unless the spelling already ends in one (GiBs)
        s = pat.sub(lambda m: spoken if spoken.endswith("s") else spoken + m[1], s)
    for pat, rep in SUBS:
        s = re.sub(pat, rep, s)
    # remaining parentheses become comma-delimited asides
    for _ in range(2):
        s = re.sub(r"\s*\(([^()]*)\)", r", \1,", s)
    s = re.sub(r",\s*([,.;:])", r"\1", s)
    s = re.sub(r"\s+([,.;:])", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def find_sentence(sid):
    for ch in parse_text():
        for sents in ch["paragraphs"]:
            for sent in sents:
                if sent["id"] == sid:
                    return sent
    return None


# ---------- macOS say ----------

def say_voices():
    try:
        out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    voices = []
    for line in out.splitlines():
        m = re.match(r"^(.+?)\s{2,}(en_[A-Z]{2})\s", line)
        if m:
            voices.append({"name": m.group(1).strip(), "lang": m.group(2)})
    return voices


def synth_say(text, voice, path):
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write(text)
        src = f.name
    try:
        subprocess.run(
            ["say", "-v", voice, "-o", path, "--data-format=LEI16@22050", "-f", src],
            check=True, capture_output=True, timeout=60,
        )
    finally:
        os.unlink(src)


# ---------- Kokoro ----------

_kokoro = None
_kokoro_lock = threading.Lock()  # espeak, used for the phonemes, is not thread-safe


def kokoro_voices():
    """English voices, or [] if the package or the model files are missing."""
    if not (importlib.util.find_spec("kokoro_onnx")
            and os.path.exists(KOKORO_MODEL) and os.path.exists(KOKORO_VOICES)):
        return []
    # the voices file is an .npz archive with one entry per voice; the first
    # letter is the language (a: American, b: British English)
    langs = {"a": "en_US", "b": "en_GB"}
    with zipfile.ZipFile(KOKORO_VOICES) as z:
        names = sorted(n[:-4] for n in z.namelist() if n.endswith(".npy"))
    return [{"name": n, "lang": langs[n[0]]} for n in names if n[0] in langs]


def synth_kokoro(text, voice, path):
    global _kokoro
    with _kokoro_lock:
        if _kokoro is None:
            from kokoro_onnx import Kokoro
            _kokoro = Kokoro(KOKORO_MODEL, KOKORO_VOICES)
        samples, rate = _kokoro.create(text, voice=voice, lang="en-gb" if voice[0] == "b" else "en-us")
    pcm = (samples.clip(-1, 1) * 32767).astype("<i2").tobytes()
    with open(path, "wb") as f:
        f.write(wav_header(len(pcm), rate) + pcm)


# ---------- Gemini ----------

def gemini_key():
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        if os.environ.get(var):
            return os.environ[var].strip()
    p = os.path.join(HERE, "gemini_api_key.txt")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return f.readline().strip() or None
    return None


_gemini_model = os.environ.get("GEMINI_TTS_MODEL")


def gemini_request(url, body=None):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"x-goog-api-key": gemini_key(), "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Gemini API {e.code}: {e.read().decode(errors='replace')[:500]}")


def gemini_model():
    """Pick a TTS-capable model from the API's model list (newest flash first)."""
    global _gemini_model
    if _gemini_model:
        return _gemini_model
    models, token = [], None
    while True:
        url = f"{GEMINI_BASE}/models?pageSize=1000" + (f"&pageToken={token}" if token else "")
        data = gemini_request(url)
        models += data.get("models", [])
        token = data.get("nextPageToken")
        if not token:
            break
    tts = [m["name"] for m in models
           if "tts" in m["name"] and "generateContent" in m.get("supportedGenerationMethods", [])]
    if not tts:
        raise RuntimeError("No TTS model found for this API key.")
    tts.sort(key=lambda n: ("flash" not in n, [-int(x) for x in re.findall(r"\d+", n)][:3]))
    _gemini_model = tts[0]
    print(f"Gemini TTS model: {_gemini_model}", file=sys.stderr)
    return _gemini_model


def synth_gemini(text, voice, path):
    model = gemini_model()
    body = {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
        },
    }
    data = gemini_request(f"{GEMINI_BASE}/{model}:generateContent", body)
    try:
        inline = data["candidates"][0]["content"]["parts"][0]["inlineData"]
    except (KeyError, IndexError):
        raise RuntimeError(f"Unexpected Gemini response: {json.dumps(data)[:500]}")
    audio = base64.b64decode(inline["data"])
    m = re.search(r"rate=(\d+)", inline.get("mimeType", ""))
    rate = int(m.group(1)) if m else 24000
    if audio[:4] == b"RIFF":
        # Gemini returns a complete WAV (fmt, data, then a C2PA provenance
        # chunk); keep only the samples so nothing else is played as audio
        rate, audio = wav_samples(audio)
    with open(path, "wb") as f:
        f.write(wav_header(len(audio), rate) + audio)


def wav_samples(wav):
    """Return (sample_rate, data chunk bytes) of a 16-bit mono WAV."""
    rate, i = 24000, 12
    while i + 8 <= len(wav):
        cid, size = wav[i:i + 4], struct.unpack("<I", wav[i + 4:i + 8])[0]
        if cid == b"fmt ":
            rate = struct.unpack("<I", wav[i + 12:i + 16])[0]
        elif cid == b"data":
            return rate, wav[i + 8:i + 8 + size]
        i += 8 + size + (size & 1)
    raise RuntimeError("No audio data in Gemini response")


def wav_header(n, rate, ch=1, bits=16):
    byte_rate = rate * ch * bits // 8
    return (b"RIFF" + struct.pack("<I", 36 + n) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, ch, rate, byte_rate, ch * bits // 8, bits)
            + b"data" + struct.pack("<I", n))


# ---------- HTTP ----------

# one lock per audio file, so that playback and prefetch never synthesize
# (or pay for) the same sentence twice
_audio_locks = defaultdict(threading.Lock)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("%s\n" % (fmt % args))

    def send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # Never let another page embed this one (clickjacking)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def is_allowed(self):
        """Reject DNS rebinding and calls from other origins.

        The text may be unpublished, and Gemini requests cost money. Pages on
        other localhost ports are "same-site", so only this exact origin may
        use the API. The page itself may be opened from a link.
        """
        port = self.server.server_port
        host = self.headers.get("Host", "")
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return False
        if self.headers.get("Origin", f"http://{host}") != f"http://{host}":
            return False
        # "none" is a URL typed by the user; the header is absent outside browsers
        return (not self.path.startswith("/api/")
                or self.headers.get("Sec-Fetch-Site", "none") in ("same-origin", "none"))

    def do_GET(self):
        if not self.is_allowed():
            return self.json({"error": "forbidden"}, 403)
        url = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(url.query))
        try:
            if url.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    self.send(200, f.read(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})
            elif url.path == "/api/doc":
                try:
                    load_doc()
                except gdoc.DocError as e:
                    return self.json({"error": str(e)}, 502)
                self.json(parse_text())
            elif url.path == "/api/voices":
                self.json({"say": say_voices(), "kokoro": kokoro_voices(),
                           "gemini": {"available": bool(gemini_key()), "voices": GEMINI_VOICES}})
            elif url.path == "/api/tts":
                self.tts(q)
            else:
                self.json({"error": "not found"}, 404)
        except Exception as e:
            self.json({"error": str(e)}, 500)

    def tts(self, q):
        engine, voice, sid = q.get("engine", "say"), q.get("voice", "Samantha"), q.get("id", "")
        sent = find_sentence(sid)
        if not sent:
            return self.json({"error": "この文は今の原稿にありません。「更新」を押してください"}, 404)
        text = sent["speak"]
        key = hashlib.sha1(f"{engine}|{voice}|{text}".encode()).hexdigest()
        path = os.path.join(CACHE_DIR, key + ".wav")
        with _audio_locks[key]:
            if not os.path.exists(path):
                tmp = path[:-4] + ".tmp.wav"  # say infers the format from the extension
                if engine == "gemini":
                    if not gemini_key():
                        return self.json({"error": "Gemini API key is not set"}, 400)
                    synth_gemini(text, voice, tmp)
                elif engine == "kokoro":
                    if voice not in [v["name"] for v in kokoro_voices()]:
                        return self.json({"error": "Kokoro is not installed or has no such voice"}, 400)
                    synth_kokoro(text, voice, tmp)
                else:
                    synth_say(text, voice, tmp)
                os.replace(tmp, path)
        with open(path, "rb") as f:
            self.send(200, f.read(), "audio/wav", {"Cache-Control": "no-store"})


if __name__ == "__main__":
    args = argparse.ArgumentParser(description="英文の読み上げサーバー")
    args.add_argument("doc", nargs="?", metavar="URL", help="読み上げる Google ドキュメントの URL または ID (省略時は text.txt)")
    _doc["ref"] = args.parse_args().doc
    try:
        name = load_doc()
    except gdoc.DocError as e:
        sys.exit(str(e))
    if name:
        print(f"Loaded: {name}", file=sys.stderr)
    for port in range(PORT, PORT + 20):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
            print(f"Port {port} is in use, trying the next one", file=sys.stderr)
    else:
        sys.exit("No free port found. Set PORT to another number.")
    print(f"Open http://127.0.0.1:{server.server_port} (Ctrl+C to stop)", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
