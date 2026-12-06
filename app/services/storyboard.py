"""Opt-in, local-only evidence canvases with measured per-scene narration timing."""
import hashlib
import json
import math
import os
import re
import subprocess
import wave
from pathlib import Path

from PIL import Image

from app.utils import file_security, utils


def tokens(text):
    return re.findall(r"[^\W_]+", text.lower(), flags=re.UNICODE)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def validate_plan(params, script):
    scenes = params.evidence_storyboard
    if (not scenes or len(scenes) > 7 or any(not isinstance(s, str) or not tokens(s) for s in scenes)
            or tokens(" ".join(scenes)) != tokens(script)):
        raise ValueError("Evidence scenes must cover the exact script once in order")
    if params.video_source != "local" or len(params.video_materials or []) != len(scenes):
        raise ValueError("Evidence scenes require one local image per narration segment")
    return scenes


def resolve_materials(params):
    validate_plan(params, params.video_script)
    root = utils.storage_dir("local_videos", create=True)
    paths = []
    for material in params.video_materials:
        if material.provider != "local":
            raise ValueError("Evidence materials must be local")
        filename = file_security.resolve_path_within_directory(root, material.url)
        with Image.open(filename) as image:
            if image.size != (1080, 1920) or image.format != "PNG":
                raise ValueError("Evidence canvas must be an intact 1080x1920 PNG")
            image.verify()
        paths.append(filename)
    return paths


def run_ffmpeg(args):
    result = subprocess.run([utils.get_ffmpeg_binary(), "-hide_banner", "-loglevel", "error", "-y", *args],
                            capture_output=True, text=True, timeout=300, check=False)
    if result.returncode:
        raise RuntimeError("Evidence media processing failed: " + result.stderr[-1500:])


def generate_audio(task_id, params, script):
    from app.services import voice
    scenes = validate_plan(params, script)
    name = voice.parse_voice_name(params.voice_name)
    if params.custom_audio_file or not voice.is_voicebox_voice(name):
        raise ValueError("Evidence narration requires the existing local Voicebox voice")
    resolve_materials(params)  # Fail before inference if layout or local paths are invalid.
    root = Path(utils.task_dir(task_id))
    maker = voice.ensure_legacy_submaker_fields(voice.SubMaker())
    maker.subs, maker.offset = [], []
    sample_rate = 24000
    samples = 0
    pcm = []
    timing = []
    for index, text in enumerate(scenes):
        speech = root / f"scene-{index + 1:02d}.mp3"
        part = voice.tts(text=text, voice_name=name, voice_rate=params.voice_rate, voice_file=str(speech))
        if part is None:
            raise RuntimeError(f"Local evidence narration failed at scene {index + 1}")
        decoded = root / f"scene-{index + 1:02d}.wav"
        run_ffmpeg(["-i", str(speech), "-ac", "1", "-ar", str(sample_rate), "-c:a", "pcm_s16le", str(decoded)])
        with wave.open(str(decoded), "rb") as audio:
            count = audio.getnframes()
            if audio.getframerate() != sample_rate or audio.getnchannels() != 1 or audio.getsampwidth() != 2 or count < sample_rate // 5:
                raise ValueError("Invalid evidence scene PCM audio")
            pcm.append(audio.readframes(count))
        # Caption estimates stay within their scene; scene changes use actual PCM counts.
        part = voice.populate_legacy_submaker_with_full_text(part, text, count / sample_rate)
        offset = round(samples * 10000000 / sample_rate)
        maker.subs.extend(part.subs)
        maker.offset.extend((a + offset, b + offset) for a, b in part.offset)
        timing.append({"narration": text, "startSample": samples, "endSample": samples + count})
        samples += count
    output = root / "audio.wav"
    temporary = root / "audio.partial.wav"
    with wave.open(str(temporary), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        audio.writeframes(b"".join(pcm))
    os.replace(temporary, output)
    evidence = {"schemaVersion": 1, "sampleRate": sample_rate, "totalSamples": samples,
                "audioSha256": digest(output), "scenes": timing, "timingSource": "measured_per_scene_pcm"}
    (root / "storyboard-audio.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    return str(output), samples / sample_rate, maker


def validated_timing(params, audio_file, timing):
    scenes = validate_plan(params, params.video_script)
    with wave.open(str(audio_file), "rb") as audio:
        rate, total = audio.getframerate(), audio.getnframes()
    if (timing.get("sampleRate") != rate or timing.get("totalSamples") != total
            or timing.get("audioSha256") != digest(audio_file) or len(timing.get("scenes", [])) != len(scenes)):
        raise ValueError("Stale evidence audio timing")
    cursor = 0
    for text, row in zip(scenes, timing["scenes"]):
        start, end = row.get("startSample"), row.get("endSample")
        if (type(start) is not int or type(end) is not int or start != cursor or end <= start or end > total
                or row.get("narration") != text):
            raise ValueError("Invalid evidence scene boundaries or narration binding")
        cursor = end
    if cursor != total or rate <= 0:
        raise ValueError("Incomplete evidence audio coverage")
    return rate, total


def validate_subtitles(filename, script, duration):
    if not filename or not Path(filename).is_file():
        raise ValueError("Evidence video requires exact subtitles")
    previous = 0.0
    text = []
    blocks = re.split(r"\n\s*\n", Path(filename).read_text(encoding="utf-8-sig").strip())
    for block in blocks:
        lines = block.splitlines()
        match = re.fullmatch(r"(\d{2}):(\d{2}):(\d{2}),(\d{3}) --> (\d{2}):(\d{2}):(\d{2}),(\d{3})", lines[1] if len(lines) >= 3 else "")
        if not match:
            raise ValueError("Invalid evidence subtitle timing")
        values = list(map(int, match.groups()))
        if any(values[i] >= 60 for i in [1, 2, 5, 6]):
            raise ValueError("Invalid evidence subtitle clock")
        start = values[0] * 3600 + values[1] * 60 + values[2] + values[3] / 1000
        end = values[4] * 3600 + values[5] * 60 + values[6] + values[7] / 1000
        if start < previous - .001 or end <= start or end > duration + .05:
            raise ValueError("Evidence subtitles overlap or exceed audio")
        previous = end
        text.extend(lines[2:])
    if tokens(" ".join(text)) != tokens(script):
        raise ValueError("Evidence subtitle text differs from script")


def combine(task_id, params, images, audio_file, subtitle_path, output):
    from app.services import video
    root = Path(utils.task_dir(task_id))
    timing = json.loads((root / "storyboard-audio.json").read_text(encoding="utf-8"))
    rate, total = validated_timing(params, audio_file, timing)
    if images != resolve_materials(params):
        raise ValueError("Evidence image order changed")
    duration = total / rate
    validate_subtitles(subtitle_path, params.video_script, duration)
    clips, boundaries = [], []
    last_frame = 0
    for index, (image, scene) in enumerate(zip(images, timing["scenes"])):
        end_frame = math.ceil(total * 30 / rate) if index == len(images) - 1 else round(scene["endSample"] * 30 / rate)
        count = end_frame - last_frame
        if count < 1:
            raise ValueError("Evidence scene is shorter than one video frame")
        clip = str(root / f"evidence-scene-{index + 1:02d}.mp4")
        run_ffmpeg(["-loop", "1", "-framerate", "30", "-i", image, "-frames:v", str(count),
                    "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-threads", "2", "-pix_fmt", "yuv420p", clip])
        clips.append(clip)
        boundaries.append({**scene, "startFrame": last_frame, "endFrame": end_frame, "imageSha256": digest(image)})
        last_frame = end_frame
    video.concat_video_clips_with_ffmpeg(clips, output, params.n_threads, str(root), max_duration=duration)
    (root / "storyboard-timeline.json").write_text(json.dumps({"fps": 30, "audioSha256": digest(audio_file),
        "durationSeconds": duration, "scenes": boundaries, "looped": False, "canvasPreserved": True}, indent=2), encoding="utf-8")
