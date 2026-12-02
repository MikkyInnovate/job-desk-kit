#!/bin/sh
# "Your turn" alert. macOS: sound + voice. Elsewhere: terminal bell.
if command -v afplay >/dev/null 2>&1; then afplay /System/Library/Sounds/Submarine.aiff; say "${1:-Job desk needs you}" 2>/dev/null; else printf '\a%s\n' "${1:-Job desk needs you}"; fi
