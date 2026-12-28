# fskills

A declarative, deterministic skill package manager and aggregator for AI agents.

`fskills` tracks, filters, and synchronizes upstream skill packages into a unified local workspace with strict atomic materialization and lockfile pinning.

---

## Design Principles

- **Declarative**: Upstream repositories, target namespaces, and package filters are declared in `source.toml`.
- **Deterministic**: Revisions are strictly pinned by commit SHA in `source.lock.toml`.
- **Zero-Waste Inspection**: State checking (`check`) inspects remote Git tree metadata without performing full repository clones.
- **Strict Pruning**: Package synchronization is bidirectional; removing a selector or deleting an upstream package immediately prunes orphaned local directories.
- **Atomic Materialization**: Updates are staged and swapped within the same filesystem transaction to prevent partially written directories.
- **Owner-Prefixed Links**: When multiple sources export identically-named packages, `link` resolves collisions by prepending the repo owner (e.g. `mattpocock-grill-me`). Physical sync directories under `skills/<target>/` keep their original names.

## Usage

```bash
just add <owner/repo>        # register a source (also accepts GitHub HTTPS/SSH URLs)
just remove <source>         # remove a source, prune its target and lock entry
just edit <source> [opts]    # update target/skills/branch/package-name
just update [repo ...]       # sync all, or only the named repos, then pin the lockfile
just check                   # report drift; --json for machine-readable output
just link <path>             # symlink skills into <path> (supports --force)
```

Typical flow: `add` → `update` → `link <path>`.

Sources live in `source.toml`; revisions are pinned in `source.lock.toml`. A directory is a skill package if it holds `SKILL.md`. Selectors in `source.toml`: `*` (all), `path/*` (direct children), `path/to/skill` (exact), `path/^regex` (regex children). Prefix any selector with `!` to exclude matches, so wildcard entries pick up upstream additions automatically while keeping a short exclusion list (e.g. `skills/*` + `!skills/duplicate`). `add` defaults to `skills/*` and `skills/<repo>`.
