"""MusicService: prepares audio files in a temp folder on the Windows host."""

import json
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import NamedTuple

COMFYUI_URL = "http://localhost:8188"
SVC_URL = "http://localhost:7862"
COMFYUI_ROOT = Path("/mnt/c/Users/qweas/OneDrive/Documents/projects/ai-image/ComfyUI")
COMFYUI_INPUT = COMFYUI_ROOT / "input"
COMFYUI_OUTPUT = COMFYUI_ROOT / "output"
WORKFLOW_TEMPLATE = Path(__file__).parent / "workflows" / "music-voice-split.json"
MERGE_WORKFLOW_TEMPLATE = Path(__file__).parent / "workflows" / "merge-audio.json"


class SplitResult(NamedTuple):
    vocal_path: str       # full Windows-host path of the saved vocal track
    instrument_path: str  # full Windows-host path of the saved instrument track


class MergeResult(NamedTuple):
    merged_path: str  # full Windows-host path of the merged audio (final.flac)


class MusicService:
    def __init__(self) -> None:
        if not Path("/mnt/c").is_dir():
            raise RuntimeError("Windows drive is not mounted at /mnt/c (WSL required)")
        self._win_temp_root = Path(f"/mnt/c/Users/{self._windows_username()}/AppData/Local/Temp")

    @staticmethod
    def _windows_username() -> str:
        try:
            out = subprocess.run(
                ["cmd.exe", "/c", "echo", "%USERNAME%"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            name = out.stdout.strip()
            if name and "%" not in name:
                return name
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
        users_dir = Path("/mnt/c/Users")
        for p in users_dir.iterdir():
            if p.is_dir() and p.name not in {"Public", "All Users", "Default", "Default User"}:
                return p.name
        raise RuntimeError("Could not determine Windows username")

    @staticmethod
    def to_windows_path(posix_path: str) -> str:
        """Convert a /mnt/c/... path to a Windows host path like C:\\..."""
        parts = posix_path.split("/")
        drive = parts[2].upper()
        return f"{drive}:\\" + "\\".join(parts[3:])

    @staticmethod
    def to_wsl_path(win_path: str) -> str:
        """Convert a Windows host path like C:\\... to a /mnt/c/... path."""
        drive = win_path[0].lower()
        rest = win_path[2:].replace("\\", "/")
        return f"/mnt/{drive}{rest}"

    def _resolve_input(self, input_audio_path: str) -> Path:
        """Accept either a Windows host path or a WSL path, return the WSL Path."""
        if ":\\" in input_audio_path:
            path = Path(self.to_wsl_path(input_audio_path))
        else:
            path = Path(input_audio_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Input audio file not found: {input_audio_path}")
        return path

    def prepare(self, input_audio_path: str) -> str:
        """Create a temp folder (named after the input file, without extension)
        on the Windows host and copy the input audio file into it.

        Returns the full temp folder path as seen from the Windows host.
        """
        src = Path(input_audio_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Input audio file not found: {src}")

        temp_dir = self._win_temp_root / src.stem
        temp_dir.mkdir(parents=True, exist_ok=True)

        copied = temp_dir / src.name
        shutil.copy2(src, copied)

        print(f"Temp folder (WSL path):   {temp_dir}")
        print(f"Copied file (WSL path):   {copied}")
        print(f"Temp folder (Windows):    {self.to_windows_path(str(temp_dir))}")
        return self.to_windows_path(str(temp_dir))

    def delete(self, input_audio_path: str) -> bool:
        """Remove the temp folder (named after the file, without extension)
        on the Windows host created by prepare(). Returns True if deleted."""
        src = self._resolve_input(input_audio_path)
        temp_dir = self._win_temp_root / src.stem
        if temp_dir.is_dir():
            shutil.rmtree(temp_dir)
            print(f"Deleted temp folder:      {self.to_windows_path(str(temp_dir))}")
            return True
        print(f"Temp folder not found:    {self.to_windows_path(str(temp_dir))}")
        return False

    @staticmethod
    def _queue_prompt(workflow: dict) -> dict:
        """POST the workflow to ComfyUI, raising with the API's error body on failure."""
        payload = json.dumps({"prompt": workflow}).encode("utf-8")
        req = urllib.request.Request(
            f"{COMFYUI_URL}/prompt",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            return json.loads(urllib.request.urlopen(req, timeout=30).read())
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            raise RuntimeError(f"ComfyUI rejected the prompt (HTTP {e.code}): {body}") from None

    def split_vocal_music(self, input_audio_path: str) -> SplitResult:
        """Run the ComfyUI voice-split workflow on input_audio_path.

        The LoadAudio node receives the absolute Windows-host path of the input.
        save_vocal / save_instrument use <input without extension> + _vocal /
        _instrument as filename_prefix, so outputs land next to the input file.

        Returns a SplitResult with the real output file paths (Windows host form).
        """
        src = self._resolve_input(input_audio_path)
        stem = src.stem

        # ComfyUI only loads audio from its input dir and only saves inside its
        # output dir, so stage the input file in ComfyUI's input folder and use
        # relative filename prefixes; outputs are moved back next to the input.
        COMFYUI_INPUT.mkdir(parents=True, exist_ok=True)
        staged = COMFYUI_INPUT / src.name
        shutil.copy2(src, staged)

        # Load the workflow template and patch its nodes
        workflow = json.loads(WORKFLOW_TEMPLATE.read_text(encoding="utf-8"))
        for node in workflow.values():
            class_type = node.get("class_type")
            if class_type == "LoadAudio":
                node["inputs"]["audio"] = staged.name
            elif class_type == "SaveAudio":
                title = node.get("_meta", {}).get("title", "")
                if title == "save_vocal":
                    node["inputs"]["filename_prefix"] = f"{stem}_vocal"
                elif title == "save_instrument":
                    node["inputs"]["filename_prefix"] = f"{stem}_instrument"

        # Remember what already exists so we can detect the freshly saved files
        before = set(src.parent.iterdir())

        # Queue the prompt on ComfyUI
        resp = self._queue_prompt(workflow)
        prompt_id = resp["prompt_id"]
        print(f"Queued prompt on ComfyUI: {prompt_id}")

        # Poll history until the prompt finishes
        deadline = time.time() + 600
        while time.time() < deadline:
            history = json.loads(
                urllib.request.urlopen(f"{COMFYUI_URL}/history/{prompt_id}", timeout=10).read()
            )
            if prompt_id in history:
                entry = history[prompt_id]
                status = entry.get("status", {})
                if status.get("status_str") == "error":
                    raise RuntimeError(f"ComfyUI execution failed: {status}")
                break
            time.sleep(2)
        else:
            raise TimeoutError(f"ComfyUI prompt {prompt_id} did not finish within 600s")
        print("ComfyUI execution finished")

        # Locate the real saved files in ComfyUI's output folder, move them
        # next to the input file, and return their Windows-host paths.
        def find_output(suffix: str) -> str:
            candidates = [
                p for p in COMFYUI_OUTPUT.rglob(f"{stem}_{suffix}*")
                if p.is_file() and p.suffix.lower() in {".flac", ".wav", ".mp3", ".ogg"}
            ]
            if not candidates:
                raise FileNotFoundError(
                    f"No {suffix} output found under {COMFYUI_OUTPUT} (expected {stem}_{suffix}*)"
                )
            newest = max(candidates, key=lambda p: p.stat().st_mtime)
            dest = src.parent / newest.name
            shutil.move(str(newest), dest)
            return self.to_windows_path(str(dest))

        result = SplitResult(
            vocal_path=find_output("vocal"),
            instrument_path=find_output("instrument"),
        )
        staged.unlink(missing_ok=True)
        return result

    def merge_audio(self, vocal_audio_path: str, instrument_audio_path: str) -> MergeResult:
        """Run the ComfyUI merge-audio workflow on a vocal and an instrument track.

        'Load Vocal' receives vocal_audio_path, 'Load Instrument' receives
        instrument_audio_path. The merged result is saved as final.flac next to
        the input files' parent folder.

        Returns a MergeResult with the real output file path (Windows host form).
        """
        vocal = self._resolve_input(vocal_audio_path)
        instrument = self._resolve_input(instrument_audio_path)
        dest_dir = vocal.parent

        # Stage both inputs inside ComfyUI's input dir (LoadAudio restriction)
        COMFYUI_INPUT.mkdir(parents=True, exist_ok=True)
        staged_vocal = COMFYUI_INPUT / vocal.name
        staged_instrument = COMFYUI_INPUT / instrument.name
        shutil.copy2(vocal, staged_vocal)
        shutil.copy2(instrument, staged_instrument)

        # Load the workflow template and patch its nodes
        workflow = json.loads(MERGE_WORKFLOW_TEMPLATE.read_text(encoding="utf-8"))
        for node in workflow.values():
            class_type = node.get("class_type")
            title = node.get("_meta", {}).get("title", "")
            if class_type == "LoadAudio" and title == "Load Vocal":
                node["inputs"]["audio"] = staged_vocal.name
            elif class_type == "LoadAudio" and title == "Load Instrument":
                node["inputs"]["audio"] = staged_instrument.name
            elif class_type == "SaveAudioAdvanced" and title == "save_audio":
                node["inputs"]["filename_prefix"] = "final"
                node["inputs"]["format"] = "flac"

        resp = self._queue_prompt(workflow)
        prompt_id = resp["prompt_id"]
        print(f"Queued prompt on ComfyUI: {prompt_id}")

        # Poll history until the prompt finishes
        entry = None
        deadline = time.time() + 600
        while time.time() < deadline:
            history = json.loads(
                urllib.request.urlopen(f"{COMFYUI_URL}/history/{prompt_id}", timeout=10).read()
            )
            if prompt_id in history:
                entry = history[prompt_id]
                status = entry.get("status", {})
                if status.get("status_str") == "error":
                    raise RuntimeError(f"ComfyUI execution failed: {status}")
                break
            time.sleep(2)
        else:
            raise TimeoutError(f"ComfyUI prompt {prompt_id} did not finish within 600s")
        print("ComfyUI execution finished")

        # Read the saved file straight from the history outputs metadata
        # (authoritative; avoids DrvFs caching issues when scanning /mnt/c)
        saved = [
            COMFYUI_OUTPUT / out.get("subfolder", "") / out["filename"]
            for node_out in entry.get("outputs", {}).values()
            for out in node_out.get("audio", [])
            if out.get("filename", "").lower().endswith(".flac")
        ]
        if not saved:
            raise FileNotFoundError(f"No merged flac output reported by ComfyUI for {prompt_id}")
        newest = max(saved, key=lambda p: p.stat().st_mtime)
        dest = dest_dir / "final.flac"
        shutil.move(str(newest), dest)

        staged_vocal.unlink(missing_ok=True)
        staged_instrument.unlink(missing_ok=True)
        return MergeResult(merged_path=self.to_windows_path(str(dest)))

    def clone_voice(self, vocal_audio_path: str) -> str:
        """Call the SVC voice-clone service (/svc_clone) on vocal_audio_path.

        Sends the WSL path of the vocal audio file to the service and returns
        the cloned output path (output_audio_filepath) reported by the service.
        """
        src = self._resolve_input(vocal_audio_path)
        payload = json.dumps({"input_audio_filepath": str(src)}).encode("utf-8")
        req = urllib.request.Request(
            f"{SVC_URL}/svc_clone",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            body = urllib.request.urlopen(req, timeout=600).read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", "replace")
            raise RuntimeError(f"svc_clone failed (HTTP {e.code}): {err}") from None
        print(f"svc_clone response: {body}")
        output_path = json.loads(body).get("output_audio_filepath")
        if not output_path:
            raise RuntimeError(f"svc_clone returned no output_audio_filepath: {body}")
        return output_path

    def cover_music(self, audio_filepath: str) -> str:
        """Full cover pipeline: prepare -> split -> clone vocal -> merge.

        1. prepare(): create the temp folder on the Windows host and copy the input there
        2. split_vocal_music(): split the temp copy into vocal / instrument
        3. clone_voice(): clone the vocal track via the SVC service
        4. merge_audio(): merge the cloned vocal back with the instrument
        5. copy the merged result to data/raw named after the original input
        6. delete(): remove the temp folder and the original input file once
           everything succeeded

        Returns the Windows-host path of the final file in data/raw.
        """
        src = self._resolve_input(audio_filepath)

        # 1. temp folder on the host + copy of the input into it
        self.prepare(str(src))
        temp_copy = self._win_temp_root / src.stem / src.name

        # 2. split vocals/instrument inside the temp folder
        split = self.split_vocal_music(str(temp_copy))

        # 3. voice-clone the vocal track
        cloned_vocal = self.clone_voice(split.vocal_path)

        # 4. merge cloned vocal + instrument -> final.flac in the temp folder
        merged = self.merge_audio(cloned_vocal, split.instrument_path)

        # 5. copy the final music to data/raw with the original input name
        raw_dir = Path(__file__).parent / "data" / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        merged_wsl = Path(self.to_wsl_path(merged.merged_path))
        dest = raw_dir / f"{src.stem}{merged_wsl.suffix}"
        shutil.copy2(merged_wsl, dest)
        print(f"Saved cover to:         {self.to_windows_path(str(dest))}")

        # 6. clean up the temp folder and the original input file
        self.delete(str(src))
        src.unlink(missing_ok=True)
        print(f"Deleted input file:       {self.to_windows_path(str(src))}")
        return self.to_windows_path(str(dest))


if __name__ == "__main__":
    svc = MusicService()
    input_dir = Path(__file__).parent / "data" / "input"
    for audio_path in sorted(input_dir.glob("*.mp3")):
        final = svc.cover_music(str(audio_path))
        print("\nCover result:")
        print(f"  final: {final}")
