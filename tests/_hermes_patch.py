import subprocess
from pathlib import Path


def apply_patch_once(target: Path, patch_path: Path, applied_marker: str) -> bool:
    source = target.read_text(encoding="utf-8")
    if applied_marker in source:
        return False

    result = subprocess.run(
        ["patch", "--forward", "--batch", "--fuzz=0", "-p1", "-i", str(patch_path)],
        cwd=target.parents[2],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"{patch_path.name} did not apply cleanly: {result.stdout}\n{result.stderr}"
    assert applied_marker in target.read_text(encoding="utf-8"), f"{patch_path.name} did not leave its expected marker"
    return True
