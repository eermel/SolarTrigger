#!/usr/bin/env python3
"""Generate C++ name lookup from the locally installed Sony SDK enum."""
import pathlib
import re
import sys
source = pathlib.Path(sys.argv[1]).read_text(encoding='utf-8-sig', errors='strict')
source = re.sub(r'/\*.*?\*/|//[^\n]*', '', source, flags=re.S)
match = re.search(r'\benum(?:\s+class)?\s+CrDevicePropertyCode\b[^\{]*\{(.*?)\}', source, re.S)
if not match:
    raise SystemExit('CrDevicePropertyCode enum not found')
names = list(dict.fromkeys(re.findall(r'\bCrDeviceProperty_([A-Za-z0-9_]+)\b\s*(?==|,|$)', match.group(1))))
if not {'ShutterSpeed', 'DriveMode', 'FocusMode', 'FileType'}.issubset(names):
    raise SystemExit('Unexpected SDK enum layout')
pathlib.Path(sys.argv[2]).write_text(''.join(f'{{static_cast<unsigned>(SCRSDK::CrDeviceProperty_{name}), "{name}"}},\n' for name in names))

# Derive the Pre-AF OFF symbol from the installed SDK, not a guessed value.
# Older headers may omit it: native initialization then refuses AF if needed.
match_off = re.search(r'\b(CrPreAF(?:Setting)?_Off)\b\s*(?==|,|})', source, re.I)
pathlib.Path(sys.argv[2]).with_name('focus_values.inc').write_text(
    f'#define SOLARTRIGGER_PRE_AF_OFF SCRSDK::{match_off.group(1)}\n' if match_off else '')

# Resolve card status codes from the actual SDK header (not guessed integers).
media_values = []
for suffix in ('OK', 'NoCard', 'CardError', 'RecognizingOrLockedError'):
    symbol = f'CrSlotStatus_{suffix}'
    if re.search(r'\b' + symbol + r'\b\s*(?==|,|})', source):
        media_values.append(f'#define SOLARTRIGGER_SLOT_{suffix} SCRSDK::{symbol}\n')
pathlib.Path(sys.argv[2]).with_name('media_values.inc').write_text(''.join(media_values))
