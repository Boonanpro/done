"""Local Smart Turn v3.2 inference on at most eight seconds of mono 16 kHz PCM."""
from functools import lru_cache

SAMPLE_LIMIT = 8 * 16000


@lru_cache(maxsize=1)
def _model():
    import onnxruntime as ort
    from faster_whisper.feature_extractor import FeatureExtractor
    from huggingface_hub import hf_hub_download

    from huggingface_hub.errors import LocalEntryNotFoundError

    model = dict(repo_id="pipecat-ai/smart-turn-v3", filename="smart-turn-v3.2-cpu.onnx",
                 revision="f766f81d3cfdf7737ac64aad813d91bbfd56bf93")
    try:
        path = hf_hub_download(**model, local_files_only=True)
    except LocalEntryNotFoundError:
        path = hf_hub_download(**model)
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    return FeatureExtractor(chunk_length=8), ort.InferenceSession(
        path, options, providers=["CPUExecutionProvider"])


def finished_probability(pcm: bytes) -> float:
    import numpy as np

    features, session = _model()
    audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    audio = np.pad(audio, (SAMPLE_LIMIT - len(audio), 0))
    audio = (audio - audio.mean()) / np.sqrt(audio.var() + 1e-7)
    with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
        mel = features(audio, padding=0)
    return float(session.run(None, {"input_features": mel[None]})[0].item())
