"""Prepare a user-selected draft for an ordinary, owned Android replay."""

import hashlib
from pathlib import Path
from zipfile import ZipFile

from agent.skills.script_generation_jobs import _validated_script
from agent.skills.script_schema import visual_templates

MANUAL_REPLAY_RECORD = "manual_script_replay"


def prepare_draft(archive_path, asset_root, script_hash, parameters):
    with ZipFile(archive_path) as archive:
        script, actual_hash = _validated_script(archive.read("script.json"))
        if actual_hash != script_hash or script.platform != "android":
            raise ValueError("draft script binding mismatch")
        script.bind_parameters(parameters)
        assets = {}
        for template in visual_templates(script):
            name = Path(template.png_path).as_posix()
            if name not in assets:
                with archive.open(name) as image:
                    assets[name] = image.read(32 * 1024 * 1024 + 1)
            data = assets[name]
            if not 0 < len(data) <= 32 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != template.sha256:
                raise ValueError("invalid visual template in script draft")
    if not assets:
        return script, None
    asset_root.mkdir(parents=True, exist_ok=False)
    for name, data in assets.items():
        path = (asset_root / name).resolve()
        path.relative_to(asset_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return script, str(asset_root)
