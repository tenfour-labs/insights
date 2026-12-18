"""Instruction files Darrell wrote by hand for his agents -> events.

Sources (lake group `instructionFiles`): agentOS/master/*.md and the top-level
Markdown files of agentOS/humanWritten/. Each file becomes one session with one
event: role user, kind context_injection, the whole file as text. The imports/
subfolder is skipped: it holds material copied in from elsewhere, and whether
Darrell wrote it is unknown.
"""
import glob, os
from datetime import datetime, timezone

from common import RAW, EventWriter, eid, js, lake_rel

PATTERNS = ["instructionFiles/agentOSMaster/*.md", "instructionFiles/agentOSHumanWritten/*.md"]


def main():
    w = EventWriter("instructionFile")
    n = 0
    for pat in PATTERNS:
        for path in sorted(glob.glob(os.path.join(RAW, pat))):
            name = os.path.basename(path)
            sid = f"file:{os.path.basename(os.path.dirname(path))}/{name}"
            ts = datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc)
            base = dict(host="mac", client="file", session_id=sid, session_title=name, is_subagent=False,
                        on_main_path=True, lake_path=lake_rel(path))
            w.add(event_id=eid("instructionFile", sid, "meta"), seq=0, role="meta", kind="meta", ts_utc=ts,
                  content_json=js({"file": name, "bytes": os.path.getsize(path)}), locator="file", **base)
            w.add(event_id=eid("instructionFile", sid, 1), seq=1, role="user", kind="context_injection", ts_utc=ts,
                  text=open(path, encoding="utf-8").read(), source_flags=js({"handWrittenFile": True}),
                  locator="file", **base)
            n += 1
    w.close()
    print(f"[instructionFile] {n} files")


if __name__ == "__main__":
    main()
