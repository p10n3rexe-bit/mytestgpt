"""Orthographic views of explicitly supplied wireframes."""

from html import escape
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .diagram import Coordinate


class Vertex(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    x: Coordinate
    y: Coordinate
    z: Coordinate


class Edge(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    start: int = Field(ge=0)
    end: int = Field(ge=0)


class Orthographic(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str = Field(min_length=1, max_length=120)
    unit: Literal["mm", "cm", "m"]
    vertices: list[Vertex] = Field(min_length=2, max_length=64)
    edges: list[Edge] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def check_edges(self):
        seen = set()
        for edge in self.edges:
            indices = tuple(sorted((edge.start, edge.end)))
            first, last = indices
            if (first == last or last >= len(self.vertices) or indices in seen
                    or self.vertices[first] == self.vertices[last]):
                raise ValueError("Рёбра должны соединять разные вершины без повторов")
            seen.add(indices)
        if len({index for edge in seen for index in edge}) != len(self.vertices):
            raise ValueError("Все вершины должны принадлежать рёбрам")
        return self

    def dimensions(self):
        coordinates = {axis: [getattr(v, axis) for v in self.vertices] for axis in "xyz"}
        return {axis: (min(values), max(values)) for axis, values in coordinates.items()}

    def size_text(self):
        dimensions = self.dimensions()
        sizes = " × ".join(f"{hi - lo:.6g}" for lo, hi in dimensions.values())
        unit = {"mm": "мм", "cm": "см", "m": "м"}[self.unit]
        return f"{sizes} {unit}"

    def coordinates(self):
        vertices = "; ".join(f"{i}: ({v.x:g}, {v.y:g}, {v.z:g})" for i, v in enumerate(self.vertices))
        edges = ", ".join(f"{edge.start}–{edge.end}" for edge in self.edges)
        return f"{self.title}\nГабариты X × Y × Z: {self.size_text()}\nВершины: {vertices}\nРёбра: {edges}"

    def svg(self):
        dimensions = self.dimensions()
        scale = 200 / max(max(hi - lo for lo, hi in dimensions.values()), 1e-12)

        def offset(vertex, axis):
            low, high = dimensions[axis]
            return (getattr(vertex, axis) - (low + high) / 2) * scale

        # First-angle layout: the right view is placed left of the front view.
        panels = (("Вид спереди (X, Z)", "x", "z", 504, 20),
                  ("Вид справа (Y, Z)", "y", "z", 24, 20),
                  ("Вид сверху (X, Y)", "x", "y", 504, 310))
        svg = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 600" role="img" '
               f'aria-label="{escape(self.title)}">']
        for title, horizontal, vertical, left, top in panels:
            svg.append(f'<rect x="{left}" y="{top}" width="432" height="270" '
                       'fill="#fff" stroke="#92a9ad"/>')
            svg.append(f'<text x="{left + 216}" y="{top + 23}" text-anchor="middle">{title}</text>')
            positions = [(left + 216 + offset(v, horizontal), top + 150 - offset(v, vertical))
                         for v in self.vertices]
            for edge in self.edges:
                (x1, y1), (x2, y2) = positions[edge.start], positions[edge.end]
                if (x1, y1) == (x2, y2):
                    continue
                svg.append(f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" '
                           'stroke="#09676c" stroke-width="2.5"/>')
        caption = f"{escape(self.title)} · Единый масштаб · X × Y × Z: {self.size_text()}"
        return f'<figure>{"".join(svg)}</svg><figcaption>{caption}</figcaption></figure>'
