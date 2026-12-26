import os
import tempfile
from typing import Optional
from fastapi import APIRouter, UploadFile, File, Depends, HTTPException
from pydantic import BaseModel
from ..api import deps
from ..models.user import User
from ..core.config import settings
from ..core.utils import read_upload_limited
import librosa
import torch

class VoiceService:
    def transcribe(self, audio_path: str) -> str:
        from .model_manager import speech_model_manager
        import traceback
        import subprocess
        import os

        try:
            # Get bundled ffmpeg executable path
            import imageio_ffmpeg
            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

            # Explicitly convert webm to wav using ffmpeg since librosa sometimes fails on webm
            wav_path = audio_path + ".wav"
            try:
                subprocess.run(
                    [ffmpeg_exe, "-y", "-i", audio_path, "-ar", "16000", "-ac", "1", wav_path],
                    check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
                )
            except subprocess.CalledProcessError as e:
                print(f"FFmpeg failed: {e.stderr.decode()}")
                return ""

            # Load audio using librosa at 16000 Hz from the guaranteed WAV file
            audio, sr = librosa.load(wav_path, sr=16000)

            # Cleanup wav
            if os.path.exists(wav_path):
                os.remove(wav_path)

            processor = speech_model_manager.get_stt_processor()
            model = speech_model_manager.get_stt_model()
            
            device = "cuda" if torch.cuda.is_available() else "cpu"
            dtype = torch.float16 if torch.cuda.is_available() else torch.float32

            inputs = processor(audio, sampling_rate=16000, return_tensors="pt")
            input_features = inputs.input_features.to(device, dtype=dtype)
            
            with torch.no_grad():
                predicted_ids = model.generate(input_features, language="en", task="transcribe")

            transcription = processor.batch_decode(predicted_ids, skip_special_tokens=True)[0]
            return transcription.strip()
        except Exception as e:
            print(f"Transcription error: {e}")
            traceback.print_exc()
            return ""

    def create_voice_router(self):
        router = APIRouter(prefix="/voice", tags=["voice"])
        
        class TranscriptionResponse(BaseModel):
            query: str
            status: str

        @router.post("/transcribe", response_model=TranscriptionResponse)
        async def voice_transcribe(file: UploadFile = File(...), current_user: User = Depends(deps.get_current_active_user)):
            suffix = os.path.splitext(file.filename or "")[1].lower() or ".webm"
            if suffix not in {".webm", ".wav", ".mp3", ".m4a", ".ogg"}:
                raise HTTPException(status_code=415, detail="Unsupported audio format.")
            try:
                audio_bytes = await read_upload_limited(file, settings.MAX_VOICE_SIZE_MB * 1024 * 1024)
            except ValueError as exc:
                raise HTTPException(status_code=413, detail=str(exc))
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                tmp.write(audio_bytes)
                tmp_path = tmp.name
            try:
                text = self.transcribe(tmp_path)
                return TranscriptionResponse(query=text, status="ok" if text.strip() else "no_speech")
            finally:
                os.unlink(tmp_path)
        
        return router

voice_service = VoiceService()
