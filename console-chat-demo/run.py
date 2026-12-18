"""Launch one Shiny process or check the prepared Console environment."""

import argparse
import asyncio
import json
import os
import shlex
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--renviron", type=Path, help="Read only ANTHROPIC_API_KEY from this file"
    )
    parser.add_argument(
        "--private-path",
        type=Path,
        action="append",
        default=[
            Path(x) for x in json.loads(os.environ.get("DEMO_PRIVATE_PATHS", "[]"))
        ],
    )
    parser.add_argument(
        "--warmup", action="store_true", help="Check R, Python and SQL, then exit"
    )
    args = parser.parse_args()
    if args.renviron:
        for line in args.renviron.expanduser().read_text().splitlines():
            name, separator, value = line.partition("=")
            if separator and name.strip() == "ANTHROPIC_API_KEY":
                parts = shlex.split(value, comments=True)
                if len(parts) != 1:
                    parser.error("ANTHROPIC_API_KEY must contain one value")
                os.environ["ANTHROPIC_API_KEY"] = parts[0]
                break
        args.private_path.append(args.renviron.expanduser())
    if not os.environ.get("ANTHROPIC_API_KEY") and not args.warmup:
        parser.error("Set ANTHROPIC_API_KEY or provide --renviron ~/.Renviron")
    if args.warmup:
        os.environ.setdefault("ANTHROPIC_API_KEY", "unused-for-warmup")
    # Shiny's own temporary files must be covered by every worker's deny rule.
    root = Path(
        os.environ.get("DEMO_SESSION_DIR", ROOT / ".runtime" / "server")
    ).resolve()
    temporary = root / "private" / "controller-tmp"
    temporary.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.environ.update(
        {
            "TMPDIR": str(temporary),
            "PYTHONDONTWRITEBYTECODE": "1",
            "DEMO_PRIVATE_PATHS": json.dumps(
                [str(p.resolve()) for p in args.private_path]
            ),
        }
    )
    if args.warmup:
        from runtime import Catalog, Session

        async def warmup() -> None:
            catalog = Catalog(temporary / "warmup.duckdb")
            session = Session(root, catalog, private_paths=tuple(args.private_path))
            try:
                await session.start()
                for language, code, expected in (
                    ("r", "cat('R', 'ready\\n')", "R ready"),
                    (
                        "python",
                        "import pandas, matplotlib; print('Python', 'ready')",
                        "Python ready",
                    ),
                    ("sql", "SELECT 'SQL' || ' ready' AS status", "SQL ready"),
                ):
                    # Language exceptions arrive as ordinary Console output.
                    output = []
                    request = {language: code}
                    while True:
                        result = await session.send(**request)
                        part = result.text
                        output.append(part)
                        print(part)
                        if (
                            "[running; poll with an empty send]" not in part
                            and "[worker starting]" not in part
                        ):
                            break
                        request = {"session": "default"}
                    if expected not in "".join(output):
                        raise RuntimeError(f"{language} warmup failed")
            finally:
                await session.close()
                catalog.connection.close()

        asyncio.run(warmup())
    else:
        import uvicorn
        from app import app

        uvicorn.run(app, host=args.host, port=args.port, workers=1)


if __name__ == "__main__":
    main()
