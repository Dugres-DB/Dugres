#!/bin/sh
# SPDX-License-Identifier: MIT
set -eu
umask 077
export PATH="/opt/pg/bin:/opt/dugres/bin:$PATH"

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

exec /opt/dugres/bin/dugres-supervise
