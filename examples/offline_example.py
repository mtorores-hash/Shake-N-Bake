"""Generate known synthetic streams locally; no service or hardware access."""
from pathlib import Path
import sys,json,math
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"pi-agent"))
from snb_pi.acquisition import synthetic_session
session=synthetic_session(1.0,{"purpose":"public offline synthetic example"},{"id":"synthetic-only"})
assert len(session["sensors"])==8
assert all(s.get("samples") and all(math.isfinite(float(v)) for row in s["samples"] for v in row) for s in session["sensors"])
output=Path(sys.argv[1]) if len(sys.argv)>1 else Path("synthetic-example.json")
output.write_text(json.dumps(session),encoding="utf-8")
print("PASS: eight synthetic streams; no printer/Pi/network access; "+str(output))

