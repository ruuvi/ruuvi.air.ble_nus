#!/usr/bin/env bash

set -x -e
west build -b nrf52840dk/nrf52840 -d build_nrf52840dk . -DOVERLAY_CONFIG=prj_cdc.conf -DDTC_OVERLAY_FILE="usb.overlay"

