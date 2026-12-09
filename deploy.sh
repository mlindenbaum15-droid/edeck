#!/bin/bash
# From the laptop: copy the app to the Pi and install/restart the service.
set -e
H=edeck; getent hosts edeck.local >/dev/null || H="-o HostName=${EDECK_IP:-10.0.0.112} edeck"
cd "$(dirname "$0")"
ssh $H 'mkdir -p ~/edeck-app'
scp -q -i ~/.ssh/edeck -r edeck_server.py edeck_voice.py edeck_ai.py docs edeck.service install.sh $( [ "$H" = edeck ] && echo edeck || echo matt@${EDECK_IP:-10.0.0.112}):edeck-app/
ssh $H "cd ~/edeck-app && sudo bash install.sh && sync"
