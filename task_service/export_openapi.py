"""Generate and validate the machine-readable contract directly from code."""
import argparse
from pathlib import Path
import yaml
from .api import create_app

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Fail if checked-in contract differs from API")
    args = parser.parse_args()
    target = Path(__file__).resolve().parent.parent / "docs" / "api" / "openapi.yaml"
    generated = create_app().openapi()
    if args.check:
        if not target.exists() or yaml.safe_load(target.read_text(encoding="utf-8")) != generated:
            raise SystemExit("OpenAPI contract is out of sync. Run: python -m task_service.export_openapi")
        print("OpenAPI contract matches code")
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(yaml.safe_dump(generated, allow_unicode=True, sort_keys=False), encoding="utf-8")
        print(f"Generated {target}")

if __name__ == "__main__":
    main()
