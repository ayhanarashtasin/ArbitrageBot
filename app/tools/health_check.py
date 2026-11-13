"""Exit nonzero for an unreachable or unhealthy bot, not merely for a non-200 response."""

import json
from urllib.error import URLError
from urllib.request import urlopen


def main(url="http://127.0.0.1:8000/health") -> int:
    try:
        with urlopen(url, timeout=4) as response:
            return 0 if response.status == 200 and json.load(response).get("ok") is True else 1
    except (URLError, OSError, ValueError, AttributeError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
