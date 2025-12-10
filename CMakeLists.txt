#
# Copyright (c) 2018 Nordic Semiconductor
#
# SPDX-License-Identifier: LicenseRef-Nordic-5-Clause
#
cmake_minimum_required(VERSION 3.20.0)

find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(central_uart)

# NORDIC SDK APP START
target_sources(app PRIVATE
  src/main.c
  src/common.h
  src/uart_req.c
  src/uart_req.h
  src/uart_tx.c
  src/uart_tx.h
  src/tlog.h
)
# NORDIC SDK APP END
