#!/bin/sh
# Build the python3.12-promcsv RPM from this repository.
#
# Build-host prerequisites (Rocky/RHEL 8+):
#   dnf install rpm-build python3.12-devel python3.12-pip \
#               python3.12-setuptools python3.12-wheel systemd
#   /usr/bin/python3.12 -m pip install build
#
# Output: dist/python3.12-promcsv-<version>-<release>.noarch.rpm (+ src.rpm)
set -eu

repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
topdir="$repo/build/rpm"
spec="$repo/packaging/python3.12-promcsv.spec"

version=$(sed -n 's/^Version: *//p' "$spec")

if ! /usr/bin/python3.12 -m build --version >/dev/null 2>&1; then
    echo "error: the 'build' frontend is missing;" \
         "run: /usr/bin/python3.12 -m pip install build" >&2
    exit 1
fi

echo ">> building sdist promcsv-$version.tar.gz"
/usr/bin/python3.12 -m build --sdist -o "$repo/dist" "$repo"

echo ">> preparing rpmbuild tree under $topdir"
rm -rf "$topdir"
mkdir -p "$topdir/SOURCES" "$topdir/SPECS"
cp "$repo/dist/promcsv-$version.tar.gz" "$topdir/SOURCES/"
cp "$spec" "$topdir/SPECS/"

echo ">> rpmbuild"
rpmbuild -ba --define "_topdir $topdir" "$topdir/SPECS/python3.12-promcsv.spec"

mkdir -p "$repo/dist"
cp "$topdir"/RPMS/noarch/python3.12-promcsv-*.rpm "$repo/dist/"
cp "$topdir"/SRPMS/python3.12-promcsv-*.src.rpm "$repo/dist/"

echo ">> artifacts:"
ls -1 "$repo"/dist/python3.12-promcsv-*
