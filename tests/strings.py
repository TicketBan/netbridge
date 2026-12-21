"""Collects every translatable string from the sources (see i18n.py)."""
import ast
import html.parser
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*path):
    with open(os.path.join(ROOT, *path), encoding="utf-8") as f:
        return f.read()


def from_python(src):
    out = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "tr" and isinstance(node.args[0], ast.Constant):
            out.add(node.args[0].value)
        if isinstance(node, ast.Dict):  # messages for the other computer: {"t": "error", "msg": "..."}
            for k, v in zip(node.keys, node.values):
                if getattr(k, "value", None) == "msg" and isinstance(v, ast.Constant):
                    out.add(v.value)
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "NEEDS_SETUP":
            out.add(node.value.value)
        if isinstance(node, ast.BoolOp):  # tr(msg.get("msg") or "Request refused")
            out |= {v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)
                    and re.match(r"(Request|Error) ", v.value)}
    return out


def from_setup_scripts(src):
    logs = re.findall(r"""Log '([^']+)'""", src) + re.findall(r"""Log \("([^"]+)" \+""", src) + re.findall(r"""throw '([^']+)'""", src)
    logs += re.findall(r"""\blog "([^"]+)\"""", src)
    return {s.replace("ERROR: ", "").split("|")[0] for s in logs} - {"DONE", ""}


class _Html(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = set(), 0

    def handle_starttag(self, tag, attrs):
        self.skip += tag in ("script", "style")
        self.out |= {v for k, v in attrs if k == "title"}

    def handle_endtag(self, tag):
        self.skip -= tag in ("script", "style")

    def handle_data(self, data):
        s = " ".join(data.split())
        if not self.skip and re.search("[A-Za-z]{2}", s):
            self.out.add(s)


def from_html(src):
    body = src[src.index("<body>"):]
    blocks = re.findall(r"<(\w+)([^>]*) data-t(?=[ >])[^>]*>(.*?)</\1>", body, re.S)
    p = _Html()
    p.feed(re.sub(r"<(\w+)([^>]*) data-t(?=[ >])[^>]*>.*?</\1>", "", body, flags=re.S))
    js = body[body.index("<script>"):]
    out = p.out | {" ".join(b[2].split()) for b in blocks}
    for q in re.findall(r"(?<![\w.])t\('((?:[^'\\]|\\.)+)'", js) + re.findall(r"'(Sent: \{0\}|Downloaded: \{0\})'", js):
        out.add(q.replace("\\'", "'"))
    return out - {"NETBRIDGE", "SSH Transfer", "OK", "Enter", "Backspace", "Ctrl", "Shift"}


def all_strings():
    app = read("app.py")
    return (from_python(app) | from_setup_scripts(app) | from_html(read("ui", "index.html"))
            | from_python(read("installer", "setup.py")) | from_html(read("installer", "setup.html")))
