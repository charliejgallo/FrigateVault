"""Makes the app store manifest offer a version: store_version.py 1.2.0 NOTES.md

Run by the release workflow, once the image exists. ZimaOS shows the update when
`version` changes, with the release notes next to it.
"""

import datetime
import pathlib
import re
import sys

MANIFEST = pathlib.Path(__file__).parent.parent / "Apps" / "FrigateVault" / "docker-compose.yml"


def offer(text: str, version: str, notes: str, date: str) -> str:
    def one(pattern, new, s):
        s, n = re.subn(pattern, lambda m: m[1] + new, s, flags=re.M)
        if n != 1:
            raise SystemExit(f"{pattern!r} matches {n} times in the manifest")
        return s

    text = one(r"^(    image: ghcr\.io/charliejgallo/frigatevault:).*$", version, text)
    text = one(r"^(  version: ).*$", f"'{version}'", text)
    text = one(r"^(  update_at: ).*$", f"'{date}'", text)
    # The notes are the last thing in the file.
    body = "".join(f"      {line}".rstrip() + "\n" for line in notes.strip().splitlines())
    return one(r"^(  release_notes:\n    en_US: \|\n)(?:.*\n)*\Z", body, text)


if __name__ == "__main__":
    version, notes = sys.argv[1], pathlib.Path(sys.argv[2]).read_text(encoding="utf-8")
    today = datetime.date.today().isoformat()
    MANIFEST.write_text(offer(MANIFEST.read_text(encoding="utf-8"), version, notes, today),
                        encoding="utf-8")
