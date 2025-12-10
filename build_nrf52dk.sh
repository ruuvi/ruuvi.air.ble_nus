#!/usr/bin/env bash

set -x -e
west build -b nrf52dk/nrf52832 -d build_nrf52dk .

