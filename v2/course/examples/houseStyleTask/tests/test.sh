#!/bin/bash
# Harbor runs this after the agent finishes. It must write the reward to /logs/verifier/.
# checkUpdate.py always prints a complete JSON object, so reward.json is never empty.
mkdir -p /logs/verifier
python3 /tests/checkUpdate.py /app/update.md > /logs/verifier/reward.json
if [ $? -eq 0 ]; then echo 1 > /logs/verifier/reward.txt; else echo 0 > /logs/verifier/reward.txt; fi
