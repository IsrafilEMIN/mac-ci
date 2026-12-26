import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

SHA_RE = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?')
ROOT = Path(__file__).resolve().parents[1]
EXITS = json.loads((ROOT / 'spec/exit-codes.json').read_text())


class Error(Exception):
    def __init__(self, code, detail, action=None, *, retry_at=0):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.action = action or EXITS[str(code)][2]
        self.retry_at = retry_at

    def __str__(self):
        return f'mac-ci: {EXITS[str(self.code)][1]}: {self.detail}; {self.action}'


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def load_json(text):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise Error(78, f'duplicate field {key!r}')
            obj[key] = value
        return obj

    def reject(value):
        raise ValueError

    def finite(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError
        return number

    try:
        return json.loads(text, object_pairs_hook=unique, parse_constant=reject,
                          parse_float=finite)
    except (ValueError, RecursionError) as exc:
        raise Error(78, 'expected valid JSON') from exc
