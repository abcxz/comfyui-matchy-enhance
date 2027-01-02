# comfyui-matchy-enhance

ComfyUI custom nodes for **Matchy Enhance**: plug onto the end of any **Wan 2.2**, **LTX-2.5**, **HunyuanVideo**, **Kling**, **Veo**, **Grok**, or **MiniMax** graph for GPU HD restoration/upscaling or camera-realism finishing.

- **Two modes (`mode` widget):**
  - `upscale` (default): GPU neural restoration & upscaling (480p to 960p, 720p to 1080p, 1080p restored in place).
  - `realism`: removes waxy/plastic AI look frame for frame while keeping length, framing, motion, and audio.
- **Try 1 free 5s clip with zero setup:** leave `MATCHY_ENHANCE_KEY` unset and the node runs 1 free 5s watermarked preview automatically. Or try it in the browser at [studio.matchylabs.xyz/enhance](https://studio.matchylabs.xyz/enhance?src=comfyui-enhance) or on [Hugging Face](https://huggingface.co/spaces/danmdan/matchy-ai-video-enhance).
- **Simple prepaid packs (no subscription):** **$9 for 100 clips** (up to 15s, 1080p, 100 MB each) · **$49 for 1,000 clips**. Failed clips automatically refund their credit.

## Install

Via the [Comfy Registry (`@matchylabs`)](https://registry.comfy.org/publishers/matchylabs/nodes/comfyui-matchy-enhance):

```bash
comfy node install comfyui-matchy-enhance
export MATCHY_ENHANCE_KEY="ohf_live_..."
```

Or install manually from Git:

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/abcxz/comfyui-matchy-enhance.git
# Optional for clean paid clips (omit to test 1 free 5s preview first):
export MATCHY_ENHANCE_KEY="ohf_live_..."
```

On Windows (PowerShell):

```powershell
setx MATCHY_ENHANCE_KEY "ohf_live_..."
```

Leave the optional `api_key` widget blank so credentials are never saved into exported workflow JSONs.

## Nodes

### 1. `Matchy Enhance Frames (Wan / LTX / Hunyuan)`
- Plugs straight onto the `IMAGE` output of `VAEDecode` (set `fps` to match your sampler: e.g., `16` for Wan 2.2, `24` for LTX-2.5 / HunyuanVideo).
- Pick `mode`: `upscale` (default) or `realism`.
- Outputs both `enhanced_images` (`IMAGE`) for downstream ComfyUI nodes and `enhanced_mp4_path` (`STRING`) saved in ComfyUI's output folder.
- Uses PyAV (`av`, bundled in ComfyUI) with automatic OpenCV (`cv2`) fallback (no external binaries or extra `pip install` needed).

### 2. `Matchy Enhance Video File (Matchy Labs)`
- Plugs onto the end of `VHS_VideoCombine` (`vhs_filenames`), `SaveVideo`, `Wan22CloudGenerate` (`mp4_path`), or any `.mp4` / `.mov` / `.webm` file path inside ComfyUI's `input`, `output`, or `temp` directory.
- Zero external dependencies (Python stdlib only).

## Security Design

- **Env-only credentials & endpoint:** reads `MATCHY_ENHANCE_KEY` (or `MATCHY_API_KEY`) from your environment when provided (or runs 1 free watermarked preview when blank). There is no workflow-editable `base_url` widget; operators running a custom gateway may set `MATCHY_BASE_URL` (strict `https://` only, no userinfo/query/fragment/semicolons).
- **HTTPS-only downloads & redirect pinning:** uses a custom `OpenerDirector` without `urlretrieve`, `FileHandler`, `HTTPHandler`, or `FTPHandler`. Every download URL and redirect is validated against `studio.matchylabs.xyz` / `*.matchylabs.xyz` (port 443) or the exact operator host/port, and `Authorization` is stripped on redirects.
- **Input validation & atomic output:** verifies input files reside inside ComfyUI's `input`/`output`/`temp` directories (override with `MATCHY_ALLOW_EXTERNAL_INPUT=1` only if you trust your workflows), checks MP4/MOV/WebM magic bytes and the 100 MB limit before upload, validates returned clip IDs (`^enh_[a-f0-9]{20}$`), rejects symlinks, enforces `realpath` + `commonpath` containment inside `folder_paths.get_output_directory()`, caps downloads at 200 MB, and writes atomically via temp file + `os.replace`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Links

- [Matchy Enhance (Web + Free 5s Preview)](https://studio.matchylabs.xyz/enhance?src=comfyui-enhance)
- [Hugging Face Enhance Space](https://huggingface.co/spaces/danmdan/matchy-ai-video-enhance)
- [Side-by-Side Browser Compare Tool](https://studio.matchylabs.xyz/tools/compare-ai-videos)
- [Wan 2.2 Cloud Node](https://github.com/abcxz/comfyui-wan22-cloud)
