Issue:    crossbario/autobahn-python#2133
Title:    Mark nightly GitHub releases as prerelease
URL:      https://github.com/crossbario/autobahn-python/issues/2133
State:    OPEN at freeze
Author:   @oberstet
Updated:  2026-12-27T02:05:44Z
Comments: 0
Frozen:   2026-12-27T02:06:24Z by `just new-branch`
SHA-256:  e89b3fbe7b9ddfbd51165b4bee1600b134b2bfcff3e152008ee86afaad868aa6 (of everything below the line)

---


## Problem

The GitHub releases made from `master` are not marked as prerelease. GitHub therefore shows the newest nightly build as the "Latest" release of autobahn, instead of the last stable release:

- https://github.com/crossbario/autobahn-python/releases/latest currently leads to `master-202612270146`, and not to `v26_12_1`
- anyone who takes the latest release from GitHub, by hand or with a tool, gets a development version

The packages on PyPI are not affected.

## Cause

In `.github/workflows/release.yml`, the step "Create unified GitHub release" (job `release-nightly`) creates both nightly and stable releases, with the same options. `--prerelease` is only set in the step for development builds (job `release-development`).

## Change

In the step "Create unified GitHub release", add `--prerelease` if the release type is not `stable`. The step already distinguishes the two types for the title and the discussion category.

Nothing changes for stable releases, and nothing for PyPI.

## Existing releases

The nightly releases which already exist (54 when this was written) have to be marked as prerelease once, after the change has landed. Otherwise GitHub would show the next older nightly as "Latest". This is done by a maintainer, outside of the workflow; no release is deleted.

## Done when

- [ ] the nightly release made by landing this change is marked as prerelease
- [ ] all existing `master-*` releases are marked as prerelease
- [ ] https://github.com/crossbario/autobahn-python/releases/latest leads to the last stable release
- [ ] changelog entry for 26.12.2

_Note: This issue was drafted with AI assistance (Claude Code)._

---

## Comments at freeze (0)

