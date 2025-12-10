/**
 * @copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
 */

#ifndef UART_TX_H
#define UART_TX_H

#include <stdint.h>
#include <stdbool.h>
#include <stdarg.h>
#include <zephyr/kernel.h>
#include <zephyr/device.h>
#include <zephyr/drivers/uart.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct uart_tx_data_t {
	void *fifo_reserved;
#define UART_TX_DATA_LEN_FLAG_RTT_MODE (0x8000)
#define UART_TX_DATA_LEN_MASK	       (0x7FFF)
	uint16_t len;
	uint8_t data[];
} uart_tx_data_t;

bool uart_tx_thread_start(const struct device *const p_uart);

void uart_tx_on_tx_done(const struct uart_event_tx *const p_evt_tx);

void uart_tx_on_tx_aborted(const struct device *const p_uart,
			   const struct uart_event_tx *const p_evt_tx);

uart_tx_data_t *uart_tx_data_alloc(const uint16_t len, const bool flag_rtt_mode);

void uart_tx_write(struct uart_tx_data_t *const p_tx);

void uart_tx_wait(void);

void uart_tx_write_str(const char *const p_str);

void uart_tx_writeln_str(const char *const p_str);

void uart_tx_vprintf(const char *const p_prefix, const char *const p_suffix,
		     const char *const p_fmt, va_list args);

void uart_tx_printf(const char *const p_prefix, const char *const p_suffix, const char *const p_fmt,
		    ...);

void uart_tx_vprintln(const char *const p_prefix, const char *const p_fmt, va_list args);

void uart_tx_println(const char *const p_prefix, const char *const p_fmt, ...);

bool uart_tx_writeln_buf_binary(const uint8_t *const p_data, const uint16_t len);

#ifdef __cplusplus
}
#endif

#endif // UART_TX_H
