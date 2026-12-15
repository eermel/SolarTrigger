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
