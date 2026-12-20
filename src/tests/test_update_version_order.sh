#!/bin/sh
# The updater offers only newer releases: a pre-release must not be offered the
# older latest release as an update.
set -eu
root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
PYTHONPATH="$root/src" python3 - <<'PY'
from equip1d.updater import AppUpdater, ReleaseInfo
def avail(current, latest):
    info = ReleaseInfo(tag=latest, name="", body="", url="", asset_name="equip1-update.tar.gz",
                       asset_url="https://example.invalid/equip1-update.tar.gz", published_at=None)
    return AppUpdater._is_available({"tag": current}, info)
assert avail("v0.2.0", "v0.3.0") is True
assert avail("v0.3.0-rc1", "v0.2.0") is False
assert avail("v0.3.0-rc1", "v0.3.0") is True
assert avail("v0.3.0-rc1", "v0.3.0-rc2") is True
assert avail("v0.3.0", "v0.3.0-rc2") is False
assert avail("v0.3.0", "0.3.0") is False
assert avail("v0.3.0-beta.1", "v0.2.0") is False
assert avail("v0.3.0-beta.1", "v0.3.0-beta.2") is True
assert avail("v0.3.0-beta.2", "v0.3.0-rc1") is True
assert avail("v0.3.0-rc1", "v0.3.0-beta.9") is False
assert avail("v0.3.0-beta.1", "v0.3.0") is True
assert avail("dev", "v0.2.0") is True
PY
echo "ok - updater only offers newer releases"
