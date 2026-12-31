"""Explicit release canary. Routine edge checks never start an ML container."""

from __future__ import annotations

import argparse
from io import BytesIO
import json
import time
import uuid
from urllib.parse import urlsplit

import httpx


def check_alpha(base_url: str, *, search: bool = False, expected_index: str | None = None) -> dict:
    base = base_url.rstrip("/")
    if urlsplit(base).scheme not in {"https", "http"}:
        raise ValueError("base URL must use HTTP(S)")
    report: dict = {"edge": False, "frontend": False, "search_tested": search}
    with httpx.Client(timeout=20, follow_redirects=False) as client:
        edge = client.get(f"{base}/health/edge")
        edge.raise_for_status()
        if edge.json().get("status") != "ok":
            raise ValueError("edge health did not report ok")
        report["edge"] = True
        frontend = client.get(f"{base}/search")
        frontend.raise_for_status()
        if "search-form" not in frontend.text:
            raise ValueError("frontend is not the search application")
        report["frontend"] = True
        if search:
            from PIL import Image, ImageDraw

            # A generated diagnostic image avoids uploading private corpus/user data.
            image = Image.new("RGB", (256, 256), "white")
            draw = ImageDraw.Draw(image)
            draw.rectangle((32, 32, 110, 224), fill="green")
            draw.ellipse((100, 60, 220, 180), fill="red")
            buffer = BytesIO()
            image.save(buffer, format="PNG")
            started = time.monotonic()
            response = client.post(f"{base}/api/search-by-image",
                files={"image": ("release-canary.png", buffer.getvalue(), "image/png")},
                data={"session_key": f"release-canary-{uuid.uuid4().hex}"}, timeout=240)
            response.raise_for_status()
            payload = response.json()
            results = payload.get("results", [])
            if not results or payload.get("result_count") != len(results):
                raise ValueError("search returned no usable results")
            if expected_index and payload["model"]["index_version"] != expected_index:
                raise ValueError("search is using an unexpected index version")
            media = results[0]["image_url"]
            if media.startswith("/") and not media.startswith("//"):
                media = base + media
            if urlsplit(media).netloc != urlsplit(base).netloc:
                raise ValueError("canary result media must use the same public origin")
            with client.stream("GET", media) as fetched:
                fetched.raise_for_status()
                if not fetched.headers.get("content-type", "").startswith("image/"):
                    raise ValueError("returned media is not an image")
                if not next(fetched.iter_bytes(1024), b""):
                    raise ValueError("returned image is empty")
            report.update(search=True, media=True, result_count=len(results),
                model=payload["model"], timing=payload["timing"],
                round_trip_seconds=round(time.monotonic() - started, 3))
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--search", action="store_true", help="Run paid model inference once; may cold-start.")
    parser.add_argument("--expected-index")
    args = parser.parse_args()
    try:
        report = check_alpha(args.base_url, search=args.search, expected_index=args.expected_index)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
