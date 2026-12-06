"""Unit tests for the MMAudio ("Lägg till ljud") helpers and worker wiring (no GPU, no torch, no downloads).

  python3 notebooks/test_kino_mmaudio.py
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kino_mmaudio as mm  # noqa: E402
import kino_worker as kw  # noqa: E402

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None


class Windows(unittest.TestCase):
    def test_short_clip_is_one_window(self):
        self.assertEqual(mm.plan_windows(8), [(0.0, 8.0)])
        self.assertEqual(mm.plan_windows(3.2), [(0.0, 3.2)])
        self.assertEqual(mm.plan_windows(8.9), [(0.0, 8.9)])

    def test_long_clip_windows_overlap_and_cover(self):
        for total in (9.5, 16, 20, 33, 60):
            w = mm.plan_windows(total)
            self.assertGreater(len(w), 1)
            self.assertEqual(w[0][0], 0.0)
            end = 0.0
            for (s, n), (s2, _) in zip(w, w[1:]):
                self.assertLessEqual(n, mm.WINDOW + 1.0 + 1e-6, (total, w))
                self.assertAlmostEqual(s + n - s2, mm.OVERLAP, delta=0.01, msg=(total, w))  # neighbours overlap by 0.5 s
            last_s, last_n = w[-1]
            self.assertAlmostEqual(last_s + last_n, total, delta=0.01)
            self.assertGreater(last_n, 3.0, "no tiny sliver at the end")

    def test_seconds_rules(self):
        self.assertEqual(mm.clamp_seconds(None, 12.5), 12.5)            # a video decides
        self.assertEqual(mm.clamp_seconds(5, 12.5), 5.0)                # but you can ask for less
        self.assertEqual(mm.clamp_seconds(None, 300), 60.0)             # cap
        self.assertEqual(mm.clamp_seconds(20, None, has_video=False), 20.0)
        self.assertEqual(mm.clamp_seconds(None, None, has_video=False), 8.0)  # text only default = 8 s
        self.assertEqual(mm.clamp_seconds(0.2, None, has_video=False), 1.0)

    @unittest.skipIf(np is None, "numpy missing")
    def test_crossfade_is_equal_power_and_right_length(self):
        sr = 1000
        w = mm.plan_windows(20)
        rng = np.random.default_rng(1)
        chunks = [rng.standard_normal(int(n * sr)).astype(np.float32) * 0.1 for _, n in w]
        out = mm.crossfade_chunks(chunks, [s for s, _ in w], sr, 20)
        self.assertEqual(len(out), 20 * sr)
        self.assertTrue(np.isfinite(out).all())
        # level stays about the same across a seam (uncorrelated noise + equal-power fades)
        seam = int(w[1][0] * sr)
        a = float(np.sqrt(np.mean(out[seam - 2000:seam - 1000] ** 2)))
        b = float(np.sqrt(np.mean(out[seam:seam + int(0.5 * sr)] ** 2)))
        self.assertLess(abs(a - b) / a, 0.25, (a, b))

    @unittest.skipIf(np is None, "numpy missing")
    def test_crossfade_single_window_is_untouched(self):
        x = np.linspace(-0.5, 0.5, 800, dtype=np.float32)
        out = mm.crossfade_chunks([x], [0.0], 100, 8)
        self.assertTrue(np.allclose(out, x))


class Precision(unittest.TestCase):
    def test_dtype_order(self):
        self.assertEqual(mm.pick_dtypes((7, 5)), ["fp16", "fp32"])   # T4
        self.assertEqual(mm.pick_dtypes((8, 0)), ["bf16", "fp32"])   # A100
        self.assertEqual(mm.pick_dtypes((6, 0)), ["fp32"])           # P100: no fast fp16 → fp32 (fits: ~4 GB model)
        self.assertEqual(mm.pick_dtypes(None, cuda=False), ["fp32"])

    def test_bad_audio_detection(self):
        self.assertTrue(mm.audio_is_bad(float("nan"), False))
        self.assertTrue(mm.audio_is_bad(0.0, True))
        self.assertFalse(mm.audio_is_bad(0.3, True))

    def test_fits(self):
        self.assertTrue(mm.fits(15360, 60)[0])
        self.assertFalse(mm.fits(4096, 60)[0])
        self.assertFalse(mm.fits(15360, 10)[0])
        self.assertTrue(mm.fits(15360, 10, installed=True)[0])
        self.assertFalse(mm.fits(0, 100)[0])

    def test_pins_and_defaults(self):
        self.assertEqual(mm.VARIANT, "large_44k_v2")
        self.assertIn("torch==2.5.1", mm.PIP_PACKAGES)
        self.assertEqual(len(mm.MMAUDIO_COMMIT), 40)
        self.assertEqual(mm.DEFAULT_NEGATIVE, "music, speech, singing")
        self.assertEqual(len(mm.WEIGHTS), 3)
        for rel, url, md5, size in mm.WEIGHTS:
            self.assertTrue(url.startswith("https://") and len(md5) == 32 and size > 1e8, rel)
        self.assertEqual(mm.clean_prompt("  concert \n crowd\tcheering  "), "concert crowd cheering")


class Commands(unittest.TestCase):
    def test_cut_and_flac_commands_work(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            src = d / "v.mp4"
            subprocess.check_call(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=720x1280:d=6:r=30",
                                   "-pix_fmt", "yuv420p", str(src)])
            cut = d / "w.mp4"
            subprocess.check_call(mm.cut_cmd(src, cut, 2.0, 3.0), timeout=60)
            self.assertAlmostEqual(mm._probe(cut), 3.0, delta=0.15)
            size = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                                            "-of", "csv=p=0", str(cut)], text=True).strip()
            self.assertEqual(size, "216,384", "scaled to 384 px on the short side")
            wav = d / "a.wav"
            subprocess.check_call(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=1", "-ar", "44100", str(wav)])
            fl = d / "a.flac"
            subprocess.check_call(mm.to_flac_cmd(wav, fl), timeout=30)
            self.assertAlmostEqual(mm._probe(fl), 1.0, delta=0.1)

    def test_md5_file(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "x"
            f.write_bytes(b"abc")
            self.assertEqual(mm.md5_file(f), "900150983cd24fb0d6963f7d28e17f72")


class WorkerWiring(unittest.TestCase):
    def setUp(self):
        kw._SUPPORTS_CACHE.clear()

    def tearDown(self):
        kw._SUPPORTS_CACHE.clear()

    def test_advertised_only_when_it_fits(self):
        with mock.patch.dict(os.environ, {"KINO_WORKER_MOCK": "1"}):
            self.assertIn("mmaudio", kw.supports_list())
        kw._SUPPORTS_CACHE.clear()
        with mock.patch.dict(os.environ, {"KINO_WORKER_MOCK": "", "KINO_MMAUDIO": "0"}):
            self.assertNotIn("mmaudio", kw.supports_list())
        kw._SUPPORTS_CACHE.clear()
        with mock.patch.dict(os.environ, {"KINO_WORKER_MOCK": ""}), mock.patch.object(mm, "gpu_vram_mb", return_value=4096):
            self.assertFalse(kw.mmaudio_wanted())

    def test_supports_stay_within_the_servers_16_entry_cap(self):
        with mock.patch.dict(os.environ, {"KINO_WORKER_MOCK": "1"}):
            self.assertLessEqual(len(kw.supports_list()), 16)

    def test_mock_job_returns_flac_and_label(self):
        with tempfile.TemporaryDirectory() as d:
            out = kw.mock_sound({"options": {"seconds": 2}}, Path(d))
            self.assertEqual(out.suffix, ".flac")
            self.assertAlmostEqual(mm._probe(out), 2.0, delta=0.15)
        self.assertIn("MMAudio", kw.engine_label({"kind": "audio", "engine": "mmaudio"}))

    def test_real_sound_passes_options(self):
        calls = {}

        def fake_run(video, work, **kw_):
            calls.update(video=video, **kw_)
            return Path(work) / "x.flac"

        with mock.patch.object(mm, "run", fake_run):
            out = kw.real_sound({"options": {"prompt": "rain", "negative": "", "seconds": 7.5, "seed": 3}}, None, Path("/tmp/w"))
        self.assertEqual(out.name, "x.flac")
        self.assertEqual((calls["video"], calls["prompt"], calls["negative"], calls["seconds"], calls["seed"]), (None, "rain", "", 7.5, 3))
        self.assertIn("mmaudio", kw.READY)
        kw.READY.discard("mmaudio")


if __name__ == "__main__":
    unittest.main()
