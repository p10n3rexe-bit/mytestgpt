"""Render declared coordinates without evaluating model-supplied expressions."""

from html import escape
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

Coordinate = Annotated[float, Field(ge=-1_000_000, le=1_000_000, allow_inf_nan=False)]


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

    def coordinates(self):
        def point_text(point):
            label = f"{point.label} " if point.label else ""
            return f"{label}({point.x:g}, {point.y:g})"

        paths = [" → ".join(map(point_text, path.points)) + (" → начало" if path.closed else "")
                 for path in self.paths]
        return self.title + "\n" + "\n".join(paths)

    def svg(self):
        points = [point for path in self.paths for point in path.points]
        xs, ys = [point.x for point in points], [point.y for point in points]
        if self.axes:
            xs.append(0)
            ys.append(0)
        left, right, bottom, top = min(xs), max(xs), min(ys), max(ys)
        width, height, margin = 960, 440, 58
        dx, dy = right - left, top - bottom
        scale = min((width - 2 * margin) / max(dx, 1e-12),
                    (height - 2 * margin) / max(dy, 1e-12))

        def project(x, y):
            return width / 2 + (x - (left + right) / 2) * scale, height / 2 - (y - (bottom + top) / 2) * scale

        svg = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
               f'role="img" aria-label="{escape(self.title)}">']
        if self.axes:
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
            svg.append(f'<{tag} points="{vertices}" stroke="{color}" stroke-width="2.5" fill="none"/>')
            for (x, y), point in zip(coordinates, path.points):
                if point.label:
                    anchor = "end" if x > width * 0.75 else "start"
                    label_x = x - 8 if anchor == "end" else x + 8
                    svg.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="3" fill="{color}"/>'
                               f'<text x="{label_x:.2f}" y="{y - 7:.2f}" text-anchor="{anchor}">'
                               f'{escape(point.label)}</text>')
        return f'<figure>{"".join(svg)}</svg><figcaption>{escape(self.title)}</figcaption></figure>'
