"""Shared data types for ST-AntiVirus."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field


@dataclass
class ThreatEntry:
    severity:    str         # 'red' | 'orange' | 'green'
    category:    str
    path:        str         # display path
    reason:      str
    detail:      str  = ''
    threat_type: str  = 'file'    # file | process | registry | task | service | info
    # per-type blocking info
    file_path:   str  = ''        # actual FS path for file/process threats
    pid:         int  = 0
    reg_hive:    int  = 0         # winreg HKEY constant
    reg_key:     str  = ''
    reg_value:   str  = ''
    task_name:   str  = ''
    svc_name:    str  = ''
    blocked:     bool = False
    confirmed:   bool = False     # True = identified by a detection engine, not a guess
    # What ST did about it — shown in the AntiVirus tab, so it's never a mystery
    action:      str  = ''        # e.g. "Moved to quarantine (…)" / "Program stopped (PID 12)"
    action_at:   str  = ''        # when, e.g. "23:41"
    auto:        bool = False     # done automatically (hourly scan auto-block)
    action_error: str = ''        # why the last attempt failed
    ignored:     bool = False     # its location is on the "ignore" list now
    quarantine_name: str = ''     # its file in the quarantine folder (for Restore)
    found_by:    str  = ''        # 'Quick scan' / 'Full scan' / 'Hourly scan at 14:00'

    @property
    def severity_label(self) -> str:
        return {'red': 'CRITICAL', 'orange': 'WARNING', 'green': 'CLEAN'}.get(
            self.severity, self.severity.upper()
        )

    @property
    def status_label(self) -> str:
        """What ST did with it, in a few words (the AntiVirus tab's Status column)."""
        if self.blocked:
            done = {'process': 'Program stopped', 'registry': 'Startup entry removed',
                    'task': 'Task disabled', 'service': 'Service disabled'}.get(
                        self.threat_type, 'Quarantined')
            return f'{done} automatically' if self.auto else done
        if self.ignored:
            return 'Ignored'
        if self.action_error:
            return 'Could not remove'
        if self.severity == 'green' or self.threat_type == 'green':
            return 'Clean'
        if self.threat_type == 'info':
            return 'Needs your attention'
        if self.action:                       # e.g. restored from quarantine
            return 'Restored'
        return 'Not changed yet'

    @property
    def blockable(self) -> bool:
        return not self.blocked and self.threat_type not in ('info', 'green') \
            and self.severity != 'green'

    def block_label(self) -> str:
        labels = {
            'file':     'Quarantine File',
            'process':  'Kill Process',
            'registry': 'Remove Registry Entry',
            'task':     'Disable Task',
            'service':  'Stop & Disable Service',
        }
        return labels.get(self.threat_type, 'Block Threat')


def file_threat(sev: str, cat: str, path: str, reason: str, detail: str = '',
                confirmed: bool = False) -> ThreatEntry:
    return ThreatEntry(severity=sev, category=cat, path=path, file_path=path,
                       threat_type='file', reason=reason, detail=detail, confirmed=confirmed)


@dataclass
class ScanStats:
    """Live counters for the UI (read from the GUI thread, written by the scan thread)."""
    mode:          str   = ''
    files_seen:    int   = 0     # every file found on disk
    files_checked: int   = 0     # files whose contents were analysed this scan
    files_cached:  int   = 0     # unchanged + clean since last scan, skipped
    cloud_lookups: int   = 0
    threats:       int   = 0
    current:       str   = ''
    started:       float = 0.0
    finished:      float = 0.0
    stopped:       bool  = False
    cloud_ok:      bool  = True
    amsi_ok:       bool  = False
    av_products:   list  = field(default_factory=list)

    @property
    def elapsed(self) -> float:
        return (self.finished or time.time()) - self.started if self.started else 0.0


def norm(p: str) -> str:
    """Case/separator-normalised absolute path for comparisons."""
    return os.path.normcase(os.path.normpath(p)) if p else ''
