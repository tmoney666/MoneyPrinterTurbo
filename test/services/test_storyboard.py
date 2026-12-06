import copy
import json
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from PIL import Image

from app.services import storyboard as sb


class TestEvidenceStoryboard(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.params = SimpleNamespace(evidence_storyboard=["First scene.", "Second scene?"], video_script="First scene. Second scene?",
                                      video_source="local", video_materials=[1, 2], voice_name="voicebox:test", voice_rate=1,
                                      custom_audio_file=None)
        self.audio = self.root / "audio.wav"
        with wave.open(str(self.audio), "wb") as f:
            f.setnchannels(1); f.setsampwidth(2); f.setframerate(24000); f.writeframes(b"\x00\x00" * 48000)
        self.timing = {"sampleRate":24000,"totalSamples":48000,"audioSha256":sb.digest(self.audio),
                       "scenes":[{"narration":"First scene.","startSample":0,"endSample":12000},
                                 {"narration":"Second scene?","startSample":12000,"endSample":48000}]}

    def test_rejects_script_omissions_and_reordered_scenes(self):
        self.assertEqual(sb.validate_plan(self.params, self.params.video_script), self.params.evidence_storyboard)
        for scenes in [["First scene."], ["Second scene?", "First scene."], ["", "First scene. Second scene?"]]:
            self.params.evidence_storyboard = scenes
            with self.assertRaises(ValueError): sb.validate_plan(self.params, self.params.video_script)

    def test_measured_boundaries_bind_exact_audio_text_and_coverage(self):
        self.assertEqual(sb.validated_timing(self.params,self.audio,self.timing),(24000,48000))
        for field,value in [("startSample",12001),("endSample",float("nan")),("endSample",47999),("narration","Changed")]:
            wrong=copy.deepcopy(self.timing); wrong["scenes"][1][field]=value
            with self.assertRaises(ValueError): sb.validated_timing(self.params,self.audio,wrong)
        wrong=copy.deepcopy(self.timing);wrong["audioSha256"]="stale"
        with self.assertRaises(ValueError):sb.validated_timing(self.params,self.audio,wrong)

    def test_subtitle_text_timing_and_bounds_fail_closed(self):
        srt=self.root/"subtitle.srt"
        valid="1\n00:00:00,000 --> 00:00:00,500\nFirst scene.\n\n2\n00:00:00,500 --> 00:00:02,000\nSecond scene?\n"
        srt.write_text(valid);sb.validate_subtitles(str(srt),self.params.video_script,2)
        for bad in [valid.replace("00:00:00,500\nFirst","00:00:00,000\nFirst"),valid.replace("00:00:00,500 -->","00:00:00,400 -->"),valid.replace("00:00:02,000","00:00:03,000"),valid.replace("Second scene?","Changed."),valid.replace("00:00:00,000","NaN")]:
            srt.write_text(bad)
            with self.assertRaises(ValueError):sb.validate_subtitles(str(srt),self.params.video_script,2)

    def test_failed_local_scene_never_creates_combined_audio_or_timing(self):
        from app.services import voice
        with patch.object(sb.utils,"task_dir",return_value=str(self.root)),patch.object(sb,"resolve_materials"),patch.object(voice,"is_voicebox_voice",return_value=True),patch.object(voice,"tts",return_value=None):
            with self.assertRaisesRegex(RuntimeError,"scene 1"):sb.generate_audio("test",self.params,self.params.video_script)
        self.assertFalse((self.root/"storyboard-audio.json").exists())

    def test_custom_or_nonlocal_voice_is_rejected_before_inference(self):
        from app.services import voice
        with patch.object(voice,"is_voicebox_voice",return_value=False),patch.object(voice,"tts") as tts:
            with self.assertRaisesRegex(ValueError,"local Voicebox"):sb.generate_audio("test",self.params,self.params.video_script)
            tts.assert_not_called()

    def test_successful_audio_concatenates_measured_scene_samples(self):
        from app.services import voice
        def decode(args):
            count = 12000 if "scene-01" in args[-1] else 36000
            with wave.open(args[-1], "wb") as f:
                f.setnchannels(1);f.setsampwidth(2);f.setframerate(24000);f.writeframes(b"\x01\x00"*count)
        with patch.object(sb.utils,"task_dir",return_value=str(self.root)),patch.object(sb,"resolve_materials"),patch.object(voice,"is_voicebox_voice",return_value=True),patch.object(voice,"tts",side_effect=lambda **_: voice.ensure_legacy_submaker_fields(voice.SubMaker())),patch.object(sb,"run_ffmpeg",side_effect=decode):
            audio,duration,maker=sb.generate_audio("test",self.params,self.params.video_script)
        self.assertEqual(duration,2)
        timing=json.loads((self.root/"storyboard-audio.json").read_text())
        self.assertEqual(sb.validated_timing(self.params,audio,timing),(24000,48000))
        self.assertEqual(timing["scenes"][1]["startSample"],12000)
        self.assertEqual(maker.offset[-1][1],20000000)

    def test_material_paths_and_canvas_dimensions_are_checked(self):
        Image.new("RGB",(1080,1920)).save(self.root/"one.png")
        Image.new("RGB",(100,100)).save(self.root/"small.png")
        self.params.video_materials=[SimpleNamespace(provider="local",url="one.png"),SimpleNamespace(provider="local",url="one.png")]
        with patch.object(sb.utils,"storage_dir",return_value=str(self.root)):
            self.assertEqual(len(sb.resolve_materials(self.params)),2)
            for invalid in ["small.png","../outside.png"]:
                self.params.video_materials[1].url=invalid
                with self.assertRaises(ValueError):sb.resolve_materials(self.params)

    def test_combine_uses_each_canvas_once_with_measured_boundaries(self):
        from app.services import video
        images=[]
        for name in ["one.png","two.png"]:
            file=self.root/name;Image.new("RGB",(1080,1920)).save(file);images.append(str(file))
        (self.root/"storyboard-audio.json").write_text(json.dumps(self.timing))
        srt=self.root/"subtitle.srt";srt.write_text("1\n00:00:00,000 --> 00:00:00,500\nFirst scene.\n\n2\n00:00:00,500 --> 00:00:02,000\nSecond scene?\n")
        self.params.n_threads=2
        with patch.object(sb.utils,"task_dir",return_value=str(self.root)),patch.object(sb,"resolve_materials",return_value=images),patch.object(sb,"run_ffmpeg") as encode,patch.object(video,"concat_video_clips_with_ffmpeg") as concatenate:
            sb.combine("test",self.params,images,str(self.audio),str(srt),str(self.root/"combined.mp4"))
        self.assertEqual(encode.call_count,2)
        self.assertEqual([call.args[0][call.args[0].index("-frames:v")+1] for call in encode.call_args_list],["15","45"])
        self.assertEqual(len(concatenate.call_args.args[0]),2)
        timing=json.loads((self.root/"storyboard-timeline.json").read_text())
        self.assertFalse(timing["looped"])
        self.assertEqual(timing["scenes"][-1]["endFrame"],60)
