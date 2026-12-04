# Contributing to OrionBelt Analytics

Thank you for considering a contribution.

## Contributor License Agreement

OrionBelt Analytics is licensed under the Business Source License 1.1, and
RALFORION d.o.o. also offers it under commercial licenses. Both depend on
every contribution being made under the [Contributor License Agreement](CLA.md).
By opening a pull request, or submitting code in any other way, you agree to
it.

Pull requests are also signed explicitly. The CLA Assistant bot identifies the
contributors from a pull request's commits, not only whoever opened it, and
posts one comment listing those who have not signed yet, with a link to sign.
Each signs once with their GitHub account, and that signature covers their
later pull requests to all OrionBelt repositories until the CLA text changes.
A pull request can be merged only when the CLA check passes, that is, when
every contributor the bot identifies has signed. A contribution made outside a
pull request, such as a patch in an issue or by email, is taken only after you
have signed through CLA Assistant or confirmed the CLA in writing.

## Which license your change falls under

A contribution is published under the license of the files it changes:

| Part of the repository | License |
| --- | --- |
| Everything not listed below | [BUSL-1.1](LICENSE) |
| [`ontology/`](ontology/): the OBA vocabulary, SHACL shapes and spec | [CC-BY-4.0](ontology/LICENSE) |
| [`integrations/`](integrations/): examples for agent frameworks | [Apache-2.0](integrations/LICENSE) |
| The logos in `assets/` | [All rights reserved](LICENSES/LicenseRef-RALFORION-Logo.txt) |

Every code file states this in an SPDX header, which `reuse annotate` adds:

<!-- REUSE-IgnoreStart -->
```python
# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1
```
<!-- REUSE-IgnoreEnd -->

Data, docs and config files carry none; [`REUSE.toml`](REUSE.toml) covers
them. CI runs `reuse lint` on every pull request.

## Before you open a pull request

The [Development guide](docs/development.md#contributing) covers setup, the
checks CI runs (black, isort, ruff, strict mypy, pytest), and the conventional
commit messages this project uses.
