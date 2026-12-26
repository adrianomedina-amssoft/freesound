"""Select the checks for the entire pending release, not just the last push."""

import os
import re
import shutil
import subprocess
from pathlib import Path


def git(*args):
    return subprocess.check_output([shutil.which("git"), *args])


def notice_only(old, new):
    block = r"{% block update_notice %}(.*?){% endblock update_notice %}"
    if re.sub(block, "", old, flags=re.S) != re.sub(block, "", new, flags=re.S):
        return False
    if re.findall(r"{[%{].*?[}%]}", old, re.S) != re.findall(r"{[%{].*?[}%]}", new, re.S):
        return False
    notices = re.findall(block, new, re.S)
    if len(notices) != 1:
        return False
    scripts = re.findall(r"<script>(.*?)</script>", notices[0], re.S)
    if len(scripts) != 1:
        return False
    subprocess.run([shutil.which("node"), "--check"], input=scripts[0], text=True, check=True)
    return True


def mode(base):
    paths = git("diff", "--no-renames", "--name-only", "-z", base, "HEAD").decode().split("\0")[:-1]
    result = "light" if paths else "full"
    for path in paths:
        if path in ("AGENTS.md", "README.md", "DEVELOPERS.md"):
            continue
        if re.fullmatch(r"freesound/static/(bw-frontend/styles/.+\.scss|vs-[^/]+\.css)", path):
            result = "styles"
            continue
        if path == "templates/base.html" and Path(path).is_file():
            if notice_only(git("show", base + ":" + path).decode(), Path(path).read_text(encoding="utf-8")):
                continue
        return "full"
    if result != "full":
        git("diff", "--check", base, "HEAD")
    return result


if __name__ == "__main__":
    selected = "full"
    if os.environ["GITHUB_EVENT_NAME"] == "push":
        try:
            git("fetch", "--no-tags", "--depth=1", "origin", os.environ["BASE"])
        except subprocess.CalledProcessError:
            print("Base unavailable, running all checks.")
        else:
            selected = mode("FETCH_HEAD")
    print("Validation mode:", selected)
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print("mode=" + selected, file=output)
