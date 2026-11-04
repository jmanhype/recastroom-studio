# SPDX-License-Identifier: MIT
"""The only families advertised by the original SA-M3 native-effects gate."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .native_effect import PixelRegion


class NativeEffectFamily(BaseModel):
    """Immutable metadata and argument-vector preset for one native family."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Literal[1]
    family: Literal["whole_frame_look", "regional_matte", "source_composite"]
    preset_id: str = Field(min_length=1, max_length=96)
    ffmpeg_filter: str = Field(min_length=1, max_length=512)
    region: PixelRegion
    outside_region_tolerance: int = Field(ge=0, le=2)
    audio_policy: Literal["source_stream_copy_if_present"]

    def ffmpeg_arguments(
        self, source: Path, destination: Path, start: int, end: int
    ) -> tuple[str, ...]:
        """Build the fixed local FFmpeg argument vector; never assemble a shell string."""
        if not isinstance(source, Path) or not isinstance(destination, Path):
            raise TypeError("native FFmpeg paths must be Path objects")
        if (not isinstance(start, int) or isinstance(start, bool) or start < 0
                or not isinstance(end, int) or end <= start):
            raise ValueError("native FFmpeg frame bounds are invalid")
        return (
            "-nostdin", "-loglevel", "error", "-y", "-i", str(source),
            "-vf", (
                f"select='between(n\\,{start}\\,{end - 1})'[selected];"
                f"[selected]{self.ffmpeg_filter},setpts=PTS-STARTPTS"
            ),
            "-map", "0:v:0", "-map", "0:a:0?", "-frames:v", str(end - start),
            "-fps_mode", "passthrough", "-c:v", "ffv1", "-level", "3", "-g", "1",
            "-pix_fmt", "yuv420p", "-c:a", "copy", "-f", "nut", str(destination),
        )


_WHOLE = PixelRegion(x=0, y=0, width=320, height=180)
_REGION = PixelRegion(x=32, y=32, width=64, height=64)
_FAMILIES = (
    NativeEffectFamily(schema_version=1, family="whole_frame_look", preset_id="warm_film",
                       ffmpeg_filter="eq=contrast=1.04:saturation=1.08,hue=h=8:s=1.05",
                       region=_WHOLE, outside_region_tolerance=0,
                       audio_policy="source_stream_copy_if_present"),
    NativeEffectFamily(schema_version=1, family="regional_matte", preset_id="sa_m3_fixed_matte_v1",
                       ffmpeg_filter="drawbox=x=32:y=32:w=64:h=64:color=gray@1:t=fill",
                       region=_REGION, outside_region_tolerance=0,
                       audio_policy="source_stream_copy_if_present"),
    NativeEffectFamily(schema_version=1, family="source_composite", preset_id="sa_m3_source_blend_v1",
                       ffmpeg_filter="split[base][layer];[layer]eq=contrast=1.18:saturation=1.12[layer];"
                                     "[base][layer]blend=all_mode=overlay:all_opacity=0.35",
                       region=_WHOLE, outside_region_tolerance=0,
                       audio_policy="source_stream_copy_if_present"),
)


def advertised_native_effect_families() -> tuple[NativeEffectFamily, ...]:
    """Return exactly the three SA-M3 families, in stable advertised order."""
    return _FAMILIES
