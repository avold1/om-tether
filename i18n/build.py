import json, sys
from pathlib import Path
D = Path(__file__).parent
L = ["en", "sv", "da", "fi", "de", "es", "fr"]
exact = {}
for f in ("exact1.tsv", "exact2.tsv"):
    for line in (D / f).read_text(encoding="utf-8").splitlines():
        if not line.strip(): continue
        c = line.split("|"); assert len(c) == 8, line
        exact[c[0].replace("\\n", "\n")] = dict(zip(L, c[1:]))
for line in (D / "server.tsv").read_text(encoding="utf-8").splitlines():
    if not line.strip(): continue
    c = line.split("|"); assert len(c) == 8, line
    exact[c[0]] = {"no": c[1], **dict(zip(L[1:], c[2:]))}
pats = []
EN_SRC = ("^The ", "^Cannot use", "^Focus failed", "^Stopped after")
for line in (D / "patterns.tsv").read_text(encoding="utf-8").splitlines():
    if not line.strip(): continue
    c = line.split("|"); assert len(c) == 8, line
    if c[0].startswith(EN_SRC):
        pats.append([c[0], {"no": c[1], **dict(zip(L[1:], c[2:]))}])
    else:
        pats.append([c[0], dict(zip(L, c[1:]))])
js = "const I18N = " + json.dumps(exact, ensure_ascii=False, separators=(",", ":")) + ";\n"
js += "const I18N_PAT = " + json.dumps(pats, ensure_ascii=False, separators=(",", ":")) + ";\n"
(D / "i18n_data.js").write_text(js, encoding="utf-8")
print(len(exact), len(pats), len(js))
