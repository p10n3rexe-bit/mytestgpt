"""Render a synthetic worksheet with the production renderer."""

import argparse
import asyncio
from pathlib import Path

from cube.render import Renderer
from cube.solver import Answer


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    args.destination.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).parent / "fixtures" / "chemistry.json"
    worksheet = Answer.model_validate_json(source.read_bytes())
    for number, png in enumerate(await Renderer().render(worksheet), 1):
        (args.destination / f"solution-{number}.png").write_bytes(png)


if __name__ == "__main__":
    asyncio.run(main())
