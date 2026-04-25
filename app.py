# app.py
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import streamlit as st


# --------------------- helpers ---------------------

def ffmpeg_exists(bin_name: str) -> bool:
    return shutil.which(bin_name) is not None

def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

def parse_pos_float(s: str) -> Optional[float]:
    try:
        v = float(s.strip())
        return v if v > 0 and math.isfinite(v) else None
    except Exception:
        return None


# --------------------- probing ---------------------

def get_duration_seconds(path: str) -> float:
    # Try container duration
    p = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path
    ])
    d = parse_pos_float(p.stdout)
    if d:
        return d

    # Fall back to first audio stream duration
    p = run([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path
    ])
    d = parse_pos_float(p.stdout)
    if d:
        return d

    raise RuntimeError(f"Unable to determine media duration.\n{p.stderr}")


# --------------------- sizing ---------------------

def kbps_for_cap(
    duration_s: float,
    max_size_mb: float,
    safety: float = 0.98,
    overhead: float = 0.02,
    min_kbps: int = 80,
    max_kbps: int = 256,
) -> int:
    """
    Compute target CBR bitrate (kbps) to fit within max_size_mb.
    """
    if duration_s <= 0:
        return 128

    max_bytes = max_size_mb * 1024 * 1024
    usable = max_bytes * safety * (1 - overhead)
    kbps = int((usable * 8) / duration_s / 1000)
    return max(min_kbps, min(max_kbps, kbps))


# --------------------- encoding ---------------------

def build_ffmpeg_cmd(
    in_path: str,
    out_path: str,
    *,
    kbps: int,
    mono: bool = True,
    samplerate: int = 44100,
    loudnorm: bool = True,
    loglevel: str = "error",
) -> list[str]:
    af = []
    if loudnorm:
        af.append("loudnorm=I=-16:LRA=11:TP=-1.5")
    af.extend(["highpass=f=80", "lowpass=f=14000"])

    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", loglevel, "-y",
        "-i", in_path,
        "-map", "a:0?", "-vn", "-sn", "-dn",
        "-map_metadata", "-1",
        "-c:a", "libmp3lame",
        "-b:a", f"{kbps}k",
        "-ar", str(samplerate),
        "-ac", "1" if mono else "2",
        "-af", ",".join(af),
        "-f", "mp3", out_path
    ]

def file_mb(path: str) -> float:
    return os.path.getsize(path) / (1024 * 1024)

def encode_with_retries(
    in_path: str,
    out_path: str,
    max_size_mb: float,
    start_kbps: int,
    mono: bool,
    samplerate: int,
    loudnorm: bool,
    min_kbps: int,
    max_attempts: int = 4,
):
    kbps = start_kbps
    history = []

    for attempt in range(1, max_attempts + 1):
        cmd = build_ffmpeg_cmd(
            in_path,
            out_path,
            kbps=kbps,
            mono=mono,
            samplerate=samplerate,
            loudnorm=loudnorm
        )
        p = run(cmd)

        if p.returncode != 0:
            raise RuntimeError(f"ffmpeg failed on attempt {attempt} at {kbps} kbps.\n{p.stderr}")

        size = file_mb(out_path)
        history.append((attempt, kbps, size))

        if size <= max_size_mb + 0.25:
            return kbps, history

        ratio = size / max_size_mb
        next_kbps = max(min_kbps, int(kbps / (ratio * 1.07)))

        if next_kbps >= kbps:
            next_kbps = max(min_kbps, kbps - 16)

        if next_kbps == kbps:
            return kbps, history

        kbps = next_kbps

    return kbps, history


# --------------------- UI ---------------------

st.set_page_config(page_title="Audio/Video to MP3 Converter", page_icon="🎵", layout="centered")
st.title("🎵 Audio/Video to MP3 Converter")
st.write("Upload any audio or video file and convert it to MP3 with a size cap.")

if not ffmpeg_exists("ffmpeg") or not ffmpeg_exists("ffprobe"):
    st.error("FFmpeg/FFprobe not found in PATH. Please install them first.")
    st.stop()

uploaded_file = st.file_uploader(
    "Upload media file",
    type=[
        "mp3", "wav", "m4a", "aac", "flac", "ogg",
        "mp4", "mkv", "mov", "avi", "webm"
    ]
)

col1, col2 = st.columns(2)
with col1:
    max_size_mb = st.number_input("Max output size (MB)", min_value=1.0, value=190.0, step=1.0)
    min_kbps = st.number_input("Minimum bitrate (kbps)", min_value=32, value=80, step=8)
    samplerate = st.selectbox("Sample rate", [32000, 44100, 48000], index=1)

with col2:
    max_kbps = st.number_input("Maximum bitrate (kbps)", min_value=64, value=256, step=8)
    stereo = st.checkbox("Keep stereo", value=False)
    loudnorm = st.checkbox("Use loudness normalization", value=True)

no_retry = st.checkbox("Disable retry adjustment", value=False)

if uploaded_file is not None:
    st.info(f"Uploaded: {uploaded_file.name}")

    if st.button("Convert to MP3", type="primary"):
        with st.spinner("Converting..."):
            try:
                with tempfile.TemporaryDirectory() as tmpdir:
                    input_path = os.path.join(tmpdir, uploaded_file.name)
                    input_suffix = Path(uploaded_file.name).suffix or ".bin"
                    output_name = Path(uploaded_file.name).stem + ".mp3"
                    output_path = os.path.join(tmpdir, output_name)

                    with open(input_path, "wb") as f:
                        f.write(uploaded_file.read())

                    duration = get_duration_seconds(input_path)
                    st.write(f"**Duration:** {duration:.2f} seconds")

                    target_kbps = kbps_for_cap(
                        duration,
                        max_size_mb,
                        min_kbps=int(min_kbps),
                        max_kbps=int(max_kbps),
                    )
                    st.write(f"**Initial target bitrate:** {target_kbps} kbps")

                    if no_retry:
                        cmd = build_ffmpeg_cmd(
                            input_path,
                            output_path,
                            kbps=target_kbps,
                            mono=not stereo,
                            samplerate=int(samplerate),
                            loudnorm=loudnorm,
                        )
                        p = run(cmd)
                        if p.returncode != 0:
                            raise RuntimeError(p.stderr)

                        final_size = file_mb(output_path)
                        final_kbps = target_kbps
                        history = [(1, final_kbps, final_size)]
                    else:
                        final_kbps, history = encode_with_retries(
                            input_path,
                            output_path,
                            max_size_mb=max_size_mb,
                            start_kbps=target_kbps,
                            mono=not stereo,
                            samplerate=int(samplerate),
                            loudnorm=loudnorm,
                            min_kbps=int(min_kbps),
                        )
                        final_size = file_mb(output_path)

                    st.success("Conversion completed.")

                    st.subheader("Conversion log")
                    for attempt, kbps, size in history:
                        st.write(f"Attempt {attempt}: **{kbps} kbps** → **{size:.2f} MB**")

                    st.subheader("Final result")
                    st.write(f"**Final bitrate:** {final_kbps} kbps")
                    st.write(f"**Final size:** {final_size:.2f} MB")

                    with open(output_path, "rb") as f:
                        mp3_bytes = f.read()

                    st.download_button(
                        label="Download MP3",
                        data=mp3_bytes,
                        file_name=output_name,
                        mime="audio/mpeg"
                    )

            except Exception as e:
                st.error(str(e))