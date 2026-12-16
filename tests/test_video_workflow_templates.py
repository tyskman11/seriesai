"""The bundled ComfyUI video workflows must stay consistent with what the shot queue submits."""
import json
from pathlib import Path

import pytest

from seriesai.backends.comfyui import ComfyUIWorkflowBackend

WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"
# Everything shot_queue + render_shot put into a shot specification.
SPEC = {
    "prompt": "A scene", "negative_prompt": "blur", "image_filename": "start.png", "frame_count": 97,
    "fps": 24, "seed": 5, "output_prefix": "seriesai/shot_0001_5", "width": 768, "height": 448,
    "steps": 8, "cfg": 1,
}


def _resolved(name):
    backend = object.__new__(ComfyUIWorkflowBackend)
    template = json.loads((WORKFLOWS / name).read_text(encoding="utf-8"))
    return template, backend._replace(template, SPEC)


def test_two_stage_template_resolves_every_placeholder():
    template, workflow = _resolved("video_ltx2_3_i2v_two_stage_api.json")
    assert template["_exclusive_image_to_video"] is True
    assert "${" not in json.dumps(workflow)
    assert not any(key.startswith("_") for key in workflow)


def test_two_stage_template_has_exactly_one_video_output_and_no_image_output():
    # render_shot takes the first output with files, so a SaveImage node could win over the mp4.
    _, workflow = _resolved("video_ltx2_3_i2v_two_stage_api.json")
    outputs = [node["class_type"] for node in workflow.values() if node["class_type"].startswith("Save") or node["class_type"].startswith("Preview")]
    assert outputs == ["SaveVideo"]


def test_two_stage_template_links_point_to_existing_nodes():
    _, workflow = _resolved("video_ltx2_3_i2v_two_stage_api.json")
    for node_id, node in workflow.items():
        for name, value in node["inputs"].items():
            if isinstance(value, list):
                assert str(value[0]) in workflow, f"node {node_id}.{name} links to missing node {value[0]}"


def test_two_stage_template_has_valid_ltx_geometry():
    # LTX needs multiples of 32 in each stage; stage 2 is the x2 latent upscale of stage 1.
    _, workflow = _resolved("video_ltx2_3_i2v_two_stage_api.json")
    stage1 = next(node for node in workflow.values() if node["class_type"] == "EmptyLTXVLatentVideo")["inputs"]
    final = next(node for node in workflow.values() if node["class_type"] == "ImageScale")["inputs"]
    assert stage1["width"] % 32 == 0 and stage1["height"] % 32 == 0
    assert (final["width"], final["height"]) == (stage1["width"] * 2, stage1["height"] * 2)
    # Distilled sampling: single forward pass per step.
    guiders = [node["inputs"]["cfg"] for node in workflow.values() if node["class_type"] == "CFGGuider"]
    assert guiders == [1, 1]
