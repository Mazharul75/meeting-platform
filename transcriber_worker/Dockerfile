FROM python:3.12-slim

RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user PATH=/home/user/.local/bin:$PATH HF_HOME=/home/user/.cache/huggingface
WORKDIR /home/user/app

COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Download the model while building so the first request is not slow.
ARG WHISPER_MODEL=IamSanjid/tugstugi_bengaliai-regional-asr_whisper-medium-ct2
ENV WHISPER_MODEL=${WHISPER_MODEL}
RUN python -c "import os; from faster_whisper import WhisperModel; WhisperModel(os.environ['WHISPER_MODEL'], device='cpu', compute_type='int8')"

COPY --chown=user worker.py .
EXPOSE 7860
CMD ["uvicorn", "worker:app", "--host", "0.0.0.0", "--port", "7860"]
