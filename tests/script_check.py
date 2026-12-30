"""Start scripts converted for Windows (move.plain, move.translate). python3.11 -m procmon.tests.script_check"""
import tempfile
from pathlib import Path

from procmon import move

T = Path(tempfile.mkdtemp())
bad = []


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label + ("" if ok else f"  -- {detail}"))
    if not ok:
        bad.append(label)


def of(text, command="sh s.sh", has=None):
    (T / "s.sh").write_text("#!/bin/sh\n" + text)
    return move.plain(str(T), command, has)


OLLAMA = '''# the engine
export OLLAMA_HOST=127.0.0.1:11434
export OLLAMA_MAX="${OLLAMA_MAX:-1}"
export A='x y'  
exec "$(command -v ollama || echo /opt/homebrew/bin/ollama)" serve
'''
got = of(OLLAMA)
check("settings and one program", got == {"command": "ollama serve", "env": {"OLLAMA_HOST": "127.0.0.1:11434", "OLLAMA_MAX": "1", "A": "x y"}}, got)
check("what the process has set wins", of(OLLAMA, has={"OLLAMA_MAX": "3"})["env"]["OLLAMA_MAX"] == "3")
check("on Windows", move.translate("sh s.sh", "darwin", "windows", got) == ("ollama serve", got["env"]))
check("a Mac or Linux keeps its script", move.translate("sh s.sh", "darwin", "linux", got) == ("sh s.sh", {}))
check("a python one", move.translate("sh s.sh", "darwin", "windows", of("set -e\nexec .venv/bin/python run.py --port 80\n"))[0] == ".venv\\Scripts\\python.exe run.py --port 80")
for label, text in (("two programs", "a serve\nb serve\n"), ("a pipe", "a | b\n"), ("something worked out", 'X="$(date)"\nexec a\n'), ("a loop", "while true; do a; done\n"),
                    ("in the background", "a &\n"), ("another setting's value", 'export X="$HOME/x"\na\n'), ("only settings", "export X=1\n"), ("an if", "if [ -f x ]; then\na\nfi\n")):
    check(f"left alone: {label}", of(text) is None, of(text))
check("not a script outside the project", move.plain(str(T / "sub"), "sh ../s.sh") is None)
for c in ("sh s.sh", "sh -c 'a; b'", "./s.sh"):
    try:
        move.translate(c, "darwin", "windows", None)
        check(f"refused: {c}", False)
    except move.Stop:
        check(f"refused: {c}", True)
check("which program it needs", [move._program(c) for c in ("ollama serve", ".venv/bin/python run.py", "python3 x.py", "{root}/a/b")] == ["ollama", None, None, None])
check("the real one", (r := move.plain(str(Path.home() / "Development/practice-automation"), "sh scripts/ollama.sh")) and r["command"] == "ollama serve" and r["env"]["OLLAMA_NO_CLOUD"] == "1", r)
print("\nall passed" if not bad else f"\n{len(bad)} FAILED")
raise SystemExit(bool(bad))
