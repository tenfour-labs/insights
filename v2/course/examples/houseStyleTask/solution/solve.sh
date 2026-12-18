#!/bin/bash
# Reference solution (the "oracle" run). It must score 1.
cat > /app/update.md <<'TXT'
The migration is complete, one day later than planned. We moved 3 databases. Two finished on schedule. The third finished 26 hours late because a schema check failed, and we reran it before cutting over. No data was lost. Every table count in the new system matches the old one, and your team can use all 3 databases now. The delay came from our process, and we have added the schema check to the rehearsal run so it fails earlier next time.
TXT
