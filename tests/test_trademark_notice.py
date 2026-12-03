# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The ® appears only in the notice that says where the mark is registered.

OrionBelt is an EU trade mark only (EUTM 019338987), and the register lists two
owners. A bare ® on a page read worldwide claims more than that.
"""

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_README = _ROOT / "README.md"


def test_the_readme_says_where_the_mark_is_registered() -> None:
    readme = _README.read_text(encoding="utf-8")
    assert (
        "OrionBelt® is a trademark registered in the European Union "
        "(EUTM 019338987), owned by Ralf Becher and RALFORION d.o.o."
    ) in readme
    assert readme.count("®") == 1, "every ® in the README needs that notice"


def test_the_server_sends_no_registration_mark() -> None:
    """Tool output reaches clients everywhere and has no room for the notice, so
    no string in the code holds a ® (escaped or not; comments may)."""
    sources = [*sorted((_ROOT / "src").rglob("*.py")), _ROOT / "server.py"]
    offenders = [
        f"{path.relative_to(_ROOT)}:{node.lineno}"
        for path in sources
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "®" in node.value
    ]
    assert not offenders, f"® in the server: {offenders}"
