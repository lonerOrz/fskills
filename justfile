# Agent skills path
omp_skills := "~/.config/omp/agent/skills"
opencode_skills := "~/.config/opencode/skills"

default:
    @just --list

# check synchronization state against remote sources
check *flags:
    python3 .github/scripts/source.py check {{flags}}

# append a new [[sources]] entry to source.toml (default: skills/<repo>, skills/*)
add repo *opts:
    python3 .github/scripts/source.py add {{repo}} {{opts}}

# remove a source entry and prune its synced target and lock entry
remove repo:
    python3 .github/scripts/source.py remove {{repo}}

# edit an existing source entry (target/skills/branch/package-name)
edit repo *opts:
    python3 .github/scripts/source.py edit {{repo}} {{opts}}

# update and reconcile skill packages with lockfile
# no args: sync all; with args: sync only named repos (e.g. just update Mic92/mics-skills)
update *repos:
    python3 .github/scripts/source.py update {{repos}}

# link skill packages to destination path (preserves external symlinks)
link path *flags:
    python3 .github/scripts/source.py link {{path}} {{flags}}

link-opencode *flags:
    python3 .github/scripts/source.py link {{opencode_skills}} {{flags}}

link-omp *flags:
    python3 .github/scripts/source.py link {{omp_skills}} {{flags}}
