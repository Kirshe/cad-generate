"""Short-lived, bounded subprocesses with a scrubbed environment and private work directory."""

import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

FILES = {"model.py", "model.step", "model.stl", "model.glb", "section_xy.dxf", "report.json"}


class WorkerError(ValueError):
    pass


def run_worker(request: dict, inputs: dict[str, bytes] | None = None, *, timeout=60):
    with tempfile.TemporaryDirectory(prefix="cad-worker-") as temporary:
        root = Path(temporary)
        output = root / "output"
        output.mkdir()
        for name, content in (inputs or {}).items():
            if name not in FILES:
                raise ValueError("Unexpected worker input file")
            (output / name).write_bytes(content)
        request_path = root / "request.json"
        request_path.write_text(json.dumps(request, allow_nan=False))
        environment = {
            "PATH": os.defpath,
            "HOME": temporary,
            "XDG_CACHE_HOME": str(root / "cache"),
            "TMPDIR": temporary,
            "LANG": "C.UTF-8",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        }
        # No API keys, cloud credentials, PYTHONPATH or parent environment reach native tools.
        with (root / "worker.log").open("w+b") as log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-m",
                    "cad_generate.geometry.worker",
                    str(request_path),
                    str(output),
                ],
                cwd=root,
                env=environment,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise WorkerError(f"Native worker exceeded {timeout}s time limit") from exc
            if process.returncode != 0:
                log.seek(0, 2)
                length = log.tell()
                log.seek(max(0, length - 4000))
                raise WorkerError(
                    f"Native worker exited {process.returncode}: "
                    + log.read().decode(errors="replace")
                )
        result = {}
        for path in output.iterdir():
            if path.name not in FILES or path.is_symlink() or path.stat().st_size > 64 * 1024**2:
                raise WorkerError("Unexpected or oversized native output")
            result[path.name] = path.read_bytes()
        if "report.json" not in result:
            raise WorkerError("Native worker did not produce its report")
        return result
