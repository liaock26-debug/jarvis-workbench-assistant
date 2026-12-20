"""Small offline English keyword spotter for the name Jarvis."""
import os
import hashlib
from pathlib import Path

MODEL_NAME = "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
DEFAULT_THRESHOLD = 0.15  # was 0.25; see the 2026-12-19 overnight wake report
WAKE_VARIANTS = ["JARVES", "JAR VIS", "JAVIS", "JARVICE", "CHARVIS"]


class JarvisSpotter:
    def __init__(self):
        import sentencepiece as spm
        import sherpa_onnx
        root = Path(os.getenv("PROJECT_A_KWS_MODEL_DIR", str(Path.home()/".cache/project_a/kws"/MODEL_NAME)))
        if not (root/"bpe.model").is_file():
            raise RuntimeError("缺少 Jarvis 喚醒模型，請先執行 scripts/setup_jarvis_voice.py")
        tokenizer = spm.SentencePieceProcessor(model_file=str(root/"bpe.model"))
        self.keyword = os.getenv("PROJECT_A_WAKE_NAME", "Jarvis")
        phrases = [self.keyword.upper()]
        if not phrases[0].startswith("HEY "):
            phrases.append("HEY " + phrases[0])
        if phrases[0] == "JARVIS" and os.getenv("PROJECT_A_WAKE_VARIANTS", "1") != "0":
            # How Mandarin speakers often say it (2026-12-19 corpus: recall 175 -> 246 of 623 at 0.15,
            # still no false wake in 15 min of babble, Jarvis's own voice and the enrolment recordings).
            phrases += WAKE_VARIANTS
        keywords = root/("keywords_"+hashlib.sha256("|".join(phrases).encode()).hexdigest()[:12]+".txt")
        keywords.write_text("\n".join(" ".join(tokenizer.encode(word, out_type=str))+" @Jarvis"
                                      for word in phrases)+"\n", encoding="utf-8")
        suffix = "epoch-12-avg-2-chunk-16-left-64"
        self.threshold = float(os.getenv("PROJECT_A_WAKE_THRESHOLD", str(DEFAULT_THRESHOLD)))
        self.decode_steps = 0
        self.last_tokens = []
        self._build = lambda threshold: sherpa_onnx.KeywordSpotter(
            tokens=str(root/"tokens.txt"), encoder=str(root/f"encoder-{suffix}.int8.onnx"),
            decoder=str(root/f"decoder-{suffix}.onnx"), joiner=str(root/f"joiner-{suffix}.int8.onnx"),
            keywords_file=str(keywords), num_threads=1, keywords_score=1.5,
            keywords_threshold=threshold)
        self.engine = self._build(self.threshold)
        self.reset()

    def set_threshold(self, threshold):
        """Change the detection threshold while running (the small model reloads in well under a second)."""
        self.engine = self._build(float(threshold))
        self.threshold = float(threshold)
        self.reset()

    def reset(self):
        self.stream = self.engine.create_stream()

    def accept(self, samples):
        self.stream.accept_waveform(16000, samples)
        detected = False
        while self.engine.is_ready(self.stream):
            self.engine.decode_stream(self.stream)
            self.decode_steps += 1
            result = self.engine.keyword_spotter.get_result(self.stream)
            if result.keyword.strip():
                self.last_tokens = list(result.tokens)
                detected = True
                self.engine.reset_stream(self.stream)
        return detected
