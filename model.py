"""
model.py - Video Web-Optimization with Metadata Repair

Welcome! If you are integrating a new model into the NOAA/NMFS ecosystem,
THIS IS THE ONLY PYTHON FILE YOU NEED TO EDIT.

The surrounding infrastructure (app.py, inference_runner.py) handles downloading
files from Google Cloud Storage (GCS), setting up the web server, and uploading
the final results back to GCS.

Your goal:
1. Parse and validate `config["metadata_repair"]` options.
2. Probe the input video to inspect its codec and metadata health.
3. Remux (H.264) or transcode (non-H.264) to web-optimized MP4, triggering
   timestamp reconstruction only when needed (or forced).
4. Verify the output MP4 before handing it back to app.py for GCS upload.

Example `config` payload structure:
{
    "metadata_repair": {
        "mode": "auto",            # "off" (default) | "auto" | "force"
        "fps": 10,                 # Required (> 0) when mode is "auto" or "force"
        "probesize": "500M",       # Optional override for deep probe/repair
        "analyzeduration": "500M", # Optional override for deep probe/repair
        "drop_audio": false        # Optional; strip audio during repair pass
    }
}
"""

from dataclasses import dataclass, field
import json
import os
import subprocess
from typing import Any, Dict, List, Optional, Tuple

VALID_REPAIR_MODES = ("off", "auto", "force")
# Frame rates above this threshold almost always indicate a leaked container
# timebase (e.g., 1000/1 or 90000/1) rather than a real scientific camera FPS.
MAX_SANE_FPS = 1000.0


@dataclass(frozen=True)
class MetadataRepairConfig:
    """Validated configuration for metadata health checks and timestamp repair."""

    mode: str = "off"
    fps: Optional[float] = None
    probesize: str = "500M"
    analyzeduration: str = "500M"
    drop_audio: bool = False

    @classmethod
    def from_config(cls, config: Optional[Dict[str, Any]]) -> "MetadataRepairConfig":
        """
        Parses and validates `config["metadata_repair"]`.

        Fails fast on invalid modes or missing/invalid `fps` when repair is active
        so scientific video timing is never guessed.
        """
        config = config or {}
        raw = config.get("metadata_repair")

        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError(
                f"'metadata_repair' must be a JSON object, got {type(raw).__name__}."
            )

        mode = str(raw.get("mode", "off")).strip().lower()
        if mode not in VALID_REPAIR_MODES:
            raise ValueError(
                f"Invalid metadata_repair.mode '{mode}'. "
                f"Expected one of: {', '.join(VALID_REPAIR_MODES)}."
            )

        fps_raw = raw.get("fps")
        fps: Optional[float] = None
        if fps_raw is not None and fps_raw != "":
            try:
                fps = float(fps_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Invalid metadata_repair.fps '{fps_raw}': must be a positive number."
                ) from exc
            if fps <= 0:
                raise ValueError(
                    f"Invalid metadata_repair.fps '{fps}': must be greater than 0."
                )

        if mode in ("auto", "force") and fps is None:
            raise ValueError(
                f"metadata_repair.fps is required when metadata_repair.mode is '{mode}'."
            )

        probesize = str(raw.get("probesize", "500M")).strip()
        analyzeduration = str(raw.get("analyzeduration", "500M")).strip()
        if not probesize or not analyzeduration:
            raise ValueError(
                "metadata_repair.probesize and analyzeduration must be non-empty strings."
            )

        drop_audio_raw = raw.get("drop_audio", False)
        if isinstance(drop_audio_raw, bool):
            drop_audio = drop_audio_raw
        elif isinstance(drop_audio_raw, str):
            drop_audio = drop_audio_raw.strip().lower() in ("true", "1", "yes")
        else:
            drop_audio = bool(drop_audio_raw)

        return cls(
            mode=mode,
            fps=fps,
            probesize=probesize,
            analyzeduration=analyzeduration,
            drop_audio=drop_audio,
        )


@dataclass
class VideoProbeResult:
    """Structured summary of an ffprobe inspection."""

    probe_succeeded: bool
    video_codec: Optional[str] = None
    duration: Optional[float] = None
    fps: Optional[float] = None
    has_audio: bool = False
    probe_error: Optional[str] = None
    issues: List[str] = field(default_factory=list)

    @property
    def is_healthy(self) -> bool:
        return self.probe_succeeded and len(self.issues) == 0


def _parse_rational_fps(rate_str: Optional[str]) -> Optional[float]:
    """Safely converts an ffprobe rational frame rate string (e.g. '30000/1001') to float."""
    if not rate_str or rate_str in ("N/A", "0/0"):
        return None
    try:
        if "/" in rate_str:
            num_str, den_str = rate_str.split("/", 1)
            num, den = float(num_str), float(den_str)
            if den == 0:
                return None
            return num / den
        return float(rate_str)
    except ValueError:
        return None


def _parse_positive_float(val: Any) -> Optional[float]:
    """Safely parses a numeric string/value into float, returning None if invalid or N/A."""
    if val is None or val == "N/A":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def probe_video(
    filepath: str,
    probesize: Optional[str] = None,
    analyzeduration: Optional[str] = None,
) -> VideoProbeResult:
    """
    Runs ffprobe to extract codec, duration, frame rate, and container health.

    When `probesize` / `analyzeduration` are provided, performs a deep scan
    suitable for unfinalized or damaged headers.
    """
    cmd = ["ffprobe", "-v", "error"]
    if probesize:
        cmd.extend(["-probesize", probesize])
    if analyzeduration:
        cmd.extend(["-analyzeduration", analyzeduration])
    cmd.extend([
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        filepath,
    ])

    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode != 0:
        err = (result.stderr or "").strip() or f"exit code {result.returncode}"
        return VideoProbeResult(
            probe_succeeded=False,
            probe_error=err,
            issues=[f"ffprobe failed ({err})"],
        )

    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return VideoProbeResult(
            probe_succeeded=False,
            probe_error=f"invalid ffprobe JSON: {exc}",
            issues=[f"ffprobe returned invalid JSON ({exc})"],
        )

    streams = info.get("streams", [])
    fmt = info.get("format", {})

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    if video_stream is None:
        return VideoProbeResult(
            probe_succeeded=True,
            has_audio=has_audio,
            issues=["no video stream found"],
        )

    video_codec = video_stream.get("codec_name")

    # Prefer stream duration, fall back to container format duration
    duration = _parse_positive_float(video_stream.get("duration"))
    if duration is None:
        duration = _parse_positive_float(fmt.get("duration"))

    # Prefer average frame rate, fall back to r_frame_rate
    fps = _parse_rational_fps(video_stream.get("avg_frame_rate"))
    if fps is None or fps <= 0:
        fps = _parse_rational_fps(video_stream.get("r_frame_rate"))

    issues: List[str] = []
    if not video_codec:
        issues.append("missing video codec")
    if duration is None or duration <= 0:
        issues.append(f"invalid or missing duration ({duration})")
    if fps is None or fps <= 0:
        issues.append(f"invalid or missing frame rate ({fps})")
    elif fps > MAX_SANE_FPS:
        issues.append(f"implausible frame rate ({fps:.2f} fps; likely timebase leak)")

    return VideoProbeResult(
        probe_succeeded=True,
        video_codec=video_codec,
        duration=duration,
        fps=fps,
        has_audio=has_audio,
        issues=issues,
    )


def build_ffmpeg_command(
    filepath: str,
    output_file_path: str,
    video_codec: str,
    repair_cfg: MetadataRepairConfig,
    use_repair: bool,
    strict: bool,
    repair_reason: Optional[str] = None,
) -> List[str]:
    """Builds the ffmpeg command for either the standard pass or the metadata repair pass."""
    cmd = ["ffmpeg", "-y"]

    # Abort on mid-file stream/timestamp errors during the standard pass so
    # borderline files trigger fallback instead of silently producing bad MP4s.
    if strict:
        cmd.append("-xerror")

    # Input-side recovery flags MUST appear before -i
    if use_repair:
        cmd.extend([
            "-probesize", repair_cfg.probesize,
            "-analyzeduration", repair_cfg.analyzeduration,
            "-fflags", "+genpts+igndts",
            "-r", f"{repair_cfg.fps:g}",
        ])

    cmd.extend(["-i", filepath])

    # Video stream handling
    if video_codec == "h264":
        print("[MODEL] Action: Remuxing (h.264 detected)")
        cmd.extend(["-c:v", "copy"])
    else:
        print(f"[MODEL] Action: Transcoding ({video_codec} -> h.264)")
        cmd.extend([
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", "23",
            "-pix_fmt", "yuv420p",  # Ensure web compatibility for colorspace
        ])

    # Audio stream handling: keep audio if present unless drop_audio is enabled during repair
    if use_repair and repair_cfg.drop_audio:
        print("[MODEL] Action: Dropping audio (-an) per metadata_repair.drop_audio")
        cmd.append("-an")
    else:
        print("[MODEL] Action: Transcoding audio to aac (if present)")
        cmd.extend(["-c:a", "aac", "-b:a", "128k"])

    # Record provenance in container metadata when timestamps are reconstructed
    if use_repair:
        provenance = (
            f"metadata_repaired: mode={repair_cfg.mode}; "
            f"fps={repair_cfg.fps:g}; reason={repair_reason or 'unspecified'}"
        )
        cmd.extend(["-metadata", f"comment={provenance}"])

    # Optimize MP4 for web streaming
    cmd.extend(["-movflags", "+faststart", output_file_path])
    return cmd


def _execute_ffmpeg(cmd: List[str]) -> Tuple[bool, str]:
    """Runs ffmpeg and returns (success, stderr)."""
    print(f"[MODEL] Executing: {' '.join(cmd)}")
    process = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return process.returncode == 0, process.stderr


def _safe_remove(path: str) -> None:
    """Removes a partial or invalid local output file if it exists."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def run_inference(input_dir: str, output_file_path: str, config: dict):
    """
    Core inference logic.

    Parameters
    ----------
    input_dir : str
        Local directory where all your input images/videos have ALREADY been downloaded.
    output_file_path : str
        The exact local file path where you MUST save your final results.
    config : dict
        The "config" dictionary passed from the Airflow payload. Supports an optional
        "metadata_repair" object with keys: mode, fps, probesize, analyzeduration, drop_audio.
    """
    print("[MODEL] Starting video optimization...")

    # 1. Validate configuration up front (fails fast on bad config)
    repair_cfg = MetadataRepairConfig.from_config(config)
    print(
        f"[MODEL] Metadata repair config: mode={repair_cfg.mode}, "
        f"fps={repair_cfg.fps}, drop_audio={repair_cfg.drop_audio}"
    )

    # 2. Locate input video
    input_files = [
        f for f in os.listdir(input_dir)
        if os.path.isfile(os.path.join(input_dir, f))
    ]
    if not input_files:
        raise FileNotFoundError("[MODEL] No input files found in directory!")

    filename = input_files[0]
    filepath = os.path.join(input_dir, filename)
    print(f"[MODEL] Analyzing {filename}...")

    # 3. Pre-flight probe & execution routing
    used_repair = False
    repair_reason: Optional[str] = None

    if repair_cfg.mode == "force":
        # Skip health check; deep-probe only to determine the video codec
        probe = probe_video(
            filepath,
            probesize=repair_cfg.probesize,
            analyzeduration=repair_cfg.analyzeduration,
        )
        if not probe.video_codec:
            raise RuntimeError(
                f"Could not determine video codec even with deep probe: "
                f"{'; '.join(probe.issues)}"
            )
        print(f"[MODEL] Detected Video Codec (deep probe): {probe.video_codec}")
        used_repair = True
        repair_reason = "forced by config"
        cmd = build_ffmpeg_command(
            filepath=filepath,
            output_file_path=output_file_path,
            video_codec=probe.video_codec,
            repair_cfg=repair_cfg,
            use_repair=True,
            strict=False,
            repair_reason=repair_reason,
        )
        ok, stderr = _execute_ffmpeg(cmd)
        if not ok:
            _safe_remove(output_file_path)
            print(f"[MODEL] ffmpeg repair error output: {stderr}")
            raise RuntimeError(f"ffmpeg forced repair failed: {stderr.strip()}")

    else:
        # "off" or "auto": run fast standard probe first
        probe = probe_video(filepath)
        print(
            f"[MODEL] Pre-flight probe: healthy={probe.is_healthy}, "
            f"codec={probe.video_codec}, duration={probe.duration}, "
            f"fps={probe.fps}, has_audio={probe.has_audio}"
        )

        if not probe.is_healthy:
            issues_str = "; ".join(probe.issues)
            if repair_cfg.mode == "off":
                raise RuntimeError(
                    f"Broken video metadata detected ({issues_str}). "
                    "Re-run with config.metadata_repair = {'mode': 'auto', 'fps': <known_fps>} to repair."
                )

            # mode == "auto" and pre-flight detected corruption
            print(f"[MODEL] Metadata corruption detected ({issues_str}). Triggering repair pass...")
            video_codec = probe.video_codec
            if not video_codec:
                deep_probe = probe_video(
                    filepath,
                    probesize=repair_cfg.probesize,
                    analyzeduration=repair_cfg.analyzeduration,
                )
                video_codec = deep_probe.video_codec
                if not video_codec:
                    raise RuntimeError(
                        f"Could not determine video codec even with deep probe: "
                        f"{'; '.join(deep_probe.issues)}"
                    )

            used_repair = True
            repair_reason = issues_str
            cmd = build_ffmpeg_command(
                filepath=filepath,
                output_file_path=output_file_path,
                video_codec=video_codec,
                repair_cfg=repair_cfg,
                use_repair=True,
                strict=False,
                repair_reason=repair_reason,
            )
            ok, stderr = _execute_ffmpeg(cmd)
            if not ok:
                _safe_remove(output_file_path)
                print(f"[MODEL] ffmpeg repair error output: {stderr}")
                raise RuntimeError(f"ffmpeg repair pass failed: {stderr.strip()}")

        else:
            # Healthy header: run standard pass with -xerror to catch mid-file corruption
            cmd = build_ffmpeg_command(
                filepath=filepath,
                output_file_path=output_file_path,
                video_codec=probe.video_codec,
                repair_cfg=repair_cfg,
                use_repair=False,
                strict=True,
            )
            ok, stderr = _execute_ffmpeg(cmd)

            if not ok:
                _safe_remove(output_file_path)
                if repair_cfg.mode == "off":
                    print(f"[MODEL] ffmpeg error output: {stderr}")
                    raise RuntimeError(
                        f"ffmpeg standard pass failed ({stderr.strip()}). "
                        "Re-run with metadata_repair enabled if this file has broken timestamps."
                    )

                # Runtime fallback for files with clean headers but mid-stream errors
                print(
                    "[MODEL] Standard pass failed on healthy-looking header. "
                    "Falling back to metadata repair pass..."
                )
                used_repair = True
                repair_reason = "runtime fallback after standard pass failure"
                repair_cmd = build_ffmpeg_command(
                    filepath=filepath,
                    output_file_path=output_file_path,
                    video_codec=probe.video_codec,
                    repair_cfg=repair_cfg,
                    use_repair=True,
                    strict=False,
                    repair_reason=repair_reason,
                )
                ok_repair, stderr_repair = _execute_ffmpeg(repair_cmd)
                if not ok_repair:
                    _safe_remove(output_file_path)
                    print(f"[MODEL] ffmpeg repair fallback error output: {stderr_repair}")
                    raise RuntimeError(
                        f"ffmpeg repair fallback failed: {stderr_repair.strip()}"
                    )

    # 4. Post-flight verification on the output MP4 before app.py uploads it
    out_probe = probe_video(output_file_path)
    if not out_probe.is_healthy:
        _safe_remove(output_file_path)
        raise RuntimeError(
            f"Post-flight verification failed for output MP4: {'; '.join(out_probe.issues)}"
        )

    print(
        f"[MODEL] Optimization complete! Saved to {output_file_path} "
        f"(repaired={used_repair}, codec={out_probe.video_codec}, "
        f"duration={out_probe.duration:.2f}s, fps={out_probe.fps:.2f})"
    )
