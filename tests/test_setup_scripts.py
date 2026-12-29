"""The parts of the Pi scripts that rewrite service files and keep passwords, run on copies."""
import subprocess
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


def edits(script, start):
    """The script's own lines that begin with one of these words."""
    return "\n".join(x for x in (DEPLOY / script).read_text().splitlines() if x.startswith(start))


def sh(code, **env):
    subprocess.run(["bash", "-euo", "pipefail", "-c", code], check=True, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", **{k: str(v) for k, v in env.items()}})


def test_the_memory_limits_are_replaced_however_the_line_is_quoted(tmp_path):
    unit = tmp_path / "u"
    for line in ("Environment=JAVA_OPTS=-Xmx1g", 'Environment="JAVA_OPTS=-Xmx2000m -XX:+UseSerialGC"'):
        unit.write_text(f"[Service]\n{line}\nMemoryHigh=2600M\nMemoryMax=2900M\nExecStart=x --maxMemory=2000\n")
        for _ in range(2):  # running it again changes nothing more
            sh(edits("bisq-node/pi-tight-mem.sh", "sed -i"), U=unit)
        got = unit.read_text()
        assert got.count("JAVA_OPTS=") == 1 and "-Xmx2200m" in got
        assert got.count("MemoryMax=2300M") == got.count("MemoryHigh=1900M") == 1 and "2900M" not in got


def test_bisqs_folder_is_opened_as_the_bisq_user_never_as_root(tmp_path):
    unit = tmp_path / "u"
    for before in ("", "ExecStartPre=+/bin/chmod -R g+rX /db\n", "ExecStartPre=-+/bin/chmod -R g+rX /db\n"):
        unit.write_text(f"[Service]\n{before}DynamicUser=yes\nExecStart=x\n")
        for _ in range(2):
            sh(edits("bisq-node/pi-fix-reader-perms.sh", "sed -i"), R=unit, DB="/db")
        assert [x for x in unit.read_text().splitlines() if x.startswith("ExecStartPre")] == ["ExecStartPre=-+/usr/sbin/runuser -u bisq -- /bin/chmod -R g+rX /db"]


def test_the_haveno_password_is_in_its_settings_file_and_on_no_command_line(tmp_path):
    text = (DEPLOY / "haveno/setup-haveno.sh").read_text()
    assert "--apiPassword" not in text
    part = text[text.index('CONF="$HOME'):text.index('say "Installing haveno-reference service"')]
    secret = tmp_path / "secret"; secret.write_text("HAVENO_API_PASSWORD=abc\nHAVENO_GRPC=127.0.0.1:1\n")
    conf = tmp_path / ".local/share/app/haveno.properties"
    run = lambda: sh('sudo() { "$@"; }\n' + part, HOME=tmp_path, APP_NAME="app", SECRET_FILE=secret)
    run()
    assert conf.read_text() == "apiPassword=abc\n" and conf.stat().st_mode & 0o777 == 0o600
    conf.write_text("other=1\napiPassword=old\n"); run()
    assert conf.read_text() == "other=1\napiPassword=abc\n"
