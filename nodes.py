"""Hardened ComfyUI custom nodes for Matchy Enhance (AI video camera-realism finishing)."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

OFFICIAL_HOST = "studio.matchylabs.xyz"
DEFAULT_BASE_URL = f"https://{OFFICIAL_HOST}"
ENHANCE_URL = f"{DEFAULT_BASE_URL}/enhance?src=comfyui-enhance"
CLIP_ID_RE = re.compile(r"^enh_[a-f0-9]{20}$")
PREFIX_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
MAX_DURATION_SECONDS = 15.0
ALLOWED_VIDEO_EXTS = (".mp4", ".mov", ".webm")
CHUNK_SIZE = 65536


def _resolve_base_url():
    """Return (normalized_root, hostname, port) for the API base URL.

    Uses the official Matchy host unless the operator sets MATCHY_BASE_URL in
    the server environment. Always requires HTTPS without credentials or query data.
    """
    raw = os.environ.get("MATCHY_BASE_URL", "").strip() or DEFAULT_BASE_URL
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "https":
        raise ValueError("MATCHY_BASE_URL must use https://")
    if not parsed.hostname:
        raise ValueError("MATCHY_BASE_URL must include a valid hostname")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("MATCHY_BASE_URL must not contain credentials")
    if parsed.params or parsed.query or parsed.fragment or ";" in parsed.netloc:
        raise ValueError("MATCHY_BASE_URL must not contain params, query, or fragment")
    port = parsed.port
    path = parsed.path.rstrip("/")
    root = urllib.parse.urlunparse(("https", parsed.netloc, path, "", "", ""))
    return root, parsed.hostname.lower(), port


def _is_allowed_download_host(host, port, base_host, base_port):
    if not host:
        return False
    norm_host = host.lower()
    if any(not label for label in norm_host.split(".")):
        return False
    if base_host == OFFICIAL_HOST and base_port in (None, 443):
        if port not in (None, 443):
            return False
        return norm_host == OFFICIAL_HOST or norm_host.endswith(".matchylabs.xyz")
    return norm_host == base_host and port == base_port


def _validate_download_url(raw_url, root, base_host, base_port):
    if not isinstance(raw_url, str):
        raise ValueError("result URL must be a string")
    candidate = raw_url.strip()
    if not candidate or candidate.startswith("//"):
        raise ValueError("result URL must be an absolute https:// URL or root-relative path")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        raise ValueError("result URL contains invalid control characters")
    if candidate.startswith("/"):
        candidate = urllib.parse.urljoin(root + "/", candidate)
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme != "https":
        raise ValueError("Download URL must use https://")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Download URL must not contain credentials")
    if not parsed.hostname:
        raise ValueError("Download URL must include a hostname")
    if not _is_allowed_download_host(parsed.hostname, parsed.port, base_host, base_port):
        raise ValueError(f"Download host is not allowed: {parsed.hostname}")
    return candidate


def _validate_clip_id(clip_id):
    if not isinstance(clip_id, str) or not CLIP_ID_RE.fullmatch(clip_id):
        raise ValueError("Matchy Enhance returned an invalid clip id")
    return clip_id


def _sanitize_prefix(filename_prefix):
    raw = str(filename_prefix or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", raw).strip("_-")[:64]
    if not cleaned or not PREFIX_RE.fullmatch(cleaned):
        return "matchy_enhanced"
    return cleaned


def _get_output_dir():
    try:
        import folder_paths  # type: ignore

        out_dir = folder_paths.get_output_directory()
    except ImportError:
        out_dir = os.path.join(os.getcwd(), "output")
    os.makedirs(out_dir, exist_ok=True)
    return os.path.realpath(out_dir)


def _get_allowed_input_dirs():
    dirs = []
    try:
        import folder_paths  # type: ignore

        for getter in ("get_input_directory", "get_output_directory", "get_temp_directory"):
            fn = getattr(folder_paths, getter, None)
            if callable(fn):
                d = fn()
                if d:
                    dirs.append(os.path.realpath(d))
    except ImportError:
        cwd = os.getcwd()
        for sub in ("input", "output", "temp"):
            dirs.append(os.path.realpath(os.path.join(cwd, sub)))
    return dirs


def _is_inside_dir(path, directory):
    try:
        return os.path.commonpath([directory, path]) == directory
    except ValueError:
        return False


def _has_video_magic(header):
    if len(header) < 12:
        return False
    return header[4:8] == b"ftyp" or header[:4] == b"\x1a\x45\xdf\xa3"


def _validate_input_video_path(raw_path, allow_temp_file=None):
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("Provide a video_path or connect VHS_FILENAMES from VideoHelperSuite.")
    expanded = os.path.expanduser(raw_path.strip())
    if not expanded.lower().endswith(ALLOWED_VIDEO_EXTS):
        raise ValueError("Input video must be an .mp4, .mov, or .webm file.")
    resolved = os.path.realpath(expanded)
    if not os.path.isfile(resolved):
        raise FileNotFoundError(f"Video file not found: {resolved}")

    temp_allowed = allow_temp_file is not None and resolved == os.path.realpath(allow_temp_file)
    allow_external = os.environ.get("MATCHY_ALLOW_EXTERNAL_INPUT", "").strip() == "1"
    if not temp_allowed and not allow_external:
        allowed_dirs = _get_allowed_input_dirs()
        if not any(_is_inside_dir(resolved, d) for d in allowed_dirs):
            raise ValueError(
                "Input video must be inside ComfyUI's input, output, or temp directory "
                "(or set MATCHY_ALLOW_EXTERNAL_INPUT=1 in the server environment)."
            )

    size = os.path.getsize(resolved)
    if size <= 0:
        raise ValueError("Input video file is empty.")
    if size > MAX_UPLOAD_BYTES:
        raise ValueError(f"Input video exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit.")

    with open(resolved, "rb") as fh:
        header = fh.read(12)
    if not _has_video_magic(header):
        raise ValueError("Input file does not look like a valid MP4, MOV, or WebM video.")
    return resolved


def _safe_output_path(out_dir, clip_id, filename_prefix="matchy_enhanced"):
    safe_id = _validate_clip_id(clip_id)
    safe_prefix = _sanitize_prefix(filename_prefix)
    real_out_dir = os.path.realpath(out_dir)
    filename = f"{safe_prefix}_{safe_id}.mp4"
    if os.path.basename(filename) != filename:
        raise ValueError("Invalid output filename")
    raw_target = os.path.join(real_out_dir, filename)
    if os.path.islink(raw_target):
        raise ValueError("Refusing to write output through a symlink")
    resolved = os.path.realpath(raw_target)
    if not _is_inside_dir(resolved, real_out_dir) or os.path.dirname(resolved) != real_out_dir:
        raise ValueError("Output path must reside directly inside the ComfyUI output directory")
    return resolved


def _resolve_api_key(api_key=""):
    token = (
        os.environ.get("MATCHY_ENHANCE_KEY", "").strip()
        or os.environ.get("MATCHY_API_KEY", "").strip()
        or (api_key or "").strip()
    )
    if not token:
        raise RuntimeError(
            "Missing MATCHY_ENHANCE_KEY environment variable (recommended so keys stay out of workflow JSONs). "
            f"Try 1 free 6s clip or get 100 clips for $9 at {ENHANCE_URL}"
        )
    return token


class _SafeHTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, root, base_host, base_port):
        super().__init__()
        self._root = root
        self._base_host = base_host
        self._base_port = base_port

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not isinstance(newurl, str) or not newurl.strip() or newurl.startswith("//"):
            raise ValueError("Unsafe redirect location")
        target = newurl.strip()
        if target.startswith("/"):
            parsed_req = urllib.parse.urlparse(req.full_url)
            req_origin = urllib.parse.urlunparse((parsed_req.scheme, parsed_req.netloc, "", "", "", ""))
            target = urllib.parse.urljoin(req_origin + "/", target)
        validated = _validate_download_url(target, self._root, self._base_host, self._base_port)
        redirected = super().redirect_request(req, fp, code, msg, headers, validated)
        if redirected is not None:
            for hdr_dict in (redirected.headers, redirected.unredirected_hdrs):
                for key in list(hdr_dict.keys()):
                    if key.lower() == "authorization":
                        del hdr_dict[key]
        return redirected


def _build_https_opener(root, base_host, base_port):
    """Build an HTTPS-only OpenerDirector without FileHandler, HTTPHandler, or FTPHandler."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.UnknownHandler())
    opener.add_handler(urllib.request.HTTPSHandler())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(_SafeHTTPSRedirectHandler(root, base_host, base_port))
    return opener


def _download_to_output(opener, download_url, out_dir, clip_id, filename_prefix="matchy_enhanced"):
    out_path = _safe_output_path(out_dir, clip_id, filename_prefix)
    req = urllib.request.Request(download_url, method="GET")
    tmp_path = None
    try:
        with opener.open(req, timeout=180) as resp:
            content_length = resp.headers.get("Content-Length") if resp.headers else None
            if content_length is not None:
                try:
                    expected = int(content_length)
                except ValueError:
                    expected = 0
                if expected > MAX_DOWNLOAD_BYTES:
                    raise ValueError(f"Output exceeds {MAX_DOWNLOAD_BYTES} byte safety limit")
            with tempfile.NamedTemporaryFile(
                dir=out_dir,
                prefix=f".{clip_id}-",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                total = 0
                while True:
                    chunk = resp.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise ValueError(f"Output exceeds {MAX_DOWNLOAD_BYTES} byte safety limit")
                    tmp_file.write(chunk)
        # Re-check target immediately before replacing to guard against symlink swaps.
        final_path = _safe_output_path(out_dir, clip_id, filename_prefix)
        os.replace(tmp_path, final_path)
        tmp_path = None
        return final_path
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _pick_video_path(video_path="", vhs_filenames=None):
    if isinstance(video_path, str) and video_path.strip():
        return video_path.strip()
    if isinstance(vhs_filenames, (list, tuple)) and len(vhs_filenames) == 2 and isinstance(vhs_filenames[1], (list, tuple)):
        candidates = [
            p for p in vhs_filenames[1]
            if isinstance(p, str) and p.strip().lower().endswith(ALLOWED_VIDEO_EXTS)
        ]
        if candidates:
            return candidates[-1].strip()
    if isinstance(video_path, (list, tuple)) and len(video_path) == 2 and isinstance(video_path[1], (list, tuple)):
        candidates = [
            p for p in video_path[1]
            if isinstance(p, str) and p.strip().lower().endswith(ALLOWED_VIDEO_EXTS)
        ]
        if candidates:
            return candidates[-1].strip()
    return ""


def _enhance_file(
    video_path,
    api_key="",
    filename_prefix="matchy_enhanced",
    poll_interval=2.5,
    max_polls=180,
    allow_temp_file=None,
):
    root, base_host, base_port = _resolve_base_url()
    token = _resolve_api_key(api_key)
    resolved = _validate_input_video_path(video_path, allow_temp_file=allow_temp_file)

    with open(resolved, "rb") as fh:
        data = fh.read()

    opener = _build_https_opener(root, base_host, base_port)
    upload_headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/octet-stream",
        "Content-Length": str(len(data)),
        "X-Name": urllib.parse.quote(os.path.basename(resolved), safe=""),
    }
    req = urllib.request.Request(
        f"{root}/api/enhance/clips",
        data=data,
        headers=upload_headers,
        method="POST",
    )
    try:
        with opener.open(req, timeout=180) as resp:
            created = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        try:
            msg = json.loads(detail).get("error", detail)
        except Exception:
            msg = detail
        if exc.code in (401, 402):
            raise RuntimeError(f"{msg} — get a key or top up at {ENHANCE_URL}") from exc
        if exc.code in (413, 415, 429):
            raise RuntimeError(f"Matchy Enhance rejected the clip (HTTP {exc.code}): {msg}") from exc
        raise RuntimeError(f"Matchy Enhance returned HTTP {exc.code}: {msg}") from exc

    clip_id = _validate_clip_id(created.get("id"))
    poll_headers = {"Authorization": f"Bearer {token}"}
    poll_token = created.get("poll_token")
    if isinstance(poll_token, str) and re.fullmatch(r"[a-f0-9]{64}", poll_token):
        poll_headers["X-Enhance-Token"] = poll_token

    for _ in range(max_polls):
        poll_req = urllib.request.Request(
            f"{root}/api/enhance/clips/{clip_id}",
            headers=poll_headers,
            method="GET",
        )
        with opener.open(poll_req, timeout=30) as poll:
            state = json.loads(poll.read().decode("utf-8"))
        status = state.get("status")
        if status == "done":
            result_url = state.get("result") or ""
            if not result_url:
                raise RuntimeError(f"Clip {clip_id} finished without a result URL.")
            download_url = _validate_download_url(result_url, root, base_host, base_port)
            out_dir = _get_output_dir()
            return _download_to_output(opener, download_url, out_dir, clip_id, filename_prefix)
        if status == "failed":
            raise RuntimeError(state.get("error") or f"Matchy Enhance failed on clip {clip_id}.")
        time.sleep(poll_interval)
    raise TimeoutError(f"Timed out waiting for Matchy Enhance clip {clip_id}.")


def _images_to_uint8(images):
    import numpy as np  # type: ignore

    if hasattr(images, "detach"):
        arr = images.detach().cpu().numpy()
    else:
        arr = np.asarray(images)
    if arr.ndim != 4 or arr.shape[-1] != 3:
        raise ValueError(f"Expected IMAGE tensor with shape [N, H, W, 3], got {arr.shape}")
    if arr.shape[0] <= 0:
        raise ValueError("IMAGE batch is empty.")
    h = arr.shape[1] - (arr.shape[1] % 2)
    w = arr.shape[2] - (arr.shape[2] % 2)
    if h < 2 or w < 2:
        raise ValueError("IMAGE resolution is too small.")
    arr = arr[:, :h, :w, :]
    if arr.dtype != np.uint8:
        arr = np.clip(arr * 255.0 + 0.5, 0, 255).astype(np.uint8)
    return np.ascontiguousarray(arr)


def _encode_images_to_mp4(images, fps, out_path):
    frames = _images_to_uint8(images)
    n_frames, height, width, _ = frames.shape
    fps_val = float(fps)

    # 1. PyAV (ships with ComfyUI core)
    try:
        import av  # type: ignore
        from fractions import Fraction

        rate = Fraction(fps_val).limit_denominator(1000)
        with av.open(out_path, mode="w", format="mp4") as container:
            stream = container.add_stream("libx264", rate=rate)
            stream.width = width
            stream.height = height
            stream.pix_fmt = "yuv420p"
            stream.options = {"crf": "16", "preset": "fast"}
            for i in range(n_frames):
                vf = av.VideoFrame.from_ndarray(frames[i], format="rgb24")
                for packet in stream.encode(vf):
                    container.mux(packet)
            for packet in stream.encode():
                container.mux(packet)
        return out_path
    except ImportError:
        pass

    # 2. ffmpeg CLI (no shell)
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        cmd = [
            ffmpeg_bin,
            "-y",
            "-loglevel", "error",
            "-f", "rawvideo",
            "-pix_fmt", "rgb24",
            "-s", f"{width}x{height}",
            "-r", f"{fps_val:.6f}",
            "-i", "pipe:0",
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "16",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            out_path,
        ]
        subprocess.run(cmd, input=frames.tobytes(), check=True)
        return out_path

    # 3. OpenCV fallback
    try:
        import cv2  # type: ignore

        writer = cv2.VideoWriter(out_path, cv2.VideoWriter_fourcc(*"mp4v"), fps_val, (width, height))
        if not writer.isOpened():
            raise RuntimeError("cv2.VideoWriter failed to open output MP4")
        try:
            for i in range(n_frames):
                writer.write(cv2.cvtColor(frames[i], cv2.COLOR_RGB2BGR))
        finally:
            writer.release()
        return out_path
    except ImportError as exc:
        raise RuntimeError(
            "Matchy Enhance Frames requires PyAV (av), ffmpeg, or opencv-python (cv2) to encode video."
        ) from exc


def _decode_mp4_to_images(mp4_path):
    import numpy as np  # type: ignore
    import torch  # type: ignore

    frames = []
    # 1. PyAV
    try:
        import av  # type: ignore

        with av.open(mp4_path, mode="r") as container:
            for frame in container.decode(video=0):
                frames.append(frame.to_ndarray(format="rgb24"))
    except ImportError:
        # 2. OpenCV
        try:
            import cv2  # type: ignore

            cap = cv2.VideoCapture(mp4_path)
            try:
                while True:
                    ok, bgr = cap.read()
                    if not ok:
                        break
                    frames.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
            finally:
                cap.release()
        except ImportError:
            # 3. ffmpeg + ffprobe
            ffmpeg_bin = shutil.which("ffmpeg")
            ffprobe_bin = shutil.which("ffprobe")
            if not ffmpeg_bin or not ffprobe_bin:
                raise RuntimeError(
                    "Matchy Enhance Frames requires PyAV (av), opencv-python (cv2), or ffmpeg/ffprobe to decode video."
                )
            probe = subprocess.run(
                [
                    ffprobe_bin,
                    "-v", "error",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=width,height",
                    "-of", "csv=p=0:s=x",
                    mp4_path,
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            w_str, h_str = probe.stdout.strip().split("x")
            w, h = int(w_str), int(h_str)
            raw = subprocess.run(
                [ffmpeg_bin, "-loglevel", "error", "-i", mp4_path, "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                capture_output=True,
                check=True,
            ).stdout
            arr = np.frombuffer(raw, dtype=np.uint8).reshape((-1, h, w, 3))
            return torch.from_numpy(arr.astype(np.float32) / 255.0)

    if not frames:
        raise RuntimeError("Enhanced video contained no decodable frames.")
    arr = np.stack(frames, axis=0).astype(np.float32) / 255.0
    return torch.from_numpy(arr)


class MatchyEnhanceVideoFileNode:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "filename_prefix": ("STRING", {"default": "matchy_enhanced"}),
            },
            "optional": {
                "video_path": (
                    "STRING",
                    {
                        "default": "",
                        "multiline": False,
                        "tooltip": "Path to an .mp4/.mov/.webm inside ComfyUI input, output, or temp directory.",
                    },
                ),
                "vhs_filenames": ("VHS_FILENAMES",),
                "api_key": (
                    "STRING",
                    {
                        "default": "",
                        "tooltip": "Leave blank and set MATCHY_ENHANCE_KEY env var so credentials are never saved in workflow JSONs.",
                    },
                ),
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("enhanced_mp4_path",)
    FUNCTION = "enhance"
    CATEGORY = "video/enhance"

    def enhance(self, filename_prefix="matchy_enhanced", video_path="", vhs_filenames=None, api_key=""):
        chosen = _pick_video_path(video_path, vhs_filenames)
        out_path = _enhance_file(chosen, api_key=api_key, filename_prefix=filename_prefix)
        return (out_path,)


class MatchyEnhanceImagesNode:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE",),
                "fps": ("FLOAT", {"default": 16.0, "min": 8.0, "max": 60.0, "step": 1.0}),
                "filename_prefix": ("STRING", {"default": "matchy_enhanced"}),
            },
            "optional": {
                "api_key": (
                    "STRING",
                    {
                        "default": "",
                        "tooltip": "Leave blank and set MATCHY_ENHANCE_KEY env var so credentials are never saved in workflow JSONs.",
                    },
                ),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("enhanced_images", "enhanced_mp4_path")
    FUNCTION = "enhance"
    CATEGORY = "video/enhance"

    def enhance(self, images, fps=16.0, filename_prefix="matchy_enhanced", api_key=""):
        n_frames = int(images.shape[0]) if hasattr(images, "shape") else len(images)
        fps_val = float(fps)
        if n_frames <= 0:
            raise ValueError("IMAGE batch is empty.")
        if fps_val <= 0 or n_frames / fps_val > MAX_DURATION_SECONDS + 0.25:
            raise ValueError(
                f"Clip length ({n_frames / max(fps_val, 0.001):.1f}s) exceeds Matchy Enhance's 15s per-clip limit."
            )
        fd, tmp_mp4 = tempfile.mkstemp(prefix="matchy-in-", suffix=".mp4")
        os.close(fd)
        try:
            _encode_images_to_mp4(images, fps_val, tmp_mp4)
            out_path = _enhance_file(
                tmp_mp4,
                api_key=api_key,
                filename_prefix=filename_prefix,
                allow_temp_file=tmp_mp4,
            )
        finally:
            if os.path.exists(tmp_mp4):
                try:
                    os.unlink(tmp_mp4)
                except OSError:
                    pass
        enhanced_images = _decode_mp4_to_images(out_path)
        return (enhanced_images, out_path)


NODE_CLASS_MAPPINGS = {
    "MatchyEnhanceVideoFile": MatchyEnhanceVideoFileNode,
    "MatchyEnhanceImages": MatchyEnhanceImagesNode,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "MatchyEnhanceVideoFile": "Matchy Enhance Video File (Matchy Labs)",
    "MatchyEnhanceImages": "Matchy Enhance Frames (Wan / LTX / Hunyuan)",
}
