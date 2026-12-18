# SPDX-License-Identifier: Apache-2.0
# Copyright The HeimdallOS Authors.
#
# The overlays catalogue image: one layer holding overlays.yaml at the tar
# root, which is all talosctl and the imager look for inside it. Built for
# linux/amd64 only, and without attestations, so the image config keeps the
# platform the puller matches against.
FROM scratch

# The build context is the rendered stage directory, so the default finds the
# catalogue there; a build from the repository root passes heimdall/stage.
ARG STAGE_DIR=.

# The entry must stay overlays.yaml; a discarded "./" prefix makes the
# catalogue unreadable.
COPY ${STAGE_DIR}/overlays.yaml /overlays.yaml
