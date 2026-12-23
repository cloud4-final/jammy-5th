import os
import re
import shutil
import subprocess
import tempfile


GENERIC = """#!/bin/bash
name=$(basename "$0")
printf '%s %s\\n' "$name" "$*" >> "$ROOT/calls"
[ -f "$ROOT/behave/$name" ] && . "$ROOT/behave/$name"
exit 0
"""


def render(path, values):
    with open(path, encoding="utf-8") as source:
        script = source.read()

    def loop(match):
        key, value, items, body = match.groups()
        return "".join(
            body.replace("${%s}" % key, name).replace("${%s}" % value, text)
            for name, text in values[items].items()
        )

    script = re.sub(r"%\{ for (\w+), (\w+) in (\w+) ~\}\n(.*?)%\{ endfor ~\}\n", loop, script, flags=re.S)
    script = re.sub(r"(?<!\$)\$\{(\w+)\}", lambda m: str(values[m[1]]) if m[1] in values else m[0], script)
    return script.replace("$${", "${")


class Host:
    def __init__(self, script, behave, commands):
        self.root = tempfile.mkdtemp()
        for folder in ("bin", "behave", "etc/nginx", "etc/systemd/system", "etc/letsencrypt", "usr/local/bin", "run", "var/lib"):
            os.makedirs(os.path.join(self.root, folder), exist_ok=True)
        for name in commands:
            self.command(name)
        for name, body in behave.items():
            with open(os.path.join(self.root, "behave", name), "w") as target:
                target.write(body)
        script = script.replace("/snap/bin/aws", "aws")
        script = re.sub(r"(?<![\w.}/])/(etc|usr/local|usr/share|var|run)/", lambda m: f"{self.root}/{m[1]}/", script)
        self.script = os.path.join(self.root, "user-data.sh")
        with open(self.script, "w") as target:
            target.write(script)

    def command(self, name):
        path = os.path.join(self.root, "bin", name)
        with open(path, "w") as target:
            target.write(GENERIC)
        os.chmod(path, 0o755)

    def run(self, path=None):
        env = {"ROOT": self.root, "PATH": f"{self.root}/bin:{self.root}/usr/local/bin:/usr/bin:/bin"}
        return subprocess.run(["bash", path or self.script], env=env, capture_output=True, text=True, timeout=60)

    def calls(self):
        try:
            with open(os.path.join(self.root, "calls")) as source:
                return source.read().splitlines()
        except FileNotFoundError:
            return []

    def path(self, name):
        return os.path.join(self.root, name)

    def close(self):
        shutil.rmtree(self.root)
