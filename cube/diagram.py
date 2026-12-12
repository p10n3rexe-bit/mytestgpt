"""Render declared coordinates without evaluating model-supplied expressions."""

import json
from functools import lru_cache
from html import escape
from math import cos, hypot, radians
from pathlib import Path as FilePath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Coordinate = Annotated[float, Field(ge=-1_000_000, le=1_000_000, allow_inf_nan=False)]


@lru_cache(maxsize=2)
def basemap_outline(name):
    filename = {"belarus": "belarus.json", "world": "world.json"}[name]
    data = json.loads(FilePath(__file__).with_name("map_data").joinpath(filename).read_text())
    polygons = [data["coordinates"]] if data["type"] == "Polygon" else data["coordinates"]
    return tuple(tuple(tuple(point) for point in ring) for polygon in polygons for ring in polygon)


def belarus_outline():
    return basemap_outline("belarus")


def split_world_segment(a, b):
    if abs(b.x - a.x) <= 180:
        return [((a.x, a.y), (b.x, b.y))]
    boundary = 180 if a.x > b.x else -180
    span = b.x + 2 * boundary - a.x
    latitude = a.y + (b.y - a.y) * ((boundary - a.x) / span) if span else a.y
    return [((a.x, a.y), (boundary, latitude)), ((-boundary, latitude), (b.x, b.y))]


class Point(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    x: Coordinate
    y: Coordinate
    label: str = Field(default="", max_length=32)


class Path(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    points: list[Point] = Field(min_length=2, max_length=300)
    closed: bool = False


class Diagram(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str = Field(min_length=1, max_length=120)
    axes: bool = True
    paths: list[Path] = Field(min_length=1, max_length=12)
    mode: Literal["cartesian", "geographic", "technical"] = "cartesian"
    unit: Literal["mm", "cm", "m"] | None = None
    basemap: Literal["belarus", "world"] | None = None

    @model_validator(mode="after")
    def check_coordinates(self):
        points = [point for path in self.paths for point in path.points]
        if self.basemap and self.mode != "geographic":
            raise ValueError("Подложка доступна только в географическом режиме")
        if self.basemap == "belarus" and any(not (21 <= p.x <= 34 and 50 <= p.y <= 58) for p in points):
            raise ValueError("Подложка Беларуси доступна для географических точек региона")
        if self.mode == "geographic":
            if self.unit or any(abs(p.x) > 180 or abs(p.y) > 85 for p in points):
                raise ValueError("Широта должна быть от −85° до 85°, долгота от −180° до 180°")
            if self.basemap == "world":
                if any(path.closed and any(abs(a.x - b.x) > 180 for a, b in self.segments(path))
                       for path in self.paths):
                    raise ValueError("Замкнутый контур через антимеридиан нужно разбить на части")
            elif max(p.x for p in points) - min(p.x for p in points) > 180:
                raise ValueError("Для маршрута через антимеридиан выберите подложку мира")
        elif (self.mode == "technical") != bool(self.unit):
            raise ValueError("Укажите единицу измерения для технической схемы")
        if self.mode == "technical" and sum(len(path.points) for path in self.paths) > 24:
            raise ValueError("Для размерной схемы допускается до 24 вершин")
        return self

    def segment_text(self, a, b):
        unit = {"mm": "мм", "cm": "см", "m": "м"}[self.unit]
        return f"{hypot(b.x - a.x, b.y - a.y):.5g} {unit}"

    @staticmethod
    def segments(path):
        return zip(path.points, path.points[1:] + (path.points[:1] if path.closed else []))


    def coordinates(self):
        def point_text(point):
            label = f"{point.label} " if point.label else ""
            if self.mode == "geographic":
                return f"{label}({point.y:g}° шир., {point.x:g}° долг.)"
            return f"{label}({point.x:g}, {point.y:g})"

        paths = [" → ".join(map(point_text, path.points)) + (" → начало" if path.closed else "")
                 for path in self.paths]
        if self.mode == "technical":
            paths += ["Длины: " + "; ".join(self.segment_text(a, b) for a, b in self.segments(path))
                      for path in self.paths]
        return self.title + "\n" + "\n".join(paths)

    def svg(self):
        points = [point for path in self.paths for point in path.points]
        outline = basemap_outline(self.basemap) if self.basemap else ()
        region = [(point.x, point.y) for point in points]
        region.extend(pair for ring in outline for pair in ring)
        ys = [y for _, y in region]
        is_map = self.mode == "geographic"
        world = self.basemap == "world"
        longitude_scale = cos(radians((min(ys) + max(ys)) / 2)) if is_map and not world else 1.0
        xs = [x * longitude_scale for x, _ in region]
        show_axes = self.axes and not is_map
        if show_axes:
            xs.append(0)
            ys.append(0)
        left, right, bottom, top = min(xs), max(xs), min(ys), max(ys)
        if world:
            left, right, bottom, top = -180, 180, -90, 90
        width, height, margin = 960, 440, 35 if world else 58
        dx, dy = right - left, top - bottom
        scale = min((width - 2 * margin) / max(dx, 1e-12),
                    (height - 2 * margin) / max(dy, 1e-12))

        def project(x, y):
            return (width / 2 + (x * longitude_scale - (left + right) / 2) * scale,
                    height / 2 - (y - (bottom + top) / 2) * scale)

        svg = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
               f'role="img" aria-label="{escape(self.title)}">']
        if outline:
            rings = []
            for ring in outline:
                positions = [project(x, y) for x, y in ring]
                rings.append("M " + " L ".join(f"{x:.2f} {y:.2f}" for x, y in positions) + " Z")
            svg.append(f'<path d="{" ".join(rings)}" fill="#dbece3" fill-rule="evenodd" '
                       'stroke="#588274" stroke-width="1.5"/>')
        if show_axes:
            x, y = project(0, 0)
            svg.append(f'<path d="M 28 {y:.2f} H {width - 28} M {x:.2f} 20 V {height - 20}" '
                       'stroke="#81999c" fill="none"/>')
            svg.append(f'<text x="{width - 23}" y="{y - 8:.2f}">x</text>'
                       f'<text x="{x + 8:.2f}" y="20">y</text>'
                       f'<text x="{x + 8:.2f}" y="{y + 17:.2f}">0</text>')
            # Label extremal coordinates rather than guessing a tick interval.
            for axis, values in (("x", {left, right}), ("y", {bottom, top})):
                for value in sorted(values - {0}):
                    px, py = project(value, 0) if axis == "x" else project(0, value)
                    svg.append(f'<text x="{px + 6:.2f}" y="{py + 17:.2f}">{value:.5g}</text>')
        colors = ("#09676c", "#a24a17", "#3f559d", "#8c356d")
        for index, path in enumerate(self.paths):
            color = colors[index % len(colors)]
            coordinates = [project(point.x, point.y) for point in path.points]
            vertices = " ".join(f"{x:.2f},{y:.2f}" for x, y in coordinates)
            tag = "polygon" if path.closed else "polyline"
            if world and not path.closed:
                segments = [f"M {x1:.2f} {y1:.2f} L {x2:.2f} {y2:.2f}"
                            for a, b in self.segments(path)
                            for start, end in split_world_segment(a, b)
                            for (x1, y1), (x2, y2) in [(project(*start), project(*end))]]
                svg.append(f'<path d="{" ".join(segments)}" stroke="{color}" stroke-width="2.5" fill="none"/>')
            else:
                svg.append(f'<{tag} points="{vertices}" stroke="{color}" stroke-width="2.5" fill="none"/>')
            if self.mode == "technical":
                for a, b in self.segments(path):
                    x, y = project((a.x + b.x) / 2, (a.y + b.y) / 2)
                    svg.append(f'<text x="{x:.2f}" y="{y - 8:.2f}" text-anchor="middle" '
                               'paint-order="stroke" stroke="#f4fafb" stroke-width="4">'
                               f'{self.segment_text(a, b)}</text>')
            for (x, y), point in zip(coordinates, path.points):
                if point.label:
                    anchor = "end" if x > width * 0.75 else "start"
                    label_x = x - 8 if anchor == "end" else x + 8
                    svg.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="3" fill="{color}"/>'
                               f'<text x="{label_x:.2f}" y="{y - 7:.2f}" text-anchor="{anchor}">'
                               f'{escape(point.label)}</text>')
        caption = escape(self.title)
        if is_map:
            caption += " · Равнопромежуточная схема по заданным координатам"
            svg.append('<text x="905" y="35" text-anchor="middle">↑ С</text>')
            if outline:
                caption += " · Суша: Natural Earth 1:110 млн" if world else " · Границы: Natural Earth 1:50 млн"
        if self.mode == "technical":
            caption += " · Размеры по заданным координатам"
        return f'<figure>{"".join(svg)}</svg><figcaption>{caption}</figcaption></figure>'
