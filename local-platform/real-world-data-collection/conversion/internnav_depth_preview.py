"""Independent, display-only RGB depth previews for metric InternNav exports.

Training depth stays uint16 millimetres in videos/. This module only writes
qc/depth_preview/. It never changes its input array, fills training holes, or
modifies an export contract, report, metadata, publication or source recording.
"""
from __future__ import annotations

from copy import deepcopy
import io
import json
import math
from numbers import Integral, Real
from pathlib import Path
import re

import numpy as np
from PIL import Image


PREVIEW_SCHEMA = "internnav-depth-preview/1"
_CAMERA_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}\Z")
_PALETTE = np.array([[37, 65, 181], [23, 173, 209], [46, 205, 130],
                     [245, 214, 66], [220, 55, 49]], dtype=np.uint8)
_PREVIEW_DIRECTORY = Path("qc/depth_preview")


def _depth_array(depth_mm):
    depth = np.asarray(depth_mm)
    if depth.ndim != 2 or depth.dtype.kind != "u" or depth.dtype.itemsize != 2:
        raise ValueError("depth must be a two-dimensional uint16 millimetre array")
    if not all(depth.shape):
        raise ValueError("depth dimensions must be positive")
    return depth


def depth_statistics(depth_mm):
    """Measure unchanged metric pixels; zero is invalid, 65535 remains valid."""
    depth = _depth_array(depth_mm)
    valid = depth[depth != 0]
    count, total = int(valid.size), int(depth.size)
    return {"width": int(depth.shape[1]), "height": int(depth.shape[0]),
            "total_count": total, "valid_count": count, "valid_ratio": count / total,
            "min_mm": int(valid.min()) if count else None,
            "p50_mm": float(np.percentile(valid, 50)) if count else None,
            "p98_mm": float(np.percentile(valid, 98)) if count else None,
            "max_mm": int(valid.max()) if count else None, "empty": count == 0}


def depth_frame_stats(depth_mm):
    """Source/export diagnostic names for callers recording registration loss."""
    value = depth_statistics(depth_mm)
    return {"pixel_count": value["total_count"], "valid_pixel_count": value["valid_count"],
            "valid_ratio": value["valid_ratio"], "min_valid_mm": value["min_mm"],
            "p50_valid_mm": value["p50_mm"], "p98_valid_mm": value["p98_mm"],
            "max_valid_mm": value["max_mm"], "empty": value["empty"]}


def _render_parameters(near_mm, far_mm, max_width):
    for value in (near_mm, far_mm):
        if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
            raise ValueError("preview limits must be finite millimetre values")
    if not 0 <= near_mm < far_mm <= 65535:
        raise ValueError("preview range must satisfy 0 <= near_mm < far_mm <= 65535")
    if isinstance(max_width, bool) or not isinstance(max_width, Integral) or max_width < 1:
        raise ValueError("preview max_width must be a positive integer")
    return float(near_mm), float(far_mm), int(max_width)


def _display_pool(depth, max_width):
    """Min-positive block reduction for display, with a sentinel above uint16."""
    height, width = depth.shape
    block = max(1, math.ceil(width / max_width))
    if block == 1:
        return depth, block
    out_height, out_width = math.ceil(height / block), math.ceil(width / block)
    # uint32 sentinel 65536 prevents the valid depth 65535 from becoming a hole.
    padded = np.full((out_height * block, out_width * block), 65536, dtype=np.uint32)
    values = depth.astype(np.uint32)
    values[values == 0] = 65536
    padded[:height, :width] = values
    pooled = padded.reshape(out_height, block, out_width, block).min(axis=(1, 3))
    pooled[pooled == 65536] = 0
    return pooled.astype(np.uint16), block


def _colorize(depth, near_mm, far_mm):
    valid = depth != 0
    position = np.clip((depth.astype(np.float64) - near_mm) / (far_mm - near_mm), 0, 1)
    stops = np.linspace(0, 1, len(_PALETTE))
    rgb = np.stack([np.rint(np.interp(position, stops, _PALETTE[:, channel]))
                    for channel in range(3)], axis=-1).astype(np.uint8)
    rgb[~valid] = 0
    return rgb


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class DepthPreviewWriter:
    """Add previews to a new auxiliary directory of an existing or new export.

    output_root is the dataset root containing videos/, not the preview folder.
    Existing nonempty preview directories are refused instead of overwritten.
    Frame indices may arrive out of order and are sorted numerically at finish.
    """

    def __init__(self, output_root, near_mm=200, far_mm=5000, max_width=320):
        self.near_mm, self.far_mm, self.max_width = _render_parameters(near_mm, far_mm, max_width)
        self.output_root = Path(output_root).resolve()
        self.preview_root = self.output_root / _PREVIEW_DIRECTORY
        self._frames = {}
        self._finished = None
        self._check_path(self.preview_root)
        if self.preview_root.exists() and (not self.preview_root.is_dir() or any(self.preview_root.iterdir())):
            raise FileExistsError("refusing to overwrite an existing nonempty depth preview directory")
        self.preview_root.mkdir(parents=True, exist_ok=True)

    def _check_path(self, path):
        if not path.resolve().is_relative_to(self.output_root):
            raise ValueError("preview path escapes the export directory")
        current = self.output_root
        for component in path.relative_to(self.output_root).parts:
            current = current / component
            if current.is_symlink():
                raise ValueError("preview output must not follow symbolic links")

    def _write(self, relative, data):
        path = self.preview_root / relative
        self._check_path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive creation also refuses a preexisting file or symlink.
        with path.open("xb") as stream:
            stream.write(data)

    def write_frame(self, camera_name, frame_index, depth_mm, source_stats=None):
        """Write RGB8 preview, returning full-resolution metric frame statistics.

        source_stats optionally records statistics from before registration.
        The argument must be a JSON-compatible object (or None); it is copied.
        No input/output image path is opened except the auxiliary preview path.
        """
        if self._finished is not None:
            raise ValueError("cannot write frames after finish")
        if not isinstance(camera_name, str) or not _CAMERA_NAME.fullmatch(camera_name):
            raise ValueError("invalid camera name")
        if isinstance(frame_index, bool) or not isinstance(frame_index, Integral) or frame_index < 0:
            raise ValueError("frame_index must be a nonnegative integer")
        frame_index = int(frame_index)
        key = (camera_name, frame_index)
        if key in self._frames:
            raise ValueError("duplicate camera and frame index")
        if source_stats is not None and not isinstance(source_stats, dict):
            raise ValueError("source_stats must be a JSON object or None")
        try:
            source_stats = json.loads(_json(source_stats))
        except (TypeError, ValueError) as exc:
            raise ValueError("source_stats must contain finite JSON-compatible values") from exc
        depth = _depth_array(depth_mm)
        statistics = depth_statistics(depth)
        pooled, block = _display_pool(depth, self.max_width)
        rgb = _colorize(pooled, self.near_mm, self.far_mm)
        filename = f"episode_000000_{frame_index}.png"
        feature_name = "observation.images.depth." + camera_name
        relative = Path(feature_name) / filename
        buffer = io.BytesIO()
        Image.fromarray(rgb).save(buffer, format="PNG")
        record = {"camera": camera_name, "frame_index": frame_index, "preview_only": True,
                  "unit": "millimeters", "invalid_value": 0, **statistics,
                  "raw_image": (Path("videos/chunk-000") / feature_name / filename).as_posix(),
                  "rgb_image": (Path("videos/chunk-000") / ("observation.images.rgb." + camera_name)
                                / f"episode_000000_{frame_index}.jpg").as_posix(),
                  "preview_image": (_PREVIEW_DIRECTORY / relative).as_posix(),
                  "preview_width": int(rgb.shape[1]), "preview_height": int(rgb.shape[0]),
                  "pool_block_size": block, "pooling": "min_positive_per_block_preview_only",
                  "source_stats": source_stats}
        self._write(relative, buffer.getvalue())
        self._frames[key] = record
        return deepcopy(record)

    def finish(self):
        """Write manifest, JSONL, README and a self-contained offline viewer."""
        if self._finished is not None:
            return deepcopy(self._finished)
        frames = [value for _, value in sorted(self._frames.items())]
        cameras = []
        for name in sorted({frame["camera"] for frame in frames}):
            subset = [frame for frame in frames if frame["camera"] == name]
            total = sum(frame["total_count"] for frame in subset)
            valid = sum(frame["valid_count"] for frame in subset)
            nonempty = [frame for frame in subset if not frame["empty"]]
            cameras.append({"name": name, "frame_count": len(subset),
                            "first_frame_index": subset[0]["frame_index"],
                            "last_frame_index": subset[-1]["frame_index"],
                            "empty_frame_count": len(subset) - len(nonempty),
                            "total_count": total, "valid_count": valid, "valid_ratio": valid / total,
                            "min_mm": min((frame["min_mm"] for frame in nonempty), default=None),
                            "max_mm": max((frame["max_mm"] for frame in nonempty), default=None)})
        summary = {"schema": PREVIEW_SCHEMA, "preview_only": True, "depth_data_unchanged": True,
                   "unit": "millimeters", "invalid_value": 0,
                   "render": {"near_mm": self.near_mm, "far_mm": self.far_mm,
                              "max_width": self.max_width, "color": "fixed_blue_near_red_far",
                              "palette_rgb": _PALETTE.tolist(), "invalid_rgb": [0, 0, 0],
                              "pooling": "min_positive_per_block_preview_only",
                              "pool_block_size": "ceil(input_width/max_width)",
                              "out_of_range": "valid pixels clamp to the nearest color endpoint"},
                   "frame_count": len(frames), "camera_count": len(cameras), "cameras": cameras,
                   "frames_file": "frames.jsonl", "viewer": "index.html"}
        self._write(Path("frames.jsonl"), ("".join(_json(frame) + "\n" for frame in frames)).encode("utf-8"))
        self._write(Path("README.txt"), self._readme().encode("utf-8"))
        self._write(Path("index.html"), _viewer(summary, frames).encode("utf-8"))
        # The manifest is the last file, marking the completed auxiliary set.
        self._write(Path("manifest.json"), (_json(summary) + "\n").encode("utf-8"))
        self._finished = summary
        return deepcopy(summary)

    def _readme(self):
        return ("Depth preview / 深度显示预览（preview_only）\n"
                "双击 index.html 可离线查看相机、帧、RGB 与彩色深度；无需服务或网络请求。\n"
                "原始训练深度位于 ../../videos/chunk-000/observation.images.depth.<camera>/。\n"
                "原始 PNG 为 16 位无符号整数，单位毫米，0 表示无效；65535 是有效数值。\n"
                "室内深度值相对 65535 满量程较小，普通看图软件中近黑可能是正常显示。\n"
                f"此目录是 RGB8 固定色阶 {self.near_mm:g}–{self.far_mm:g} mm 的显示副本，0 显示黑色。\n"
                "非零有效数值超出显示范围时仅夹到色标端点，不修改原始深度。\n"
                f"显示缩略按 ceil(原宽/{self.max_width}) 大小的方块取最小正深度，帮助查看稀疏点。\n"
                "该聚合仅用于显示，不填补、不覆盖训练数据；预览严禁作为训练深度或定量测量。\n"
                "frames.jsonl 的统计来自聚合前的原始输入像素，source_stats 可记录配准前统计。\n"
                "manifest.json 记录固定色阶、显示聚合方式和相机汇总。\n")


def _viewer(summary, frames):
    # Escape script terminators even if external source_stats contains markup.
    payload = _json({"manifest": summary, "frames": frames}).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    return """<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>深度预览 · 仅供显示</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#eef2f6;color:#172d43;font:14px/1.6 system-ui,sans-serif}main{max-width:1280px;margin:auto;padding:20px}.head{display:flex;justify-content:space-between;gap:16px;align-items:center}h1{font-size:22px;margin:0}p{margin:6px 0}.note{color:#526a7e}.warning{padding:10px 14px;border-radius:10px;background:#fff0cd;color:#634817;margin:12px 0}.controls,.card,.scale{background:white;border:1px solid #d9e1e9;border-radius:12px;padding:12px}.controls{display:flex;gap:12px;flex-wrap:wrap;align-items:center}select,button{font:inherit;border:1px solid #c8d6e3;border-radius:6px;background:white;padding:5px 8px}input[type=range]{flex:1;min-width:160px}.views{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin:14px 0}.card h2{font-size:15px;margin:0 0 8px}.image{background:#10151b;min-height:220px;display:flex;align-items:center;justify-content:center;border-radius:7px;overflow:hidden}.image img{width:100%;max-height:560px;object-fit:contain}.empty{color:#c6d2dd;padding:24px}.stats{font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.scale{max-width:560px;margin:12px auto}.gradient{height:18px;border-radius:5px;background:linear-gradient(90deg,rgb(37,65,181),rgb(23,173,209),rgb(46,205,130),rgb(245,214,66),rgb(220,55,49))}.labels{display:flex;justify-content:space-between}.invalid{display:inline-block;width:12px;height:12px;background:#000;vertical-align:middle}a{color:#176c96}@media(max-width:680px){main{padding:12px}.views{grid-template-columns:1fr}.head{display:block}}
</style>
<main><div class="head"><h1>深度预览</h1><span class="note">RGB8 · 固定色阶 · preview_only</span></div>
<div class="warning">方块取最小正深度仅用于显示稀疏点；此预览不能用于训练或定量测量，原始 16 位毫米深度保持不变。</div>
<div class="controls"><label>相机 <select id="camera"></select></label><button id="prev">上一帧</button><input id="frame" type="range" min="0" value="0"><button id="next">下一帧</button><span id="position"></span></div>
<div class="views"><section class="card"><h2>RGB</h2><div class="image"><img id="rgb" alt="对应RGB帧"><span id="rgb-empty" class="empty" hidden>没有对应 RGB 文件</span></div></section><section class="card"><h2>彩色深度显示预览</h2><div class="image"><img id="depth" alt="彩色深度预览"><span id="depth-empty" class="empty" hidden>没有深度预览</span></div></section></div>
<div class="scale"><div class="gradient"></div><div class="labels"><span id="near"></span><span id="far"></span></div><p><i class="invalid"></i> 黑色：0，无效像素；超出量程的有效值夹到色标两端。</p></div>
<section class="card"><div id="stats" class="stats"></div><p id="source" class="note"></p><a id="raw-link">打开原始 16 位毫米 PNG</a><p class="note">原始图在普通查看器中可能近黑。统计均取显示聚合前的像素；65535 仍为有效毫米值。</p></section></main>
<script id="preview-data" type="application/json">""" + payload + """</script>
<script>
const data=JSON.parse(document.getElementById('preview-data').textContent),$=id=>document.getElementById(id),groups=new Map();
for(const frame of data.frames){if(!groups.has(frame.camera))groups.set(frame.camera,[]);groups.get(frame.camera).push(frame);}
for(const name of groups.keys()){const option=document.createElement('option');option.value=name;option.textContent=name;$('camera').append(option);}
const fmt=value=>value==null?'—':Number(value).toLocaleString('zh-CN',{maximumFractionDigits:1});
const metres=value=>(value/1000).toLocaleString('zh-CN',{maximumFractionDigits:3});
$('near').textContent='近 '+metres(data.manifest.render.near_mm)+' m';$('far').textContent='远 '+metres(data.manifest.render.far_mm)+' m';
function showImage(id,url){const img=$(id),empty=$(id+'-empty');img.hidden=false;empty.hidden=true;img.onerror=()=>{img.hidden=true;empty.hidden=false;};img.src=url;}
function render(){const rows=groups.get($('camera').value)||[];if(!rows.length){$('stats').textContent='没有可预览的帧';$('rgb').hidden=$('depth').hidden=true;$('prev').disabled=$('next').disabled=$('frame').disabled=true;return;}const index=Math.min(Number($('frame').value),rows.length-1),f=rows[index];$('frame').max=rows.length-1;$('frame').value=index;$('prev').disabled=index===0;$('next').disabled=index===rows.length-1;$('position').textContent='帧 '+f.frame_index+' · '+(index+1)+' / '+rows.length;showImage('rgb','../../'+f.rgb_image);showImage('depth',f.preview_image.slice('qc/depth_preview/'.length));$('raw-link').href='../../'+f.raw_image;$('stats').textContent=(f.empty?'全零深度 · ':'')+'有效像素 '+fmt(f.valid_count)+' / '+fmt(f.total_count)+'（'+(f.valid_ratio*100).toFixed(3)+'%） · min '+fmt(f.min_mm)+' · P50 '+fmt(f.p50_mm)+' · P98 '+fmt(f.p98_mm)+' · max '+fmt(f.max_mm)+' mm · 原尺寸 '+f.width+'×'+f.height+' · 显示方块 '+f.pool_block_size+'×'+f.pool_block_size;$('source').textContent=f.source_stats?'配准前源统计：'+JSON.stringify(f.source_stats):'未附带配准前源统计';}
$('camera').onchange=()=>{$('frame').value=0;render();};$('frame').oninput=render;$('prev').onclick=()=>{$('frame').value=Number($('frame').value)-1;render();};$('next').onclick=()=>{$('frame').value=Number($('frame').value)+1;render();};render();
</script></html>"""
