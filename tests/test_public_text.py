"""Files in this repository hold facts about the project, never notes from a conversation."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WHO = r"\b(?:the |our )?(?:repo |project )?(?:owner|maintainer|user|client)(?:'s)?"
NOTES = re.compile("|".join((
    WHO + r"\s+(?:said|says|asked|wants?|wanted|told|noticed|dislike[sd]?|hate[sd]?|liked?|likes|picked|chose|declined|confirmed|complained|request(?:ed)?|call|rule|words|gauge)\b",
    r"\(\s*(?:owner|maintainer|user)\b\s*[:,)]",
    r"\b(?:owner|maintainer|user):\s*[\"“]",
    r"\b(?:as|per) (?:requested|discussed|our (?:chat|conversation|discussion|call))\b",
    r"\b(?:he|she) (?:said|asked|wants|wanted|told)\b",
    r"\b(?:told|asked) me\b|\bwe (?:discussed|talked)\b",
)), re.I)
SKIP = (".png", ".ico", ".woff2", ".svg")


def test_no_conversation_notes():
    try:
        files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split("\n")
    except (OSError, subprocess.CalledProcessError):
        return  # not a git checkout
    found = []
    for name in filter(None, files):
        if name.endswith(SKIP) or name.startswith(("LICENSE", "static/lightweight")) or name == "tests/test_public_text.py" or not (ROOT / name).is_file(): continue
        for n, line in enumerate((ROOT / name).read_text(encoding="utf-8", errors="ignore").split("\n"), 1):
            m = NOTES.search(line)
            if m: found.append(f"{name}:{n}: {m.group(0)}")
    assert not found, "\n".join(found)


def test_the_check_works():
    for bad in ("(owner: \"make it green\")", "# owner asked for this", "Dec 3 (owner):", "as we discussed, per our chat", "he said no"):
        assert NOTES.search(bad), bad
    for fine in ("the site owner must agree", "The maintainer approves every change", "chmod 600: owner-only", "The maintainer decides what is merged"):
        assert not NOTES.search(fine), fine
