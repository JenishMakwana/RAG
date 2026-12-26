import warnings
import threading
import queue
import io
import numpy as np
import re
import datetime

warnings.filterwarnings("ignore")

SPEECH_SPEED = 1  # Slower than default 1.0

tts_generation_lock = threading.Lock()

def clean_text_for_speech(text: str) -> str:
    """Removes citations and other non-spoken markers from text, and formats dates."""
    if not text:
        return ""
    
    # 1. Format Dates (DD.MM.YYYY -> Month Day, Year)
    date_pattern = r'\b(\d{1,2})[./-](\d{1,2})[./-](\d{4})\b'
    
    def date_replacer(match):
        d_str, m_str, y_str = match.groups()
        try:
            d, m, y = int(d_str), int(m_str), int(y_str)
            dt = datetime.date(y, m, d)
            return dt.strftime("%B %d, %Y")
        except:
            return match.group(0)
    
    text = re.sub(date_pattern, date_replacer, text)

    # 2. Aggressive Source Removal
    source_patterns = [
        r'\[[^\]]*?(?:\.pdf|Pages?:|Source:)[^\]]*?\]',
        r'\([^)]*?(?:\.pdf|Pages?:|Source:)[^)]*?\)'
    ]
    for pattern in source_patterns:
        text = re.sub(pattern, '', text, flags=re.IGNORECASE | re.DOTALL)
    
    # 3. Fix All-Caps Pronunciation
    def to_title_case(match):
        word = match.group(0)
        if len(word) > 2:
            return word.capitalize()
        return word
    
    text = re.sub(r'\b[A-Z]{3,}\b', to_title_case, text)

    # 4. Remove standard citation markers
    text = re.sub(r'\[\d+\]', '', text)
    text = re.sub(r'\(\d+\)', '', text)
    
    # Cleanup extra whitespace
    text = re.sub(r'\s+', ' ', text).strip()
    return text

def get_kokoro_pipeline():
    from .model_manager import speech_model_manager
    return speech_model_manager.get_tts_pipeline()

def get_tts_wav(text):
    text = clean_text_for_speech(text)
    pipeline = get_kokoro_pipeline()
    voice = "af_sarah"   
    
    # Generate all chunks
    generator = pipeline(text, voice=voice, speed=SPEECH_SPEED)
    all_chunks = []
    for gs, ps, audio in generator:
        all_chunks.append(audio)
    
    if not all_chunks:
        return None
        
    # Concatenate all chunks
    full_audio = np.concatenate(all_chunks)
    
    # Write to BytesIO buffer as WAV
    buffer = io.BytesIO()
    import soundfile as sf
    sf.write(buffer, full_audio, 24000, format='WAV')
    buffer.seek(0)
    return buffer.read()

def _split_text_into_batches(text: str, max_chars: int = 260, min_chars: int = 110):
    """Create short speech batches so generation and playback can overlap.

    Prefer sentence boundaries, but split unusually long sentences on word
    boundaries. Keeping batches bounded is important on CPU-only deployments:
    the first batch can play while the next batch is synthesized.
    """
    protected_text = text
    abbreviations = [
        'No', 'v', 'vs', 'Art', 'Sec', 'para', 'exh', 'cl', 'st', 'adv',
        'cr', 'rev', 'app', 'spl', 'petn', 'writ', 'pil', 'scc', 'air',
        'scr', 'ilr', 'guj', 'bom', 'del', 'Mr', 'Mrs', 'Ms', 'Dr',
        'Justice', 'Hon', 'Honble', 'Honourable', 'Chief'
    ]
    for abbr in abbreviations:
        protected_text = re.sub(
            rf'\\b{abbr}\\.',
            f'{abbr}@@@',
            protected_text,
            flags=re.IGNORECASE,
        )
    protected_text = re.sub(r'\\b([A-Z])\\.', r'\\1@@@', protected_text)
    sentence_parts = [
        chunk.replace('@@@', '.').strip()
        for chunk in re.split(r'(?<=[.!?])\\s+', protected_text)
        if chunk.strip()
    ]

    batches = []
    current = ""

    def flush():
        nonlocal current
        if current.strip():
            batches.append(current.strip())
            current = ""

    for sentence in sentence_parts:
        # Split pathological single sentences without losing words.
        if len(sentence) > max_chars:
            words = sentence.split()
            for word in words:
                candidate = f"{current} {word}".strip()
                if len(candidate) > max_chars and current:
                    flush()
                current = f"{current} {word}".strip()
            if len(current) >= min_chars:
                flush()
            continue

        candidate = f"{current} {sentence}".strip()
        if current and len(candidate) > max_chars:
            flush()
        current = f"{current} {sentence}".strip()

        # Do not make the first batch unnecessarily large.
        if len(current) >= max_chars:
            flush()

    flush()
    return batches


def stream_tts_wav_chunks(text, cancel_event=None):
    """Stream bounded WAV batches while the next batch is generated.

    Only one Kokoro synthesis runs at a time on CPU, but generation of batch
    N+1 happens in the producer thread while the client plays batch N.
    """
    pipeline = get_kokoro_pipeline()
    voice = "af_sarah"
    raw_batches = _split_text_into_batches(text)

    if not raw_batches:
        return

    import soundfile as sf
    import base64
    import json

    q = queue.Queue(maxsize=3)
    local_stop_signal = threading.Event()

    def cancelled():
        return local_stop_signal.is_set() or (cancel_event and cancel_event.is_set())

    def put_with_cancel(item):
        while not cancelled():
            try:
                q.put(item, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def producer():
        try:
            for batch_raw in raw_batches:
                if cancelled():
                    break

                s_clean = clean_text_for_speech(batch_raw)
                if not s_clean:
                    continue

                audio_chunks = []
                with tts_generation_lock:
                    generator = pipeline(s_clean, voice=voice, speed=SPEECH_SPEED)
                    for _, _, audio in generator:
                        if cancelled():
                            break
                        audio_chunks.append(audio)

                if cancelled():
                    break

                if audio_chunks:
                    full_audio = np.concatenate(audio_chunks)
                    buffer = io.BytesIO()
                    sf.write(buffer, full_audio, 24000, format='WAV')
                    audio_bytes = buffer.getvalue()
                    if not put_with_cancel((batch_raw, audio_bytes)):
                        break
        except Exception as e:
            print(f"TTS Producer error: {e}")
        finally:
            put_with_cancel(None)

    worker = threading.Thread(target=producer, name="tts-producer", daemon=True)
    worker.start()

    try:
        while not cancelled():
            try:
                item = q.get(timeout=0.5)
            except queue.Empty:
                continue

            if item is None:
                break

            batch_text, audio_bytes = item
            audio_b64 = base64.b64encode(audio_bytes).decode("utf-8")
            yield json.dumps({
                "audio": audio_b64,
                "text": batch_text,
            }) + "\\n"
    finally:
        local_stop_signal.set()
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                break

def is_audio_playing():
    # Deprecated for server-side logic
    return False