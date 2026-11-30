"""Where an AntiVirus finding is: the file, its folder, and what it belongs to.

"91 threats in …/embedded/framework/data/…" says nothing; "Metasploit Framework —
/opt/metasploit-framework" does. describe() works that out from the path alone: an app
bundle, a Homebrew package, a VS Code extension, a Steam game, a program folder, a
penetration-testing toolkit, or one of the user's own folders. `root` is the folder of
that owner — what "Ignore this location" skips in later scans.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

from core.av_types import ThreatEntry

# Penetration-testing / security toolkits: their exploit and payload files ARE flagged by
# antivirus engines (that is what they are), so the finding needs this context.
PENTEST_TOOLS = {
    'metasploit-framework': 'Metasploit Framework', 'metasploit': 'Metasploit',
    'exploitdb': 'Exploit-DB', 'exploit-database': 'Exploit-DB', 'seclists': 'SecLists',
    'mimikatz': 'Mimikatz', 'sqlmap': 'sqlmap', 'hashcat': 'Hashcat',
    'john': 'John the Ripper', 'aircrack-ng': 'Aircrack-ng', 'nmap': 'Nmap',
    'thc-hydra': 'THC Hydra', 'responder': 'Responder', 'impacket': 'Impacket',
    'bloodhound': 'BloodHound', 'beef': 'BeEF', 'beef-xss': 'BeEF',
    'powersploit': 'PowerSploit', 'empire': 'PowerShell Empire', 'evil-winrm': 'Evil-WinRM',
}
PENTEST_NOTE = ('{tool} is a penetration-testing toolkit. Its exploit and payload files are '
                'detected as malware by design — that is what they are. If you installed it on '
                'purpose, choose "Ignore Location" so scans skip it; if you did not, quarantine it.')

_NON_FILE = {
    'process':  'Running program',
    'registry': 'Windows startup entry (registry)',
    'task':     'Scheduled task',
    'service':  'Windows service',
    'info':     'System setting',
    'green':    'All scanned locations',
}


@dataclass
class Where:
    item:   str        # file name, program, startup entry …
    folder: str        # the folder it is in ('' when it isn't a file)
    owner:  str        # what it belongs to, e.g. "Metasploit Framework"
    root:   str        # that owner's folder ('' = no folder to ignore)
    note:   str = ''   # extra context, e.g. for penetration-testing tools

    @property
    def place(self) -> str:
        """Owner and its folder, e.g. "Metasploit Framework — /opt/metasploit-framework"."""
        if self.root and self.root != self.owner:
            return f'{self.owner}  —  {self.root}'
        return self.owner


def _split(path: str):
    """(drive / leading separator, [components]) — works for POSIX and Windows paths."""
    path = path.replace('\\', '/')
    drive = ''
    m = re.match(r'^([A-Za-z]:)?/', path)
    if m:
        drive = m.group(0)
        path = path[len(drive):]
    return drive, [p for p in path.split('/') if p]


def _join(drive: str, parts, sep: str) -> str:
    text = drive.replace('/', sep) + sep.join(parts)
    return text or sep


def _home_parts():
    return _split(os.path.expanduser('~'))[1]


def _strip_version(name: str) -> str:
    """"rex-exploitation-0.1.44" -> "rex-exploitation", "ms-python.python-2024.1.0" -> ..."""
    return re.sub(r'[-_@]v?\d+(\.\d+)+.*$', '', name) or name


def _owner_of(path: str):
    """(owner, root, note) for a file path."""
    sep = '\\' if ('\\' in path and '/' not in path) else '/'
    drive, parts = _split(path)
    low = [p.lower() for p in parts]
    folder_parts = parts[:-1]

    def root_at(i: int) -> str:
        return _join(drive, parts[:i + 1], sep)

    # 1. penetration-testing toolkits (outermost match)
    for i, p in enumerate(low[:-1]):
        tool = PENTEST_TOOLS.get(p) or PENTEST_TOOLS.get(_strip_version(p))
        if tool:
            return tool, root_at(i), PENTEST_NOTE.format(tool=tool)
    # 2. macOS app bundles
    for i, p in enumerate(low[:-1]):
        if p.endswith('.app'):
            return f'{parts[i][:-4]} (app)', root_at(i), ''
    # 3. Steam games
    for i in range(len(low) - 2):
        if low[i] == 'steamapps' and low[i + 1] == 'common' and i + 2 < len(low) - 1:
            return f'Steam game "{parts[i + 2]}"', root_at(i + 2), ''
    # 4. editor extensions
    for i in range(len(low) - 2):
        if low[i] in ('.vscode', '.vscode-insiders', '.cursor', '.windsurf') \
                and low[i + 1] == 'extensions' and i + 2 < len(low) - 1:
            editor = {'.cursor': 'Cursor', '.windsurf': 'Windsurf'}.get(low[i], 'VS Code')
            return (f'{editor} extension "{_strip_version(parts[i + 2])}"', root_at(i + 2), '')
    # 5. Homebrew
    for i in range(len(low) - 1):
        if low[i] in ('cellar', 'caskroom') and i + 1 < len(low) - 1 \
                and (i == 0 or low[i - 1] in ('homebrew', 'local')):
            return f'Homebrew package "{parts[i + 1]}"', root_at(i + 1), ''
    # 6. Windows program folders
    for i, p in enumerate(low[:-1]):
        if p in ('program files', 'program files (x86)', 'programdata') and i + 1 < len(low) - 1:
            return parts[i + 1], root_at(i + 1), ''
    # 7. /opt/<name> and /Applications-like system folders
    if len(low) > 2 and low[0] == 'opt' and not drive[:1].isalpha():
        if low[1] == 'homebrew':
            return 'Homebrew', root_at(1), ''
        return parts[1], root_at(1), ''
    # 8. the user's own folders
    home = [h.lower() for h in _home_parts()]
    if home and low[:len(home)] == home:
        rest, n = low[len(home):], len(home)
        if rest[:2] == ['library', 'application support'] and len(rest) > 3:
            return f'App data of "{parts[n + 2]}"', root_at(n + 2), ''
        if rest[:2] == ['appdata', 'roaming'] or rest[:2] == ['appdata', 'local']:
            if len(rest) > 3:
                return f'App data of "{parts[n + 2]}"', root_at(n + 2), ''
        if rest and rest[0] in ('downloads', 'desktop', 'documents', 'pictures', 'movies',
                                'music', 'videos') and len(rest) > 1:
            return f'Your {parts[n]} folder', root_at(n), ''
    if any(p in ('tmp', 'temp') for p in low[:-1]) or path.startswith('/private/var/folders'):
        return 'Temporary files', _join(drive, folder_parts, sep), ''
    # 9. language packages, when nothing bigger owns them
    for i in range(len(low) - 2, -1, -1):
        if low[i] == 'node_modules' and i + 1 < len(low) - 1:
            j = i + 2 if parts[i + 1].startswith('@') and i + 2 < len(low) - 1 else i + 1
            name = '/'.join(parts[i + 1:j + 1])
            return f'npm package "{name}"', root_at(j), ''
        if low[i] in ('site-packages', 'dist-packages') and i + 1 < len(low) - 1:
            return f'Python package "{_strip_version(parts[i + 1])}"', root_at(i + 1), ''
        if low[i] == 'gems' and i + 1 < len(low) - 1 and re.search(r'\d', parts[i + 1]):
            return f'Ruby gem "{_strip_version(parts[i + 1])}"', root_at(i + 1), ''
    # 10. just the folder
    return _join(drive, folder_parts, sep), _join(drive, folder_parts, sep), ''


def describe(e: ThreatEntry) -> Where:
    """Where a finding is, for the table, the details and "Ignore Location"."""
    kind = e.threat_type
    if kind == 'file' or (kind == 'info' and e.file_path):
        path = e.file_path or e.path
        owner, root, note = _owner_of(path)
        return Where(os.path.basename(path.replace('\\', '/')) or path,
                     os.path.dirname(path), owner, root if kind == 'file' else '', note)
    if kind == 'process':
        name = e.path.split('  (PID')[0] if '  (PID' in e.path else e.path
        folder = os.path.dirname(e.file_path) if e.file_path else ''
        owner, root, note = _owner_of(e.file_path) if e.file_path else ('Running program', '', '')
        return Where(name, folder, f'Running program from {owner}' if e.file_path else owner,
                     root, note)
    item = {'registry': e.reg_value, 'task': e.task_name, 'service': e.svc_name}.get(kind) or e.path
    return Where(item, '', _NON_FILE.get(kind, e.category), '', '')


def is_under(path: str, root: str) -> bool:
    """True when `path` is `root` or inside it (no prefix accidents: /opt/a vs /opt/ab)."""
    if not path or not root:
        return False
    p = os.path.normcase(os.path.normpath(path))
    r = os.path.normcase(os.path.normpath(root))
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)
