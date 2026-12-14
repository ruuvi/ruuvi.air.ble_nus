#!/usr/bin/env bash

set -x -e

cur_dir=$(basename "$PWD")

west build -b nrf52840dongle/nrf52840 -d build_nrf52840dongle . -DOVERLAY_CONFIG=prj_cdc.conf -DDTC_OVERLAY_FILE="usb.overlay"

nrfutil pkg generate --hw-version 52 --sd-req=0x00 \
        --application "build_nrf52840dongle/$cur_dir/zephyr/zephyr.hex" \
        --application-version 1 build_nrf52840dongle/ruuvi_ble_nus_dfu.zip
