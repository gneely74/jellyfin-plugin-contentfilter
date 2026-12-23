# Colab GPU Content Scanner (`tools/colab_scanner/`)

Offload multi-modal video scanning (**Whisper `large-v3-turbo` + NudeNet + `Qwen/Qwen3-VL-32B-Instruct-FP8`**) to Google Colab GPUs and emit standard `WEBVTT JellyfinContentFilter 1.0.0` `.jcf` sidecar files.

## Quickstart

### 1. Encode a lightweight 480p proxy locally (into Google Drive)
```bash
python3 tools/colab_scanner/prepare_proxy.py \
  "/path/to/Show - S01E01.mkv" \
  "$HOME/Library/CloudStorage/GoogleDrive-*/My Drive/ContentFilter/s01e01_proxy.mp4"
```

### 2. Run the GPU scan on Google Colab (G4 96 GB recommended; L4 24 GB with 8B VLM)
```python
from google.colab import drive
drive.mount("/content/drive")

!pip install -q --upgrade transformers accelerate qwen-vl-utils nudenet onnxruntime-gpu pillow
!python3 /content/scan_video.py \
  --video "/content/drive/MyDrive/ContentFilter/s01e01_proxy.mp4" \
  --output-jcf "/content/drive/MyDrive/ContentFilter/Show - S01E01.jcf" \
  --title "Show - S01E01" \
  --year "2024"
```

On a **24 GB L4**, pass `--vlm-model Qwen/Qwen3-VL-8B-Instruct --whisper-batch-size 2`.

### 3. Copy the `.jcf` sidecar next to the media file in Jellyfin
Drop the generated `.jcf` beside the `.mkv` with the matching basename (e.g., `Show - S01E01.jcf`).
