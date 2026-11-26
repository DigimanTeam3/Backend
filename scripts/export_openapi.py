"""docs/openapi.json 갱신 (프론트가 서버 없이 타입을 생성할 수 있도록).

    python -m scripts.export_openapi

API를 바꾸면 실행해서 같이 커밋한다. tests/test_basic.py가 파일과 코드가 다르면 실패한다.
"""

import json
from pathlib import Path

from app.main import app

OUTPUT = Path(__file__).resolve().parent.parent / "docs" / "openapi.json"


def render() -> str:
    return json.dumps(app.openapi(), ensure_ascii=False, indent=2) + "\n"


def main() -> None:
    OUTPUT.write_text(render(), encoding="utf-8")
    print(f"저장: {OUTPUT}")


if __name__ == "__main__":
    main()
