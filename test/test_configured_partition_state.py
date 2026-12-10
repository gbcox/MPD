#!/usr/bin/env python3
"""Integration test: pass the path to a built MPD executable as argv[1]."""
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import wave

MPD = os.path.abspath(sys.argv.pop(1))


class PartitionStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mpd-partition-test-")
        self.dir = pathlib.Path(self.tmp.name)
        self.sock = self.dir / "socket"
        self.proc = None

    def tearDown(self):
        self.stop()
        self.tmp.cleanup()

    def config(self, partitions, state="state"):
        path = self.dir / "mpd.conf"
        text = f'bind_to_address "{self.sock}"\nlog_file "{self.dir / "log"}"\n'
        if state:
            text += f'state_file "{self.dir / state}"\nstate_file_interval "1"\n'
        for name in ("main", "holiday"):
            text += f'audio_output {{\n type "null"\n name "{name}"\n}}\n'
        for name, output in partitions:
            text += f'partition {{\n name "{name}"\n'
            if output:
                text += f' output "{output}"\n'
            text += '}\n'
        path.write_text(text)
        return path

    def start(self, config):
        self.proc = subprocess.Popen([MPD, "--no-daemon", str(config)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(200):
            if self.proc.poll() is not None:
                self.fail("MPD exited: " + self.proc.stderr.read().decode())
            try:
                client = socket.socket(socket.AF_UNIX)
                client.connect(str(self.sock))
                f = client.makefile("rwb", buffering=0)
                self.addCleanup(client.close)
                self.addCleanup(f.close)
                self.assertTrue(f.readline().startswith(b"OK MPD"))
                return client, f
            except (FileNotFoundError, ConnectionRefusedError):
                client.close()
                time.sleep(.025)
        self.fail("MPD did not start")

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            self.proc.wait(timeout=10)
            self.proc.stderr.close()
            self.proc = None

    def command(self, f, command):
        f.write((command + "\n").encode())
        result = []
        while True:
            line = f.readline().decode().rstrip()
            if line == "OK":
                return "\n".join(result)
            if line.startswith("ACK") or not line:
                self.fail(f"{command}: {line}")
            result.append(line)

    def test_restart_and_deletion(self):
        conf = self.config([("yuletide", "holiday")])
        (self.dir / "state").write_text(
            "state: stop\nrandom: 0\nrepeat: 1\nplaylist_begin\nplaylist_end\n")
        client, f = self.start(conf)
        self.assertIn("repeat: 1", self.command(f, "status"))
        self.assertIn("outputname: main", self.command(f, "outputs"))
        self.assertIn("outputname: holiday\nplugin: null\noutputenabled: 0", self.command(f, "outputs"))
        self.command(f, "repeat 1")
        has_http = "handler: http://" in self.command(f, "urlhandlers")
        if has_http:
            self.command(f, 'add "http://127.0.0.1:9/default"')
        self.command(f, "partition yuletide")
        self.assertIn("outputname: holiday\nplugin: null\noutputenabled: 1", self.command(f, "outputs"))
        self.command(f, "random 1")
        if has_http:
            self.command(f, 'add "http://127.0.0.1:9/holiday"')
        for _ in range(120):
            if (self.dir / "yuletidestate").exists():
                break
            time.sleep(.025)
        self.assertTrue((self.dir / "yuletidestate").exists(), "periodic save did not run")
        f.close(); client.close(); self.stop()
        self.assertTrue((self.dir / "state").exists())
        self.assertTrue((self.dir / "yuletidestate").exists())
        self.assertNotIn("partition", (self.dir / "state").read_text())
        client, f = self.start(conf)
        self.assertIn("repeat: 1", self.command(f, "status"))
        if has_http:
            self.assertIn("http://127.0.0.1:9/default", self.command(f, "playlistinfo"))
            self.assertNotIn("holiday", self.command(f, "playlistinfo"))
        self.command(f, "partition yuletide")
        self.assertIn("random: 1", self.command(f, "status"))
        if has_http:
            self.assertIn("http://127.0.0.1:9/holiday", self.command(f, "playlistinfo"))
            self.assertNotIn("default", self.command(f, "playlistinfo"))
        self.command(f, "partition default")
        self.command(f, 'moveoutput "holiday"')
        self.command(f, "delpartition yuletide")
        f.close(); client.close(); self.stop()
        self.assertTrue((self.dir / "yuletidestate").exists())
        client, f = self.start(conf)
        self.command(f, "partition yuletide")
        self.assertIn("random: 1", self.command(f, "status"))
        f.close(); client.close(); self.stop()
        conf = self.config([])
        client, f = self.start(conf)
        f.close(); client.close(); self.stop()
        self.assertTrue((self.dir / "yuletidestate").exists())

    def test_playback_and_paused_restore(self):
        conf = self.config([("yuletide", "holiday")])
        track = self.dir / "seek-test.wav"
        with wave.open(str(track), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(8000)
            audio.writeframes(b"\0\0" * (8000 * 90))

        def status(f):
            return {key: value.lstrip() for line in self.command(f, "status").splitlines()
                    for key, _, value in [line.partition(":")]}

        def wait_for(f, state, minimum, decoder_ready=False):
            for _ in range(100):
                current = status(f)
                if (current.get("state") == state
                        and float(current.get("elapsed", 0)) >= minimum
                        and (not decoder_ready or "audio" in current)):
                    return current
                time.sleep(.05)
            self.fail(f"player did not reach {state} at {minimum}: {current}")

        client, f = self.start(conf)
        self.assertIn("suffix: wav", self.command(f, "decoders"),
                      "MPD build needs a WAV decoder for the playback test")
        self.command(f, "partition yuletide")
        self.command(f, f'add "{track}"')
        self.command(f, "play")
        # PLAY can be reported before the decoder has published seekability.
        # The audio format appears only after decoder startup has completed.
        wait_for(f, "play", 0, decoder_ready=True)
        self.command(f, "seekcur 20")
        before = wait_for(f, "play", 19)
        self.assertIn(str(track), self.command(f, "currentsong"))
        f.close()
        client.close()
        self.stop()
        saved = (self.dir / "yuletidestate").read_text()
        self.assertIn("state: play\n", saved)
        client, f = self.start(conf)
        self.command(f, "partition yuletide")
        after = wait_for(f, "play", 19, decoder_ready=True)
        self.assertIn(str(track), self.command(f, "currentsong"))
        self.assertAlmostEqual(float(after["elapsed"]), float(before["elapsed"]), delta=5)
        print(f"playing restore: {before['elapsed']}s -> {after['elapsed']}s")

        self.command(f, "seekcur 40")
        wait_for(f, "play", 39)
        self.command(f, "pause 1")
        before = wait_for(f, "pause", 39)
        f.close()
        client.close()
        self.stop()
        saved = (self.dir / "yuletidestate").read_text()
        self.assertIn("state: pause\n", saved)
        client, f = self.start(conf)
        self.command(f, "partition yuletide")
        after = wait_for(f, "pause", 39)
        self.assertIn(str(track), self.command(f, "currentsong"))
        self.assertAlmostEqual(float(after["elapsed"]), float(before["elapsed"]), delta=3)
        print(f"paused restore: {before['elapsed']}s -> {after['elapsed']}s")
        f.close()
        client.close()

    def test_config_errors(self):
        for partitions, state, message in [
            ([("one", "missing")], "state", "Unknown output"),
            ([("one", "holiday"), ("two", "holiday")], "state", "more than one partition"),
            ([("bad/name", None)], "state", "Invalid partition name"),
            ([("yuletide", None)], "yuletidestate", "collides"),
        ]:
            conf = self.config(partitions, state)
            p = subprocess.run([MPD, "--no-daemon", "--stderr", str(conf)],
                               capture_output=True, text=True, timeout=10)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn(message, p.stderr)

    def test_state_disabled(self):
        conf = self.config([("yuletide", "holiday")], None)
        client, f = self.start(conf)
        self.command(f, "partition yuletide")
        self.assertIn("outputname: holiday\nplugin: null\noutputenabled: 1", self.command(f, "outputs"))
        f.close(); client.close(); self.stop()
        self.assertFalse((self.dir / "yuletidestate").exists())


if __name__ == "__main__":
    unittest.main()
