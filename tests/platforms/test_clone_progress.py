# SPDX-License-Identifier: GPL-3.0-only

import sys

from publisher.platforms.manager import CloneProgress


def test_clone_progress_uses_the_total_for_each_stage(monkeypatch, capsys):
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    progress = CloneProgress()
    try:
        progress.update(progress.COUNTING | progress.BEGIN, 100, 100)
        progress.update(progress.COMPRESSING | progress.BEGIN, 1, 84)
        progress.update(progress.COMPRESSING | progress.END, 84, 84)
        progress.update(progress.RESOLVING | progress.BEGIN | progress.END, 68, 68)
    finally:
        progress.close()

    output = capsys.readouterr().err
    assert "100/100" in output
    assert "84/84" in output
    assert "68/68" in output
